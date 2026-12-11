"""The rejudge mode calls nothing unless told to spend, and never writes into the report.

No provider is called: call_llm is replaced by a fake that fails the test when
it should not be reached.
"""
import asyncio
import json
from dataclasses import asdict

import pytest

import evals.run_evals as eval_runner
import llm_client
from evals import judge_verdicts as jv
from evals import rejudge
from evals.run_evals import _compact_output_for_judge, load_cases, score_deterministic, write_case_output
from llm_client import LLMResponse


def _report(tmp_path, case_ids=("G01", "G12"), *, length_offset=0):
    """A report as run_evals writes it: summary.json and cases/<id>.json."""
    report = tmp_path / "report"
    cases = {c["id"]: c for c in load_cases()}
    summary_cases = []
    for case_id in case_ids:
        case = cases[case_id]
        output = {
            "classify": {"domain": case["expected_domain"]},
            "hypotheses": [{"id": f"H{i + 1}"} for i in range(case["min_hypotheses"])],
            "strategy": {"executive_strategy": "Run control experiments first on every septum and syringe before the bench claim."},
        }
        write_case_output(report, case_id, output)
        result = score_deterministic(case, output)
        result.judge_overall, result.judge_rationale = 91, "holistic"
        entry = asdict(result)
        serialized = json.dumps(_compact_output_for_judge(output), default=str)
        entry["provenance"] = {"judge": {"input_chars_pre_truncation": len(serialized) + length_offset}}
        summary_cases.append(entry)
    (report / "summary.json").write_text(json.dumps({"cases": summary_cases}), encoding="utf-8")
    return report


def _no_calls(monkeypatch):
    async def unexpected(*args, **kwargs):
        pytest.fail("the rejudge mode called the judge without --spend")

    monkeypatch.setattr(eval_runner, "call_llm", unexpected)


def _run(argv):
    return asyncio.run(rejudge.main(argv))


def test_by_default_it_estimates_and_calls_nothing(tmp_path, monkeypatch, capsys):
    _no_calls(monkeypatch)
    report = _report(tmp_path)
    out = tmp_path / "out"

    assert _run(["--report", str(report), "--out", str(out)]) == 0

    printed = capsys.readouterr().out
    assert "typical:" in printed and "worst case:" in printed
    assert "Dry run: no provider was called" in printed
    assert not out.exists()


def test_the_worst_case_counts_every_gateway_candidate_at_its_own_max_tokens(tmp_path):
    items, _ = rejudge.load_items(_report(tmp_path))
    estimate = rejudge.estimate_cost(items)
    worst = estimate["worst_case"]
    models = {row["model"]: row for row in worst["per_model"]}

    sonnet = models["anthropic/claude-sonnet-4-6"]
    assert sonnet["max_tokens"] == rejudge.JUDGE_MAX_TOKENS
    requests = rejudge.GATEWAY_TRIES_PER_CANDIDATE * rejudge.SDK_REQUESTS_PER_TRY[eval_runner.Provider.ANTHROPIC]
    assert sonnet["calls"] == requests * len(items)
    assert sonnet["output_tokens"] == rejudge.JUDGE_MAX_TOKENS * requests * len(items)
    assert worst["usd"] == round(sum(row["usd"] for row in worst["per_model"]), 4)
    assert estimate["typical"]["usd"] < worst["usd"]


@pytest.mark.parametrize(
    "extra, message",
    [
        (["--spend"], "--spend requires --max-usd"),
        (["--spend", "--max-usd", "0.01"], "exceeds --max-usd"),
    ],
)
def test_spending_needs_a_ceiling_above_the_worst_case(tmp_path, monkeypatch, capsys, extra, message):
    _no_calls(monkeypatch)
    out = tmp_path / "out"

    assert _run(["--report", str(_report(tmp_path)), "--out", str(out), *extra]) == 2

    assert message in capsys.readouterr().out
    assert not out.exists()


def test_without_an_api_key_it_refuses_to_spend(tmp_path, monkeypatch, capsys):
    _no_calls(monkeypatch)
    monkeypatch.setattr(llm_client, "ANTHROPIC_API_KEY", "")

    assert _run(["--report", str(_report(tmp_path)), "--out", str(tmp_path / "out"), "--spend", "--max-usd", "1000"]) == 2
    assert "ANTHROPIC_API_KEY is not set" in capsys.readouterr().out


