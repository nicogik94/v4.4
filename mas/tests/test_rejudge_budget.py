"""Promotion runs through the real gateway and SDK, with an in-memory HTTP transport."""
import asyncio
import json
from dataclasses import asdict
from decimal import Decimal

import httpx
import pytest

import llm_client
from evals import compare_rejudges, judge_verdicts, rejudge, release_gates
from evals import rejudge_budget as budget
from evals import run_evals as ev


def read(directory):
    return json.loads((directory / "summary.json").read_bytes())


@pytest.fixture
def pilot(tmp_path, monkeypatch):
    report = tmp_path / "source"
    pair = tmp_path / "pair"
    cases = [
        dict(id=key, brief="Test case", expected_domain="sample", min_hypotheses=1,
             max_hypotheses=2, must_contain_frameworks=["Example framework"])
        for key in budget.CASE_IDS
    ]
    monkeypatch.setattr(ev, "load_cases", lambda: cases)
    monkeypatch.setattr(llm_client, "ANTHROPIC_API_KEY", "test-only")
    monkeypatch.setattr(llm_client, "_breaker", llm_client.CircuitBreaker())

    def forbidden(*args, **kwargs):
        pytest.fail("unbounded client or alternate provider reached")

    monkeypatch.setattr(ev, "call_llm", forbidden)
    monkeypatch.setattr(llm_client, "_get_anthropic", forbidden)
    monkeypatch.setattr(llm_client, "_call_openai", forbidden)
    rows = []
    quote = "Example framework with a detailed account of all assumptions supporting this decision"
    for case in cases:
        output = {"classify": {"domain": "sample"}, "hypotheses": [{"id": "H1"}],
                  "strategy": {"executive_strategy": quote}}
        ev.write_case_output(report, case["id"], output)
        original = asdict(ev.score_deterministic(case, output))
        built = judge_verdicts.build_judge_prompt(case, output)
        original["provenance"] = {"judge": {"input_chars_pre_truncation": len(built.serialized_output)}}
        rows.append(original)
    (report / "summary.json").write_text(json.dumps({
        "provider_gate": release_gates.GATE_A, "aggregation_errors": [], "cases": rows,
    }), encoding="utf-8")

    calls = []
    response = {
        "id": "msg_test", "model": budget.MODEL, "type": "message", "role": "assistant",
        "content": [{"type": "text", "text": json.dumps({
            "requirements": [{"id": "fw1", "verdict": "present", "quotes": [quote]}],
            "quality": {d: 5 for d in judge_verdicts.QUALITY_DIMENSIONS},
        })}],
        "usage": {"input_tokens": 1000, "output_tokens": 500},
        "stop_reason": "end_turn", "stop_sequence": None,
    }

    async def handle(transport, request):
        calls.append(json.loads(request.content))
        status = response.get("status", 200)
        if status == "timeout":
            raise httpx.ReadTimeout("simulated", request=request)
        return httpx.Response(status, json=response, headers={"location": str(request.url)})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)

    def run(n=1, limit="1", extra=(), spend=True):
        args = ["--report", str(report), "--out", str(pair), "--promotion-run", str(n), *extra]
        if limit is not None:
            args.extend(["--max-usd", limit])
        if spend:
            args.append("--spend")
        return asyncio.run(rejudge.main(args))

    return run, calls, response, pair, report


def test_pair_keeps_the_frozen_judge_and_two_independent_authorizations(pilot):
    run, calls, _, pair, report = pilot
    first, second = pair / "run-1", pair / "run-2"
    assert run(spend=False) == 0
    assert run(2) == 2
    assert not calls and not pair.exists()
    assert run() == 0
    assert len(calls) == 12 and not second.exists()
    items, _ = rejudge.load_items(report)
    for request, item in zip(calls, items):
        assert request == {
            "model": "claude-sonnet-4-6", "max_tokens": 2000, "temperature": 0,
            "system": [{"type": "text", "text": ev.JUDGE_SYSTEM_PROMPT}],
            "messages": [{"role": "user", "content": item.built.prompt}],
        }
    snapshot = (first / "summary.json").read_bytes()
    assert run() == 2
    assert run(2, spend=False) == 0
    assert len(calls) == 12 and not second.exists()
    assert run(2) == 0
    assert run(2) == 2
    assert len(calls) == 24 and (first / "summary.json").read_bytes() == snapshot
    assert read(second)["budget"]["previous_run_id"] == read(first)["run_id"]
    assert read(first)["budget"]["spent_microusd"] == 126_000
    assert read(first)["estimate"]["worst_case"]["per_model"][0]["calls"] == 12
    compared = compare_rejudges.compare(report, first, second)
    assert compared["usd_total"] == 0.252 and compared["agreements"] == 12


@pytest.mark.parametrize("status", [429, 500, 307, "timeout"])
def test_no_sdk_retry_redirect_or_fallback_even_after_ambiguous_failure(pilot, status):
    run, calls, response, pair, _ = pilot
    response["status"] = status
    assert run() == 2
    assert run() == 2 and run(2) == 2
    assert len(calls) == 1
    result = read(pair / "run-1")
    assert result["usd_actual"] is None and result["usd_unpriced_cases"] == ["G01"]
    assert not result["budget"]["complete"] and result["budget"]["reserved_microusd"] > 0


