import asyncio
import json

import pytest

import evals.run_classify_only as classify_only
from config import MODEL_ROUTING, ModelConfig
from policy import record_consumption_to_state
from state import ClassifyOutput, PhaseFailureDiagnostic, PhaseStatus


def _fail(*args, **kwargs):
    pytest.fail("no provider path may be reached here")


async def _async_fail(*args, **kwargs):
    pytest.fail("no provider path may be reached here")


@pytest.fixture(autouse=True)
def no_openai_key(monkeypatch):
    """The estimate depends on which providers have a key; tests fix that here."""
    monkeypatch.setattr(classify_only.llm_client, "OPENAI_API_KEY", "")


@pytest.fixture
def no_provider(monkeypatch):
    """Any attempt to reach a provider fails the test."""
    monkeypatch.setattr(classify_only.orchestrator, "run_phase_node", _async_fail)
    monkeypatch.setattr(classify_only.llm_client, "call_llm", _async_fail)
    monkeypatch.setattr(classify_only, "run_once", _async_fail)


def _write_cases(path, cases):
    path.write_text("\n".join(json.dumps(case) for case in cases) + "\n")
    return str(path)


CASES = [
    {"id": "T1", "brief": "A counterparty negotiation.", "expected_domain": "Complex"},
    {"id": "T2", "brief": "A measurable technical choice.", "expected_domain": "Complicated"},
]


def test_default_run_calls_no_provider_and_prints_estimate(no_provider, monkeypatch, capsys):
    monkeypatch.setattr(classify_only, "preflight_problems", _fail)

    code = asyncio.run(classify_only.main(["--repeats", "2"]))

    out = capsys.readouterr().out
    assert code == 0
    assert "Dry run: no provider was called" in out
    assert "worst case:" in out
    assert "x 2 = " in out


def test_golden_prompts_build_locally(no_provider):
    for case in classify_only.load_case_file(classify_only.EVAL_CASES_PATH):
        assert classify_only.classify_prompt_chars(case) > 0


def test_estimate_arithmetic(monkeypatch):
    monkeypatch.setattr(classify_only, "classify_prompt_chars", lambda case: 3_000)
    max_tokens = MODEL_ROUTING["classify"].max_tokens

    estimate = classify_only.estimate_cost(CASES, "claude-haiku-4-5-20251001", 3)

    assert estimate["runs"] == 6
    assert estimate["per_case"][0]["input_tokens_per_call"] == 1_000
    assert estimate["typical"] == {
        "calls": 6,
        "input_tokens": 6_000,
        "output_tokens": 6 * classify_only.TYPICAL_OUTPUT_TOKENS,
        "usd": round((6_000 * 1.0 + 6 * classify_only.TYPICAL_OUTPUT_TOKENS * 5.0) / 1e6, 4),
    }

    # Per run: 2 phase attempts, each through every gateway candidate, each
    # candidate tried MAX_RETRIES times, each try up to the SDK's own attempts.
    worst = estimate["worst_case"]
    requests_per_run = 2 * classify_only.GATEWAY_TRIES_PER_CANDIDATE * classify_only.SDK_REQUESTS_PER_TRY[
        classify_only.Provider.ANTHROPIC
    ]
    assert worst["models"] == ["anthropic/claude-haiku-4-5-20251001", "anthropic/claude-sonnet-4-6"]
    assert worst["calls"] == 6 * requests_per_run * 2
    assert worst["output_tokens"] == max_tokens * 6 * requests_per_run * 2
    expected = sum(
        round((6_000 * requests_per_run * price_in + max_tokens * 6 * requests_per_run * price_out) / 1e6, 4)
        for price_in, price_out in ((1.0, 5.0), (3.0, 15.0))
    )
    assert worst["usd"] == pytest.approx(expected)
    assert worst["skipped_models"] == ["openai/gpt-5-mini", "openai/gpt-5"]

    sonnet = classify_only.estimate_cost(CASES, "claude-sonnet-4-6", 3)
    assert sonnet["typical"]["usd"] == pytest.approx(estimate["typical"]["usd"] * 3, rel=1e-3)
    assert sonnet["worst_case"]["models"] == ["anthropic/claude-sonnet-4-6", "anthropic/claude-haiku-4-5-20251001"]


def test_worst_case_counts_the_fallback_billed_at_its_own_price(monkeypatch):
    """A Haiku run can fall back to Sonnet: the ceiling prices that at Sonnet's rate."""
    monkeypatch.setattr(classify_only, "classify_prompt_chars", lambda case: 3_000)

    worst = classify_only.estimate_cost(CASES, "claude-haiku-4-5-20251001", 1)["worst_case"]

    by_model = {item["model"]: item for item in worst["per_model"]}
    haiku = by_model["anthropic/claude-haiku-4-5-20251001"]
    sonnet = by_model["anthropic/claude-sonnet-4-6"]
    assert sonnet["calls"] == haiku["calls"]
    assert sonnet["usd"] == pytest.approx(haiku["usd"] * 3, rel=1e-3)
    assert worst["usd"] == pytest.approx(haiku["usd"] + sonnet["usd"])