def test_outputs_that_do_not_rebuild_the_original_judge_input_are_refused(tmp_path, monkeypatch, capsys):
    _no_calls(monkeypatch)

    assert _run(["--report", str(_report(tmp_path, length_offset=1))]) == 2
    assert "do not rebuild what the original judge saw" in capsys.readouterr().out


def test_it_never_writes_into_the_report(tmp_path, monkeypatch, capsys):
    _no_calls(monkeypatch)
    report = _report(tmp_path)

    assert _run(["--report", str(report), "--out", str(report / "rejudge")]) == 2
    assert "inside the report directory" in capsys.readouterr().out


def test_a_paid_run_records_old_and_new_scores_and_identical_deterministic_checks(tmp_path, monkeypatch):
    monkeypatch.setattr(llm_client, "ANTHROPIC_API_KEY", "test-key")
    calls = []

    async def fake_call_llm(phase, system, prompt, config_override=None, *, project_id="", before_attempt=None):
        calls.append(project_id)
        case_id = project_id.removeprefix("eval-")
        case = next(c for c in load_cases() if c["id"] == case_id)
        body = {
            "requirements": [
                {"id": r["id"], "verdict": "absent", "quotes": []} for r in jv.build_requirements(case)
            ],
            "quality": {d: 3 for d in jv.QUALITY_DIMENSIONS},
            "critical_failures": [],
            "rationale": "rejudged",
        }
        return LLMResponse(
            text=json.dumps(body), ok=True, stop_reason="end_turn",
            model_used="claude-sonnet-4-6", input_tokens=1_000_000, output_tokens=0,
        )

    monkeypatch.setattr(eval_runner, "call_llm", fake_call_llm)
    # The fake response carries no provider observation; validity is checked
    # by its own tests below.
    monkeypatch.setattr(rejudge, "check_validity", lambda record: (True, ""))
    report = _report(tmp_path)
    before = {p.name: p.read_bytes() for p in report.rglob("*") if p.is_file()}
    out = tmp_path / "out"

    assert _run(["--report", str(report), "--out", str(out), "--spend", "--max-usd", "1000"]) == 0

    assert calls == ["eval-G01", "eval-G12"]
    assert {p.name: p.read_bytes() for p in report.rglob("*") if p.is_file()} == before
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    rows = {row["case_id"]: row for row in summary["cases"]}
    assert rows["G01"]["original"]["judge_overall"] == 91
    assert rows["G01"]["deterministic_differences"] == {}
    assert rows["G01"]["outcome"] == rejudge.OUTCOME_SCORED
    g01 = rows["G01"]["rejudge"]["judge_verdicts"]
    assert g01["status"] == "scored" and g01["C"] == 0.0 and g01["Q"] == 50.0
    assert rows["G01"]["rejudge"]["judge_overall"] == 20
    assert rows["G12"]["rejudge"]["judge_verdicts"]["C"] == 1.0
    assert summary["usd_actual"] == 6.0  # 2 calls x 1M input tokens x $3
    table = (out / "table.md").read_text(encoding="utf-8")
    assert "| G01 | 91 |" in table


# ─────────────────────────── validity and outcomes ───────────────────────────


def _record(value="claude-sonnet-4-6", status="valid", fallback=False):
    return {"effective_model": {"status": status, "value": value, "detail": ""}, "fallback_used": fallback}


@pytest.mark.parametrize(
    "record, valid",
    [
        (_record(), True),
        (_record(value="claude-haiku-4-5-20251001"), False),
        (_record(value="claude-sonnet-4-6-20260101"), False),
        (_record(status="unknown", value=None), False),
        (_record(fallback=True), False),
        ({}, False),
    ],
)
def test_only_the_judge_model_itself_without_fallback_is_a_valid_judgment(record, valid):
    assert rejudge.check_validity(record)[0] is valid