@pytest.mark.parametrize("limit", [None, "0", "-1", "nan", "inf", "1.00000000000000001", "0.01"])
def test_invalid_or_inadequate_limit_refused_before_spending(pilot, limit):
    run, calls, _, pair, _ = pilot
    assert run(limit=limit) == 2
    assert not calls and not pair.exists()


@pytest.mark.parametrize("extra", [("--design", "current"), ("--cases", "G01"), ("--rescore", "old")])
def test_only_full_direct_design_a_runs(pilot, extra):
    run, calls, _, pair, _ = pilot
    assert run(extra=extra) == 2
    assert not calls and not pair.exists()


@pytest.mark.parametrize("fault", ["model", "truncated", "missing", "too_many", "zero", "above_reserve"])
def test_unverifiable_response_halts_before_the_next_case(pilot, fault):
    run, calls, response, pair, _ = pilot
    if fault == "model":
        response["model"] = "another-model"
    elif fault == "truncated":
        response["stop_reason"] = "max_tokens"
    elif fault == "missing":
        del response["usage"]["input_tokens"]
    elif fault == "too_many":
        response["usage"]["output_tokens"] = 2001
    elif fault == "zero":
        response["usage"]["output_tokens"] = 0
    else:
        response["usage"]["input_tokens"] = 100_000
    assert run() == 2
    assert len(calls) == 1 and read(pair / "run-1")["usd_actual"] is None


def test_reserve_next_request_before_sending_even_when_estimate_fit(pilot):
    run, calls, response, pair, report = pilot
    items, _ = rejudge.load_items(report)
    estimate = rejudge.estimate_cost(items, promotion=True)["worst_case"]["usd"]
    assert run(limit=str(Decimal(str(estimate)) - Decimal("0.000001"))) == 2
    assert not calls
    response["usage"].update(input_tokens=4600, output_tokens=2000)
    assert run(limit=str(estimate)) == 2
    summary = read(pair / "run-1")
    assert 0 < len(calls) < 12
    spent = len(calls) * budget.price(4600, 2000)
    next_case = budget.reservation(ev.JUDGE_SYSTEM_PROMPT, items[len(calls)].built.prompt)
    assert spent == summary["budget"]["spent_microusd"]
    assert spent <= summary["budget"]["limit_microusd"] < spent + next_case
    assert summary["budget"]["reserved_microusd"] == 0
    assert not summary["budget"]["complete"] and run(2) == 2


def test_reservation_includes_utf8_and_all_output_tokens():
    amount = budget.reservation("ü", "🌎")
    assert amount == (6 + budget.FRAMING_TOKENS) * 3 + 2000 * 15
    assert budget.Budget(1, amount, "source").reserve(amount)
    assert not budget.Budget(1, amount - 1, "source").reserve(amount)


def test_cannot_repeat_an_interrupted_run(pilot):
    run, calls, _, pair, _ = pilot
    (pair / "run-1").mkdir(parents=True)
    assert run() == 2 and run(2) == 2
    assert not calls


def test_unknown_price_refuses_before_calling(pilot, monkeypatch):
    run, calls, _, pair, _ = pilot
    monkeypatch.delitem(rejudge.PRICING_USD_PER_MTOK, budget.MODEL)
    assert run() == 2
    assert not calls and not pair.exists()


@pytest.mark.parametrize("field", ["cache_read_input_tokens", "cache_creation_input_tokens"])
def test_unexpected_cache_charge_blocks_further_spending(pilot, field):
    run, calls, response, pair, _ = pilot
    response["usage"][field] = 100
    assert run() == 2
    assert len(calls) == 1 and read(pair / "run-1")["usd_actual"] is None


@pytest.mark.parametrize("field,value", [
    ("source_sha256", "different"), ("spent_microusd", 1), ("complete", False),
])
def test_run_two_rechecks_first_evidence(pilot, field, value):
    run, calls, _, pair, _ = pilot
    assert run() == 0
    first = read(pair / "run-1")
    first["budget"][field] = value
    (pair / "run-1" / "summary.json").write_text(json.dumps(first), encoding="utf-8")
    assert run(2) == 2
    assert len(calls) == 12 and not (pair / "run-2").exists()


def test_comparison_rejects_unrelated_bounded_runs(pilot):
    run, _, _, pair, report = pilot
    assert run() == 0 and run(2) == 0
    second = read(pair / "run-2")
    second["budget"]["previous_run_id"] = "different"
    (pair / "run-2" / "summary.json").write_text(json.dumps(second), encoding="utf-8")
    with pytest.raises(ValueError, match="different promotion pairs"):
        compare_rejudges.compare(report, pair / "run-1", pair / "run-2")


def test_incomplete_report_is_refused_before_run_one(pilot):
    run, calls, _, pair, report = pilot
    ev.case_output_path(report, "G12").unlink()
    assert run() == 2
    assert not calls and not pair.exists()


@pytest.mark.parametrize("limit", ["nan", "inf", "1"])
def test_ordinary_mode_keeps_full_retry_estimate_and_rejects_nonfinite_limits(pilot, limit):
    _, calls, _, pair, report = pilot
    assert asyncio.run(rejudge.main([
        "--report", str(report), "--out", str(pair), "--spend", "--max-usd", limit,
    ])) == 2
    assert not calls and not pair.exists()
