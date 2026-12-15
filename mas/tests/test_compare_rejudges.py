"""Offline promotion checks on synthetic outputs and locally fabricated judge answers."""
import asyncio
import json
from dataclasses import asdict

import pytest

from evals import compare_rejudges as comparison
from evals import judge_verdicts as jv
from evals import rejudge, release_gates
from evals import run_evals as ev


def _write(directory, data):
    (directory / "summary.json").write_text(json.dumps(data), encoding="utf-8")


def _read(directory):
    return json.loads((directory / "summary.json").read_text(encoding="utf-8"))


@pytest.fixture
def pair(tmp_path, monkeypatch, capsys):
    """Exercise the real artifact writer with no connection to the provider."""
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected model call")

    monkeypatch.setattr(ev, "call_llm", forbidden)
    monkeypatch.setattr(rejudge.llm_client, "ANTHROPIC_API_KEY", "test-only")
    report = tmp_path / "report"
    cases = [
        dict(id=f"G{i:02}", brief="Example", expected_domain="sample", min_hypotheses=1,
             max_hypotheses=2, must_contain_frameworks=["Example framework"])
        for i in range(1, 13)
    ]
    monkeypatch.setattr(ev, "load_cases", lambda: cases)
    quote = "Example framework with a detailed account of all assumptions supporting this decision"
    original = []
    for case in cases:
        output = {
            "classify": {"domain": "other" if case["id"] == "G01" else "sample"},
            "hypotheses": [{"id": "H1"}],
            "strategy": {"executive_strategy": quote},
        }
        ev.write_case_output(report, case["id"], output)
        row = asdict(ev.score_deterministic(case, output))
        built = jv.build_judge_prompt(case, output)
        row["provenance"] = {"judge": {"input_chars_pre_truncation": len(built.serialized_output)}}
        original.append(row)
    _write(report, {"provider_gate": release_gates.GATE_A, "aggregation_errors": [], "cases": original})

    responses = {}

    async def answer(case, output, recorder, prompt, config):
        recorder.judge_record = {
            "requested_provider": "anthropic", "used_provider": "anthropic",
            "effective_model": {"status": "valid", "value": config.model},
            "requested_model": config.model, "requested_max_tokens": config.max_tokens,
            "requested_temperature": config.temperature, "fallback_used": False, "response_ok": True,
        }
        text = json.dumps({
            "requirements": [{"id": "fw1", "verdict": "present", "quotes": [quote]}],
            "quality": {key: 5 for key in jv.QUALITY_DIMENSIONS},
        })
        if case["id"] in responses["bad_quotes"]:
            text = text.replace("detailed account", "detailed report")
        text = responses["overrides"].get(case["id"], text)
        return ev.LLMResponse(text=text, stop_reason="end_turn", model_used=config.model,
                              provider_used="anthropic", cost_usd=responses["cost"])

    monkeypatch.setattr(rejudge, "_call_judge", answer)

    def make(first=(), second=(), overrides=None, usd=0.06):
        runs = []
        for i, missed in enumerate((first, second)):
            responses.update(bad_quotes=missed, overrides=overrides or {}, cost=usd)
            directory = tmp_path / f"run{i}"
            # Only the in-process fake above can answer. No credentials or network.
            assert asyncio.run(rejudge.main([
                "--report", str(report), "--out", str(directory), "--spend", "--max-usd", "100",
            ])) == 0
            runs.append(directory)
        capsys.readouterr()
        return report, *runs

    return make