def _paid(tmp_path, monkeypatch, *, text, stop_reason="end_turn", validity=(True, ""), design="a"):
    monkeypatch.setattr(llm_client, "ANTHROPIC_API_KEY", "test-key")
    captured = []

    async def fake_call_llm(phase, system, prompt, config_override=None, *, project_id="", before_attempt=None):
        captured.append({"prompt": prompt, "config": config_override, "system": system})
        return LLMResponse(text=text, ok=True, stop_reason=stop_reason, model_used="claude-sonnet-4-6",
                           input_tokens=10, output_tokens=10)

    monkeypatch.setattr(eval_runner, "call_llm", fake_call_llm)
    monkeypatch.setattr(rejudge, "check_validity", lambda record: validity)
    out = tmp_path / f"out-{design}"
    argv = ["--report", str(_report(tmp_path, ("G01",))), "--out", str(out), "--design", design,
            "--spend", "--max-usd", "1000"]
    assert _run(argv) == 0
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    return summary, summary["cases"][0], captured


def test_an_invalid_model_is_recorded_and_not_scored(tmp_path, monkeypatch):
    summary, row, _ = _paid(tmp_path, monkeypatch, text='{"score": 91}', design="current",
                            validity=(False, "the gateway used a fallback"))
    assert row["outcome"] == rejudge.OUTCOME_INVALID_MODEL
    assert row["rejudge"]["judge_overall"] is None and row["rejudge"]["passed"] is None
    assert summary["invalid_case_ids"] == ["G01"]


def test_a_response_cut_at_max_tokens_is_not_a_low_score(tmp_path, monkeypatch):
    _, row, _ = _paid(tmp_path, monkeypatch, text='{"requirements": [', stop_reason="max_tokens")
    assert row["outcome"] == rejudge.OUTCOME_CUT_AT_MAX_TOKENS
    _, row, _ = _paid(tmp_path, monkeypatch, text="no json here")
    assert row["outcome"] == rejudge.OUTCOME_PARSE_ERROR


def test_the_current_design_replays_the_holistic_judge_as_it_was(tmp_path, monkeypatch):
    summary, row, captured = _paid(tmp_path, monkeypatch, design="current",
                                   text='{"score": 88, "rationale": "holistic", "critical_failures": []}')
    sent = captured[0]
    assert sent["config"].max_tokens == rejudge.CURRENT_JUDGE_MAX_TOKENS == 1000
    assert sent["config"].model == eval_runner.JUDGE_MODEL and sent["config"].temperature == 0.0
    assert sent["system"] == eval_runner.JUDGE_SYSTEM_PROMPT
    assert "Score the output 0-100 on overall quality." in sent["prompt"]
    assert row["outcome"] == rejudge.OUTCOME_SCORED
    assert row["rejudge"]["judge_overall"] == 88
    assert summary["judge_max_tokens"] == 1000 and summary["formula"] is None


def test_requirements_met_by_the_judge_are_exported_for_review(tmp_path, monkeypatch):
    case = next(c for c in load_cases() if c["id"] == "G01")
    built = jv.build_judge_prompt(case, {
        "classify": {"domain": case["expected_domain"]},
        "strategy": {"executive_strategy": "Run control experiments first on every septum and syringe before the bench claim."},
    })
    fw1 = next(r for r in built.judged if r["id"] == "fw1")
    body = {
        "requirements": [
            {
                "id": r["id"],
                "verdict": "present" if r["id"] == "fw1" else "absent",
                "quotes": ["Run control experiments first on every septum and syringe before the bench claim."]
                if r["id"] == "fw1"
                else [],
            }
            for r in built.judged
        ],
        "quality": {d: 3 for d in jv.QUALITY_DIMENSIONS},
        "critical_failures": [],
        "rationale": "r",
    }
    _paid(tmp_path, monkeypatch, text=json.dumps(body))
    review = (tmp_path / "out-a" / "met_by_judge.md").read_text(encoding="utf-8")
    assert "1 requirements." in review
    assert (
        f"| G01 | fw1 | framework | {fw1['term']} | strategy | 13 | no | Run control experiments first on every septum and syringe before the bench claim. |"
        in review
    )