def test_worst_case_assumptions_match_the_gateway_llm_client_builds():
    gateway = classify_only.llm_client._get_provider_gateway()

    assert gateway._max_retries == classify_only.GATEWAY_TRIES_PER_CANDIDATE


def _support_openai(monkeypatch):
    """A gateway that would also call OpenAI, whose models have no recorded price."""
    monkeypatch.setattr(
        classify_only.provider_gateway,
        "V7_SUPPORTED_PROVIDERS",
        frozenset({classify_only.Provider.ANTHROPIC, classify_only.Provider.OPENAI}),
    )
    monkeypatch.setattr(classify_only.llm_client, "OPENAI_API_KEY", "sk-test")


def test_an_openai_key_alone_does_not_change_the_worst_case(monkeypatch):
    """The gateway calls only supported providers, so an OpenAI key adds no candidate."""
    monkeypatch.setattr(classify_only, "classify_prompt_chars", lambda case: 3_000)
    without_key = classify_only.estimate_cost(CASES, "claude-haiku-4-5-20251001", 1)["worst_case"]
    monkeypatch.setattr(classify_only.llm_client, "OPENAI_API_KEY", "sk-test")

    with_key = classify_only.estimate_cost(CASES, "claude-haiku-4-5-20251001", 1)["worst_case"]

    assert classify_only.Provider.OPENAI not in classify_only.provider_gateway.V7_SUPPORTED_PROVIDERS
    assert with_key == without_key
    assert with_key["usd"] is not None
    assert with_key["skipped_models"] == ["openai/gpt-5-mini", "openai/gpt-5"]


def test_worst_case_is_unknown_when_a_fallback_has_no_price(monkeypatch):
    _support_openai(monkeypatch)
    monkeypatch.setattr(classify_only, "classify_prompt_chars", lambda case: 3_000)

    worst = classify_only.estimate_cost(CASES, "claude-haiku-4-5-20251001", 1)["worst_case"]

    assert worst["usd"] is None
    assert worst["unpriced_models"] == ["openai/gpt-5-mini", "openai/gpt-5"]
    assert worst["skipped_models"] == []


def test_spend_refuses_when_the_worst_case_cannot_be_bounded(no_provider, monkeypatch, tmp_path, capsys):
    _support_openai(monkeypatch)
    monkeypatch.setattr(classify_only, "preflight_problems", _fail)
    cases = _write_cases(tmp_path / "c.jsonl", CASES)

    code = asyncio.run(classify_only.main(["--cases-file", cases, "--spend", "--report", str(tmp_path)]))

    out = capsys.readouterr().out
    assert code == 2
    assert "REFUSED: the worst case cannot be bounded" in out
    assert "openai/gpt-5-mini" in out


def test_model_presets_and_unknown_models():
    assert classify_only.resolve_model("haiku") == "claude-haiku-4-5-20251001"
    assert classify_only.resolve_model("sonnet") == "claude-sonnet-4-6"
    with pytest.raises(ValueError):
        classify_only.resolve_model("claude-made-up")


def test_case_selection_rejects_unknown_and_duplicate_ids(tmp_path):
    first = _write_cases(tmp_path / "a.jsonl", CASES)
    again = _write_cases(tmp_path / "b.jsonl", CASES[:1])

    assert [c["id"] for c in classify_only.select_cases([first], {"T2"})] == ["T2"]
    with pytest.raises(ValueError, match="unknown"):
        classify_only.select_cases([first], {"T9"})
    with pytest.raises(ValueError, match="duplicate"):
        classify_only.select_cases([first, again])