def test_complete_pair_can_agree_on_a_real_failure_and_is_read_only(pair, capsys):
    report, first, second = pair()
    summary = _read(second)
    summary["cases"].reverse()
    _write(second, summary)
    before = [(d / "summary.json").read_bytes() for d in (report, first, second)]
    assert comparison.main(["--report", str(report), str(first), str(second)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["agreements"] == 12 and result["format_only_cases"] == []
    assert result["results"]["1/G01"] == "independent_failure"
    assert result["results"]["2/G12"] == "passed"
    assert result["decision"] == "eligible_for_owner_review"
    assert result["usd_total"] == 1.44
    assert before == [(d / "summary.json").read_bytes() for d in (report, first, second)]


def _review(result, *keys, classification="substantive"):
    return {
        "summaries": result["summaries"],
        "failures": {key: {"classification": classification, "reviewer": "test",
                           "evidence": "fw1: the cited text does not establish this requirement."}
                     for key in keys},
    }


def test_one_disagreement_blocks_even_after_review(pair):
    args = pair(first=["G02"])
    result = comparison.compare(*args)
    assert result["agreements"] == 11 and result["disagreements"] == ["G02"]
    assert result["pending"] == ["1/G02"]
    reviewed = comparison.compare(*args, reviews=_review(result, "1/G02"))
    assert reviewed["pending"] == [] and reviewed["decision"] == "defer"


@pytest.mark.parametrize("classification", ["substantive", "ambiguous", "format_only"])
def test_each_run_needs_its_own_review_and_one_format_failure_blocks(pair, classification):
    args = pair(first=["G03"], second=["G03"])
    result = comparison.compare(*args)
    assert result["agreements"] == 12 and result["pending"] == ["1/G03", "2/G03"]
    assert not result["criterion_met"]
    review = _review(result, "1/G03")
    assert comparison.compare(*args, reviews=review)["pending"] == ["2/G03"]
    review["failures"].update(_review(result, "2/G03", classification=classification)["failures"])
    reviewed = comparison.compare(*args, reviews=review)
    assert reviewed["criterion_met"] is (classification == "substantive")
    assert reviewed["format_only_cases"] == (["G03"] if classification == "format_only" else [])


def test_malformed_judge_json_can_repeat_without_meeting_the_criterion(pair, capsys):
    report, first, second = pair(overrides={"G01": '{"requirements": [', "G02": '{"requirements": ['})
    assert comparison.main(["--report", str(report), str(first), str(second)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["agreements"] == 12
    assert result["format_only_cases"] == ["G02"]  # G01 independently fails domain
    assert not result["criterion_met"]


def test_missing_verdict_is_unresolved_even_when_both_responses_parse(pair):
    args = pair(overrides={"G02": '{"requirements": []}'})
    result = comparison.compare(*args)
    assert result["agreements"] == 12 and result["format_only_cases"] == []
    assert result["pending"] == ["1/G02", "2/G02"]
    assert result["decision"] == "defer"
    with pytest.raises(ValueError, match="unexpected review"):
        comparison.compare(*args, reviews=_review(result, "1/G02"))


def test_cli_review_cannot_silently_replace_a_classification(pair, tmp_path, capsys):
    report, first, second = pair(first=["G04"], second=["G04"])
    path = tmp_path / "review.json"
    review = _review(comparison.compare(report, first, second), "1/G04", "2/G04")
    path.write_text(json.dumps(review), encoding="utf-8")
    args = ["--report", str(report), str(first), str(second), "--reviews", str(path)]
    assert comparison.main(args) == 0
    assert json.loads(capsys.readouterr().out)["reviews"] == review["failures"]
    path.write_text(json.dumps(review).replace("2/G04", "1/G04"), encoding="utf-8")
    assert comparison.main(args) == 2
    assert "duplicate JSON key" in capsys.readouterr().err


def test_even_identical_scoring_drift_is_refused(pair, monkeypatch):
    monkeypatch.setattr(jv, "SCORE_WEIGHT_QUALITY", 0.5)
    with pytest.raises(ValueError, match="local scoring configuration changed"):
        comparison.compare(*pair())


def test_cost_does_not_round_down_at_the_budget_boundary(pair):
    result = comparison.compare(*pair(usd=0.083334))
    assert result["usd_total"] == 2.000016
    assert result["criterion_met"] and not result["within_budget"]
    assert result["decision"] == "defer"


def test_reviews_are_bound_to_exact_runs_and_must_supply_evidence(pair):
    args = pair(first=["G04"])
    result = comparison.compare(*args)
    review = _review(result, "1/G04")
    with pytest.raises(ValueError, match="different pair"):
        comparison.compare(args[0], args[2], args[1], reviews=review)
    with pytest.raises(ValueError, match="unexpected review"):
        comparison.compare(*args, reviews=_review(result, "2/G04"))
    review["failures"]["1/G04"]["evidence"] = " "
    with pytest.raises(ValueError, match="missing evidence"):
        comparison.compare(*args, reviews=review)


@pytest.mark.parametrize("path, value", [
    ("design", "current"), ("mode", "rescore"), ("judge_model", "other"),
    ("formula.weights.W_QUALITY", 0.5), ("formula.caps.domain_mismatch", 61),
    ("judge_minimum", 64), ("system_prompt_sha256", ""),
    ("cases.0.prompt_sha256", None), ("cases.0.output_sha256", "different"),
    ("cases.0.rejudge.passed", None), ("cases.0.rejudge.judge_overall", 99),
    ("cases.0.rejudge.provenance.judge.fallback_used", True),
    ("cases.0.rejudge.provenance.judge.effective_model.status", "unknown"),
    ("cases.0.rejudge.provenance.judge.requested_temperature", 0.5),
    ("cases.0.rejudge.judge_verdicts.stop_reason", "max_tokens"),
    ("cases.0.rejudge.judge_verdicts.raw_response", "{}"),
    ("cases.0.rejudge.judge_verdicts.formula.caps.forbidden_term_recommended", 41),
    ("cases.0.outcome", "provider_error"), ("cases.0.outcome", "verification_error"),
    ("cases.0.usd", None), ("cases.0.deterministic_differences", {"domain_match": {}}),
    ("cases.0.case_id", "G02"),
])
def test_invalid_evidence_is_refused(pair, capsys, path, value):
    report, first, second = pair()
    data = _read(second)
    parts = path.split(".")
    target = data
    for part in parts[:-1]:
        target = target[int(part) if part.isdigit() else part]
    target[parts[-1]] = value
    _write(second, data)
    assert comparison.main(["--report", str(report), str(first), str(second)]) == 2
    assert "REFUSED" in capsys.readouterr().err


def test_incomplete_runs_and_reused_runs_are_refused(pair):
    report, first, second = pair()
    with pytest.raises(ValueError, match="distinct"):
        comparison.compare(report, first, first)
    _write(second, _read(first))
    with pytest.raises(ValueError, match="distinct"):
        comparison.compare(report, first, second)
    data = _read(second)
    data["cases"].pop()
    _write(second, data)
    with pytest.raises(ValueError, match="G01 through G12"):
        comparison.compare(report, first, second)


def test_source_change_outside_the_judge_window_and_wrong_gate_are_refused(pair):
    report, first, second = pair()
    path = ev.case_output_path(report, "G01")
    output = json.loads(path.read_text(encoding="utf-8"))
    output["monitor"] = {"extra": "changed"}
    ev.write_case_output(report, "G01", output)
    with pytest.raises(ValueError, match="source output"):
        comparison.compare(report, first, second)
    summary = _read(report)
    summary["provider_gate"] = release_gates.GATE_B
    _write(report, summary)
    with pytest.raises(ValueError, match="Gate A"):
        comparison.compare(report, first, second)