def test_a_provider_failure_is_reported_as_such_and_not_scored(tmp_path, monkeypatch):
    monkeypatch.setattr(llm_client, "ANTHROPIC_API_KEY", "test-key")

    async def failing_call_llm(phase, system, prompt, config_override=None, *, project_id="", before_attempt=None):
        return LLMResponse(text="", ok=False, error="Provider call failed: category=quota_exceeded", error_type="quota_exceeded")

    monkeypatch.setattr(eval_runner, "call_llm", failing_call_llm)
    monkeypatch.setattr(rejudge, "check_validity", lambda record: (False, "effective_model not observed (absent)"))
    out = tmp_path / "out"
    argv = ["--report", str(_report(tmp_path, ("G01",))), "--out", str(out), "--spend", "--max-usd", "1000"]
    assert _run(argv) == 0
    row = json.loads((out / "summary.json").read_text(encoding="utf-8"))["cases"][0]
    assert row["outcome"] == rejudge.OUTCOME_PROVIDER_ERROR
    assert row["rejudge"]["judge_overall"] is None
    assert "quota_exceeded" in row["rejudge"]["judge_rationale"]


# ─────────────────────────── offline rescore ───────────────────────────


def _prior_run(tmp_path, monkeypatch, verdict_ids=None):
    """A --design a run on G01 whose saved response rules on verdict_ids (default: all asked)."""
    monkeypatch.setattr(llm_client, "ANTHROPIC_API_KEY", "test-key")
    report = _report(tmp_path, ("G01",))
    case = next(c for c in load_cases() if c["id"] == "G01")
    output = json.loads(eval_runner.case_output_path(report, "G01").read_text(encoding="utf-8"))
    asked = [r["id"] for r in jv.build_judge_prompt(case, output).judged]
    ids = asked if verdict_ids is None else verdict_ids
    body = {
        "requirements": [{"id": i, "verdict": "absent", "quotes": []} for i in ids],
        "quality": {d: 4 for d in jv.QUALITY_DIMENSIONS},
        "critical_failures": [],
        "rationale": "saved",
    }

    async def fake_call_llm(phase, system, prompt, config_override=None, *, project_id="", before_attempt=None):
        return LLMResponse(text=json.dumps(body), ok=True, stop_reason="end_turn",
                           model_used="claude-sonnet-4-6", input_tokens=10, output_tokens=10)

    monkeypatch.setattr(eval_runner, "call_llm", fake_call_llm)
    monkeypatch.setattr(rejudge, "check_validity", lambda record: (True, ""))
    prior = tmp_path / "prior"
    assert _run(["--report", str(report), "--out", str(prior), "--spend", "--max-usd", "1000"]) == 0
    if verdict_ids is not None:
        # Simulate a response saved under rules that put other requirements to the judge.
        summary = json.loads((prior / "summary.json").read_text(encoding="utf-8"))
        summary["cases"][0]["outcome"] = "scored"
        summary["cases"][0]["rejudge"]["judge_verdicts"]["raw_response"] = json.dumps(body)
        (prior / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    return report, prior


def test_rescore_scores_saved_responses_again_without_calling(tmp_path, monkeypatch, capsys):
    report, prior = _prior_run(tmp_path, monkeypatch)
    _no_calls(monkeypatch)
    out = tmp_path / "rescored"

    assert _run(["--report", str(report), "--rescore", str(prior), "--out", str(out)]) == 0

    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert summary["mode"] == "rescore" and summary["usd_actual"] == 0.0
    assert summary["needs_call"] == []
    row = summary["cases"][0]
    assert row["outcome"] == rejudge.OUTCOME_SCORED and row["rescored_from"] == str(prior)
    assert row["rejudge"]["judge_overall"] == 30  # 0.4 * 75, every requirement absent
    assert "Rescored offline (no provider called): 1 of 1" in capsys.readouterr().out


def test_rescore_lists_cases_whose_saved_response_misses_a_requirement(tmp_path, monkeypatch, capsys):
    report, prior = _prior_run(tmp_path, monkeypatch, verdict_ids=["fw1", "fw2", "fw3", "fw4"])
    _no_calls(monkeypatch)
    out = tmp_path / "rescored"

    assert _run(["--report", str(report), "--rescore", str(prior), "--out", str(out)]) == 0

    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert summary["cases"] == []
    assert summary["needs_call"][0]["case_id"] == "G01"
    assert "no saved verdict for mm1" in summary["needs_call"][0]["reason"]
    assert summary["needs_call_estimate"]["typical"]["usd"] > 0
    assert "--cases G01 --spend --max-usd N" in capsys.readouterr().out


def test_rescore_never_spends(tmp_path, monkeypatch, capsys):
    _no_calls(monkeypatch)
    report = _report(tmp_path, ("G01",))
    argv = ["--report", str(report), "--rescore", str(tmp_path), "--spend", "--max-usd", "1000"]
    assert _run(argv) == 2
    assert "--rescore calls nothing" in capsys.readouterr().out


def test_each_paid_row_saves_the_hash_of_the_prompt_sent(tmp_path, monkeypatch):
    report, prior = _prior_run(tmp_path, monkeypatch)
    row = json.loads((prior / "summary.json").read_text(encoding="utf-8"))["cases"][0]
    case = next(c for c in load_cases() if c["id"] == "G01")
    output = json.loads(eval_runner.case_output_path(report, "G01").read_text(encoding="utf-8"))
    sent = jv.build_judge_prompt(case, output).prompt
    assert row["prompt_sha256"] == rejudge.prompt_sha256(sent)


@pytest.mark.parametrize(
    "saved_hash, reason",
    [
        ("0" * 64, "the saved response answered a different prompt"),
        (None, "the saved row has no prompt hash"),
    ],
)
def test_rescore_refuses_a_response_to_another_prompt(tmp_path, monkeypatch, saved_hash, reason):
    report, prior = _prior_run(tmp_path, monkeypatch)
    summary = json.loads((prior / "summary.json").read_text(encoding="utf-8"))
    if saved_hash is None:
        del summary["cases"][0]["prompt_sha256"]
    else:
        summary["cases"][0]["prompt_sha256"] = saved_hash
    (prior / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    _no_calls(monkeypatch)
    out = tmp_path / "rescored"

    assert _run(["--report", str(report), "--rescore", str(prior), "--out", str(out)]) == 0

    rescored = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert rescored["cases"] == []
    assert rescored["needs_call"] == [{"case_id": "G01", "reason": reason}]


def test_design_current_sends_exactly_what_gate_a_judge_case_sends(tmp_path, monkeypatch):
    report = _report(tmp_path, ("G01",))
    items, _ = rejudge.load_items(report)
    item = items[0]
    calls = []

    async def fake_call_llm(phase, system, prompt, config_override=None, *, project_id="", before_attempt=None):
        calls.append((phase, system, prompt, config_override, project_id))
        return LLMResponse(text='{"score": 80, "rationale": "r"}', ok=True, stop_reason="end_turn",
                           model_used="claude-sonnet-4-6", input_tokens=10, output_tokens=10)

    monkeypatch.setattr(eval_runner, "call_llm", fake_call_llm)
    gate_a = asyncio.run(eval_runner.judge_case(item.case, item.output))
    replay = asyncio.run(rejudge.judge_case_current(item.case, item.output, None, item.current_prompt()))

    assert calls[0] == calls[1]
    assert calls[0][3].max_tokens == 1000
    assert (replay.score, replay.rationale) == gate_a == (80, "r")


def test_actual_cost_uses_the_gateway_total_across_fallback_attempts():
    # A Sonnet attempt then a Haiku answer: the gateway summed both at their own
    # prices; repricing the summed tokens at Haiku would understate it.
    record = {"cost_usd": 0.0342, "model_used": "claude-haiku-4-5-20251001", "input_tokens": 10000, "output_tokens": 1000}
    assert rejudge.actual_usd(record) == 0.0342
    without = {k: v for k, v in record.items() if k != "cost_usd"}
    assert rejudge.actual_usd(without) == rejudge.usd(10000, 1000, "claude-haiku-4-5-20251001")


def test_the_judge_record_keeps_the_gateway_cost():
    resp = LLMResponse(text="x", ok=True, cost_usd=0.012, input_tokens=5, output_tokens=5)
    assert jv.response_facts(resp)["cost_usd"] == 0.012