def test_spend_refuses_when_worst_case_exceeds_cap(no_provider, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(classify_only, "preflight_problems", _fail)
    cases = _write_cases(tmp_path / "c.jsonl", CASES)

    code = asyncio.run(
        classify_only.main(["--cases-file", cases, "--spend", "--max-usd", "0.0001", "--report", str(tmp_path)])
    )

    assert code == 2
    assert "REFUSED: worst-case estimate" in capsys.readouterr().out


def test_spend_refuses_without_a_key(no_provider, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(classify_only.llm_client, "ANTHROPIC_API_KEY", "")
    cases = _write_cases(tmp_path / "c.jsonl", CASES)

    code = asyncio.run(classify_only.main(["--cases-file", cases, "--spend", "--report", str(tmp_path)]))

    assert code == 2
    assert "ANTHROPIC_API_KEY is not set" in capsys.readouterr().out


def test_preflight_detects_routing_to_another_model(monkeypatch):
    monkeypatch.setattr(classify_only.llm_client, "ANTHROPIC_API_KEY", "sk-test")

    class Selection:
        provider, model, reason = "anthropic", "claude-other", "phase_override"

    monkeypatch.setattr(
        classify_only,
        "select_model_config",
        lambda phase: (ModelConfig(provider=MODEL_ROUTING["classify"].provider, model="claude-other"), Selection),
    )

    problems = classify_only.preflight_problems("claude-sonnet-4-6")

    assert any("claude-other" in problem for problem in problems)


def test_classify_model_swaps_only_the_model_and_restores():
    original = MODEL_ROUTING["classify"]
    with pytest.raises(RuntimeError):
        with classify_only.classify_model("claude-sonnet-4-6") as swapped:
            assert MODEL_ROUTING["classify"].model == "claude-sonnet-4-6"
            assert swapped.temperature == original.temperature
            assert swapped.max_tokens == original.max_tokens
            raise RuntimeError("boom")
    assert MODEL_ROUTING["classify"] is original


def test_spend_measures_accuracy_and_excludes_untrustworthy_runs(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(classify_only, "preflight_problems", lambda model: [])
    original_route = MODEL_ROUTING["classify"]
    calls = []
    # T1: Complex, Complicated, Complex -> 2/3. T2: one run answered by another
    # model and one from the cache, both excluded; one valid match.
    answers = {
        ("T1", 1): ("Complex", None, False),
        ("T1", 2): ("Complicated", None, False),
        ("T1", 3): ("Complex", None, False),
        ("T2", 1): ("Complicated", "claude-fallback", False),
        ("T2", 2): ("Complicated", None, True),
        ("T2", 3): ("Complicated", None, False),
    }

    async def fake_run_phase_node(state, phase):
        case_id = state.project_id.split("-")[2]
        repeat = int(state.project_id.rsplit("-r", 1)[1])
        domain, other_model, cache_hit = answers[(case_id, repeat)]
        calls.append((case_id, repeat, MODEL_ROUTING["classify"].model))
        # As run_phase_node does: the gateway's total for the call, each attempt
        # priced at the model that answered it (a fallback costs more).
        record_consumption_to_state(state, 2_200, 0.05 if other_model else 0.02, success=True)
        state.classify = ClassifyOutput(domain=domain, justification=f"reads as {domain}")
        state.phase_status[phase] = PhaseStatus.COMPLETED
        state.policy_audit_log.append(
            {
                "event_type": "llm_route",
                "details": {
                    "final_model": other_model or MODEL_ROUTING["classify"].model,
                    "cache_hit": cache_hit,
                    "input_tokens": 1_000,
                    "output_tokens": 1_200,
                    "stop_reason": "end_turn",
                },
            }
        )
        return state

    monkeypatch.setattr(classify_only.orchestrator, "run_phase_node", fake_run_phase_node)
    cases = _write_cases(tmp_path / "c.jsonl", CASES)
    report = tmp_path / "report"

    code = asyncio.run(
        classify_only.main(
            ["--cases-file", cases, "--repeats", "3", "--model", "sonnet", "--spend", "--report", str(report)]
        )
    )

    assert code == 0
    assert {model for _, _, model in calls} == {"claude-sonnet-4-6"}
    assert MODEL_ROUTING["classify"] is original_route
    written = json.loads(next(report.glob("classify_only_claude-sonnet-4-6_*.json")).read_text())
    by_case = {item["case_id"]: item for item in written["summary"]["per_case"]}
    assert by_case["T1"]["matches"] == 2 and by_case["T1"]["valid_runs"] == 3
    assert by_case["T2"]["valid_runs"] == 1 and by_case["T2"]["matches"] == 1
    assert by_case["T2"]["statuses"] == {"model_mismatch": 1, "cache_hit": 1, "ok": 1}
    assert written["summary"]["cases_unstable"] == ["T1"]
    assert written["summary"]["accuracy"] == pytest.approx(3 / 4)
    miss = next(run for run in written["runs"] if run["status"] == "ok" and not run["match"])
    assert miss["justification"] == f"reads as {miss['domain']}"
    assert "model said: reads as" in classify_only.describe_run(miss)
    assert written["summary"]["input_tokens"] == 6_000
    assert written["summary"]["usd"] == pytest.approx(5 * 0.02 + 0.05)
    assert {run["cost_usd"] for run in written["runs"]} == {0.02, 0.05}
    assert "overall accuracy 75.0%" in capsys.readouterr().out


def test_a_crashing_run_is_recorded_not_fatal(monkeypatch):
    async def crash(state, phase):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(classify_only.orchestrator, "run_phase_node", crash)

    run = asyncio.run(classify_only.run_once(CASES[0], "claude-haiku-4-5-20251001", 1))

    assert run["status"] == classify_only.STATUS_ERROR
    assert "provider exploded" in run["exception"]


HOLDOUT_PATH = classify_only.EVAL_CASES_PATH.parent / "classify_holdout_cases.jsonl"
CYNEFIN_DOMAINS = {"Simple", "Complicated", "Complex", "Chaotic", "Confused"}


def test_a_failed_phase_records_its_diagnostic(monkeypatch):
    async def fail(state, phase):
        state.phase_status[phase] = classify_only.PhaseStatus.FAILED
        state.phase_failure_details[phase] = PhaseFailureDiagnostic(
            phase=phase, category="parse_error", message="no JSON object in the response"
        )
        return state

    monkeypatch.setattr(classify_only.orchestrator, "run_phase_node", fail)
    case = {"id": "T9", "brief": "hi", "expected_domain": "Confused"}

    run = asyncio.run(classify_only.run_once(case, classify_only.MODEL_PRESETS["haiku"], 1))

    assert run["status"] == classify_only.STATUS_ERROR
    assert run["phase_status"] == classify_only.PhaseStatus.FAILED.value
    assert run["failure"] == "parse_error: no JSON object in the response"
    assert "parse_error: no JSON object in the response" in classify_only.describe_run(run)


def test_holdout_cases_are_well_formed_and_separate_from_golden():
    holdout = classify_only.load_case_file(HOLDOUT_PATH)
    golden_ids = {case["id"] for case in classify_only.load_case_file(classify_only.EVAL_CASES_PATH)}

    assert len(holdout) == 8
    assert len({case["id"] for case in holdout}) == 8
    assert not golden_ids & {case["id"] for case in holdout}
    for case in holdout:
        assert case["expected_domain"] in CYNEFIN_DOMAINS
        assert case["label_status"] in {"proposed", "approved"}
        assert case["label_rationale"]
        if case["label_status"] == "approved":
            assert case["approved_on"]


# The owner approved these labels on 2026-12-10, before the classify domain rules
# were rewritten. A label is never changed to agree with a prompt: changing one
# here needs the owner's approval, not a better score.
APPROVED_HOLDOUT_LABELS = {
    "K01": "Complex",
    "K02": "Complex",
    "K03": "Complex",
    "K04": "Complicated",
    "K05": "Complicated",
    "K06": "Complicated",
    "K07": "Chaotic",
    "K08": "Chaotic",
}


def test_approved_holdout_labels_are_unchanged():
    holdout = classify_only.load_case_file(HOLDOUT_PATH)

    assert {case["id"]: case["expected_domain"] for case in holdout} == APPROVED_HOLDOUT_LABELS
    assert {case["label_status"] for case in holdout} == {"approved"}


HOLDOUT_2_PATH = classify_only.EVAL_CASES_PATH.parent / "classify_holdout_2_cases.jsonl"


def test_second_holdout_is_well_formed_and_separate_from_every_other_case():
    second = classify_only.load_case_file(HOLDOUT_2_PATH)
    earlier_ids = {
        case["id"]
        for path in (classify_only.EVAL_CASES_PATH, HOLDOUT_PATH)
        for case in classify_only.load_case_file(path)
    }

    assert len(second) == 8
    assert len({case["id"] for case in second}) == 8
    assert not earlier_ids & {case["id"] for case in second}
    for case in second:
        assert case["expected_domain"] in CYNEFIN_DOMAINS
        assert case["label_status"] in {"proposed", "approved"}
        assert case["label_rationale"]
        if case["label_status"] == "approved":
            assert case["approved_on"]


# The owner approved these labels on 2026-12-11, before the second holdout was
# measured. As with K01-K08, changing one needs the owner's approval.
APPROVED_HOLDOUT_2_LABELS = {
    "H01": "Complex",
    "H02": "Complex",
    "H03": "Complex",
    "H04": "Complicated",
    "H05": "Complicated",
    "H06": "Chaotic",
    "H07": "Simple",
    "H08": "Confused",
}


def test_approved_second_holdout_labels_are_unchanged():
    second = classify_only.load_case_file(HOLDOUT_2_PATH)

    assert {case["id"]: case["expected_domain"] for case in second} == APPROVED_HOLDOUT_2_LABELS
    assert {case["label_status"] for case in second} == {"approved"}


def test_holdout_estimate_needs_no_provider(no_provider, capsys):
    code = asyncio.run(
        classify_only.main(
            ["--cases-file", str(classify_only.EVAL_CASES_PATH), "--cases-file", str(HOLDOUT_PATH)]
        )
    )

    assert code == 0
    assert "20 x 5 = 100 runs" in capsys.readouterr().out


def test_production_classify_runs_at_temperature_zero():
    assert MODEL_ROUTING["classify"].temperature == 0.0
    assert MODEL_ROUTING["classify"].thinking_budget == 0  # thinking would force temperature 1
