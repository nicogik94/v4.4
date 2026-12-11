"""Classify-only stability check. Observational: this is not a release gate.

Runs ONLY the classify phase, through the production path (run_phase_node, the
same system prompt, prompt builder, parsing and repair), N times per case, and
reports how often the returned Cynefin domain matches the case's expected domain.

By default it calls no provider. It builds every prompt locally, prints the
estimated cost and exits. Calling a provider requires --spend.

Usage (from mas/):
    python -m evals.run_classify_only                          # estimate only (golden cases, Haiku)
    python -m evals.run_classify_only --model sonnet           # estimate for Sonnet
    python -m evals.run_classify_only --cases-file evals/golden_cases.jsonl \
        --cases-file evals/classify_holdout_cases.jsonl        # several case files
    python -m evals.run_classify_only --repeats 5 --spend      # billable
    python -m evals.run_classify_only --cases G01 --repeats 1 \
        --spend --max-usd 3                                    # refuse if the worst case exceeds $3

Only the model is swapped (for the duration of the run, in MODEL_ROUTING
["classify"]); max_tokens and temperature stay as configured for production. A
run whose call was answered by another model (a fallback) or by the response
cache is recorded but excluded from the accuracy, since it would not measure the
requested model.

The worst case is a ceiling on what the code can bill, not a forecast: every
request the production path may send for a run (both run_phase_node attempts,
every model the gateway may fall back to, every gateway retry and every retry
the provider SDK makes on its own), each answered at max_tokens and priced at
the model that answered it. If a model the gateway may call has no recorded
price, the ceiling is unknown and --spend refuses.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import json
import math
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import anthropic  # noqa: E402
import llm_client  # noqa: E402
import orchestrator  # noqa: E402
from config import MAX_RETRIES, MODEL_ROUTING, Provider, RUNTIME_LAYER  # noqa: E402
# The telemetry binding is taken from the eval harness, the same one Gate A runs
# its phases under, rather than imported from the telemetry package directly.
from evals.run_evals import (  # noqa: E402
    ENTRY_POINT_EVALUATION_PHASE,
    EVAL_CASES_PATH,
    _case_data_payload,
    telemetry_scope,
)
from runtime import provider_gateway  # noqa: E402
from runtime.provider_gateway import select_model_candidates, select_model_config  # noqa: E402
from state import PhaseStatus, ProjectState  # noqa: E402

PHASE = "classify"

MODEL_PRESETS = {
    "haiku": "claude-haiku-4-5-20251001",
    "sonnet": "claude-sonnet-4-6",
}

# Anthropic first-party list prices, USD per million tokens (input, output), as
# published on https://platform.claude.com/docs/en/about-claude/pricing in
# November 2026. Check that page before relying on an estimate. Only models the
# repository's Anthropic adapter is known to call are listed: it always sends
# `temperature`, which newer model generations reject.
PRICING_USD_PER_MTOK = {
    "claude-haiku-4-5-20251001": (1.00, 5.00),
    "claude-sonnet-4-6": (3.00, 15.00),
}

# Measured 3.4-3.5 characters per input token on the golden classify prompts
# (Haiku 4.5, Gate A evidence of 2026-08-21). 3.0 overestimates on purpose.
CHARS_PER_TOKEN_ESTIMATE = 3.0
# Every classify response in the Gate A runs of 2026-08-21 and 2026-12-10 used
# fewer output tokens than this (maximum observed: 1,595).
TYPICAL_OUTPUT_TOKENS = 1_600
# run_phase_node retries a classify response that does not parse once.
MAX_ATTEMPTS_PER_RUN = 2
# Each of those attempts goes through the provider gateway, which tries every
# fallback candidate in turn and each one up to this many times (the gateway that
# llm_client builds keeps the default MAX_RETRIES).
GATEWAY_TRIES_PER_CANDIDATE = max(1, int(MAX_RETRIES or 1))
# llm_client leaves each SDK's own retry setting at its default (see
# llm_client._instrument_provider_client), so one gateway try can be several
# HTTP requests. A retry after a client-side timeout can be billed. Only
# providers listed here can be priced; a candidate of any other is unpriced.
SDK_REQUESTS_PER_TRY = {
    Provider.ANTHROPIC: anthropic.DEFAULT_MAX_RETRIES + 1,
}

STATUS_OK = "ok"
STATUS_ERROR = "error"
STATUS_MODEL_MISMATCH = "model_mismatch"
STATUS_CACHE_HIT = "cache_hit"

DEFAULT_REPORT_DIR = "evals/out/classify_only"


# ═══════════ cases ═══════════

def load_case_file(path: Path) -> list[dict]:
    cases = []
    for number, line in enumerate(Path(path).read_text().splitlines(), start=1):
        if not line.strip():
            continue
        case = json.loads(line)
        missing = [key for key in ("id", "brief", "expected_domain") if not case.get(key)]
        if missing:
            raise ValueError(f"{path}:{number}: case is missing {', '.join(missing)}")
        cases.append(case)
    return cases


def select_cases(files: list[str], ids: Optional[set[str]] = None) -> list[dict]:
    cases: list[dict] = []
    seen: set[str] = set()
    for path in files:
        for case in load_case_file(Path(path)):
            if case["id"] in seen:
                raise ValueError(f"duplicate case id {case['id']} across case files")
            seen.add(case["id"])
            if ids is None or case["id"] in ids:
                cases.append(case)
    if ids is not None:
        unknown = sorted(ids - seen)
        if unknown:
            raise ValueError(f"unknown case ids: {', '.join(unknown)}")
    return cases


def case_state(case: dict, run_label: str = "") -> ProjectState:
    """The state run_evals.run_case_real starts from, for this case."""
    suffix = f"-{run_label}" if run_label else ""
    return ProjectState(
        project_id=f"eval-classify-{case['id']}{suffix}",
        project_name=f"eval classify {case['id']}",
        brief=case["brief"],
        data=_case_data_payload(case),
        created_at=datetime.now(),
    )


# ═══════════ cost estimate (no provider call) ═══════════

def resolve_model(name: str) -> str:
    model = MODEL_PRESETS.get(name, name)
    if model not in PRICING_USD_PER_MTOK:
        raise ValueError(
            f"no price is recorded for {model!r}; choose one of "
            f"{', '.join(list(MODEL_PRESETS) + list(PRICING_USD_PER_MTOK))}"
        )
    return model


def classify_prompt_chars(case: dict) -> int:
    """Characters of the system prompt plus the classify prompt for one case.

    Built locally with no calibration hint (the harness has no priors store in
    CI); a hint, when present, adds a few hundred characters.
    """
    state = case_state(case)
    system = orchestrator.build_system_prompt(PHASE, json_mode=True, calibration_hint="")
    return len(system) + len(orchestrator.build_classify_prompt(state))


def usd(input_tokens: float, output_tokens: float, model: str) -> float:
    price_in, price_out = PRICING_USD_PER_MTOK[model]
    return (input_tokens * price_in + output_tokens * price_out) / 1_000_000


def model_label(config) -> str:
    return f"{config.provider.value}/{config.model}"


def gateway_candidates(model: str) -> tuple[list, list]:
    """The models the gateway may call for one classify request, and those it skips.

    Taken from the gateway's own candidate list, with the requested model swapped
    in, and filtered as the gateway filters it: DefaultProviderGateway.call keeps
    only candidates of a supported provider (V7_SUPPORTED_PROVIDERS, read here
    from the same module so the two cannot drift), and a candidate whose provider
    has no API key is skipped. The Anthropic provider is counted even without a
    key, because --spend refuses to start without one anyway.
    """
    available = {
        Provider.ANTHROPIC: True,
        Provider.OPENAI: bool(llm_client.OPENAI_API_KEY),
    }
    supported = provider_gateway.V7_SUPPORTED_PROVIDERS
    with classify_model(model):
        candidates = [config for config, _ in select_model_candidates(PHASE)]

    def called(config) -> bool:
        return config.provider in supported and available.get(config.provider, False)

    tried = [config for config in candidates if called(config)]
    skipped = [config for config in candidates if not called(config)]
    return tried, skipped


def estimate_cost(cases: list[dict], model: str, repeats: int) -> dict:
    max_tokens = MODEL_ROUTING[PHASE].max_tokens
    runs = len(cases) * repeats
    per_case = []
    input_per_round = 0
    for case in cases:
        tokens = math.ceil(classify_prompt_chars(case) / CHARS_PER_TOKEN_ESTIMATE)
        per_case.append({"case_id": case["id"], "input_tokens_per_call": tokens})
        input_per_round += tokens
    typical_in = input_per_round * repeats
    typical_out = TYPICAL_OUTPUT_TOKENS * runs

    tried, skipped = gateway_candidates(model)
    unpriced = [
        model_label(config)
        for config in tried
        if config.model not in PRICING_USD_PER_MTOK or config.provider not in SDK_REQUESTS_PER_TRY
    ]
    per_model = []
    for config in tried:
        if model_label(config) in unpriced:
            continue
        requests_per_run = (
            MAX_ATTEMPTS_PER_RUN * GATEWAY_TRIES_PER_CANDIDATE * SDK_REQUESTS_PER_TRY[config.provider]
        )
        calls = runs * requests_per_run
        input_tokens = typical_in * requests_per_run
        output_tokens = config.max_tokens * calls
        per_model.append(
            {
                "model": model_label(config),
                "calls": calls,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "usd": round(usd(input_tokens, output_tokens, config.model), 4),
            }
        )
    return {
        "model": model,
        "cases": len(cases),
        "repeats": repeats,
        "runs": runs,
        "max_tokens": max_tokens,
        "price_usd_per_mtok": dict(zip(("input", "output"), PRICING_USD_PER_MTOK[model])),
        "per_case": per_case,
        "typical": {
            "calls": runs,
            "input_tokens": typical_in,
            "output_tokens": typical_out,
            "usd": round(usd(typical_in, typical_out, model), 4),
        },
        "worst_case": {
            "calls": sum(item["calls"] for item in per_model),
            "input_tokens": sum(item["input_tokens"] for item in per_model),
            "output_tokens": sum(item["output_tokens"] for item in per_model),
            "usd": None if unpriced else round(sum(item["usd"] for item in per_model), 4),
            "phase_attempts_per_run": MAX_ATTEMPTS_PER_RUN,
            "gateway_tries_per_model": GATEWAY_TRIES_PER_CANDIDATE,
            "sdk_requests_per_try": {
                provider.value: count for provider, count in SDK_REQUESTS_PER_TRY.items()
            },
            "models": [model_label(config) for config in tried],
            "per_model": per_model,
            "unpriced_models": unpriced,
            "skipped_models": [model_label(config) for config in skipped],
        },
    }


# ═══════════ execution (only with --spend) ═══════════

@contextlib.contextmanager
def classify_model(model: str):
    """Swap only the model of the classify route, and always restore it."""
    original = MODEL_ROUTING[PHASE]
    MODEL_ROUTING[PHASE] = dataclasses.replace(original, model=model)
    try:
        yield MODEL_ROUTING[PHASE]
    finally:
        MODEL_ROUTING[PHASE] = original


def preflight_problems(model: str) -> list[str]:
    """Reasons not to call a provider at all. Makes no provider call."""
    problems = []
    if not llm_client.ANTHROPIC_API_KEY:
        problems.append("ANTHROPIC_API_KEY is not set")
    if RUNTIME_LAYER.cache_enabled:
        problems.append(
            "the semantic response cache is enabled (SEMANTIC_CACHE_ENABLED); "
            "repeated runs would not be independent"
        )
    with classify_model(model):
        selected, selection = select_model_config(PHASE)
    if selected.provider != Provider.ANTHROPIC or selected.model != model:
        problems.append(
            f"routing would send classify to {selection.provider}/{selection.model} "
            f"({selection.reason}), not to {model}"
        )
    return problems


async def run_once(case: dict, model: str, repeat: int) -> dict:
    state = case_state(case, run_label=f"r{repeat}")
    exception = ""
    try:
        async with telemetry_scope(
            entry_point=ENTRY_POINT_EVALUATION_PHASE,
            project_id=state.project_id,
            run_id=state.project_id,
            expected_phases=(PHASE,),
        ):
            state = await orchestrator.run_phase_node(state, PHASE)
    except Exception as exc:  # noqa: BLE001 - one failed run never stops the others
        exception = f"{type(exc).__name__}: {exc}"

    routes = [
        event.get("details", {})
        for event in (state.policy_audit_log or [])
        if event.get("event_type") == "llm_route"
    ]
    final_models = [route.get("final_model", "") for route in routes]
    domain = state.classify.domain if state.classify is not None else ""
    justification = state.classify.justification if state.classify is not None else ""
    phase_status = state.phase_status.get(PHASE)
    diagnostic = (state.phase_failure_details or {}).get(PHASE)
    failure = f"{diagnostic.category}: {diagnostic.message}" if diagnostic is not None else ""
    # What run_phase_node recorded against the run's budget: the gateway's total
    # for every billed attempt of every phase attempt, each priced by
    # llm_client at the model that answered it, fallbacks included.
    cost_usd = float((state.budget_consumed or {}).get("total_cost_usd", 0.0) or 0.0)
    completed = (
        not exception
        and state.phase_status.get(PHASE) == PhaseStatus.COMPLETED
        and bool(domain)
    )
    if not completed:
        status = STATUS_ERROR
    elif any(final != model for final in final_models):
        status = STATUS_MODEL_MISMATCH
    elif any(route.get("cache_hit") for route in routes):
        status = STATUS_CACHE_HIT
    else:
        status = STATUS_OK
    return {
        "case_id": case["id"],
        "repeat": repeat,
        "expected_domain": case["expected_domain"],
        "domain": domain,
        "match": domain == case["expected_domain"],
        "justification": justification,
        "status": status,
        "attempts": len(routes),
        "final_models": final_models,
        "input_tokens": sum(int(route.get("input_tokens") or 0) for route in routes),
        "output_tokens": sum(int(route.get("output_tokens") or 0) for route in routes),
        "cost_usd": round(cost_usd, 6),
        "stop_reasons": [route.get("stop_reason", "") for route in routes],
        "phase_status": getattr(phase_status, "value", phase_status) or "",
        "failure": failure,
        "exception": exception,
    }


def describe_run(run: dict) -> str:
    """One console line per run; an error says why, so it can be read without the JSON."""
    line = f"  [{run['case_id']} #{run['repeat']}] {run['status']}: {run['domain'] or '-'}"
    if run["status"] == STATUS_ERROR:
        reason = run.get("exception") or run.get("failure") or f"phase status {run.get('phase_status') or 'unknown'}"
        line += f"  ({reason[:300]}; attempts={run['attempts']}, stop={run['stop_reasons']})"
    elif not run.get("match"):
        line += f"  (expected {run['expected_domain']}; model said: {(run.get('justification') or '-')[:300]})"
    return line


def summarize_runs(cases: list[dict], runs: list[dict], model: str) -> dict:
    per_case = []
    for case in cases:
        case_runs = [run for run in runs if run["case_id"] == case["id"]]
        valid = [run for run in case_runs if run["status"] == STATUS_OK]
        matches = sum(1 for run in valid if run["match"])
        per_case.append(
            {
                "case_id": case["id"],
                "expected_domain": case["expected_domain"],
                "runs": len(case_runs),
                "valid_runs": len(valid),
                "matches": matches,
                "accuracy": round(matches / len(valid), 4) if valid else None,
                "domains": dict(Counter(run["domain"] for run in valid)),
                "statuses": dict(Counter(run["status"] for run in case_runs)),
            }
        )
    valid_total = sum(item["valid_runs"] for item in per_case)
    match_total = sum(item["matches"] for item in per_case)
    measured = [item["accuracy"] for item in per_case if item["accuracy"] is not None]
    input_tokens = sum(run["input_tokens"] for run in runs)
    output_tokens = sum(run["output_tokens"] for run in runs)
    return {
        "model": model,
        "runs": len(runs),
        "valid_runs": valid_total,
        "matches": match_total,
        "accuracy": round(match_total / valid_total, 4) if valid_total else None,
        "mean_case_accuracy": round(sum(measured) / len(measured), 4) if measured else None,
        "cases_always_right": [i["case_id"] for i in per_case if i["valid_runs"] and i["matches"] == i["valid_runs"]],
        "cases_always_wrong": [i["case_id"] for i in per_case if i["valid_runs"] and i["matches"] == 0],
        "cases_unstable": [i["case_id"] for i in per_case if 0 < i["matches"] < i["valid_runs"]],
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        # Summed from each run's recorded cost, not re-priced at the requested
        # model: a run answered by a fallback is billed at the fallback's rate.
        "usd": round(sum(run.get("cost_usd", 0.0) for run in runs), 4),
        "per_case": per_case,
    }


# ═══════════ output ═══════════

def print_estimate(estimate: dict, *, case_files: list[str]) -> None:
    config = MODEL_ROUTING[PHASE]
    print("Classify-only stability check")
    print(f"  case files:   {', '.join(case_files)}")
    print(f"  model:        {estimate['model']}  (production classify model: {config.model})")
    print(f"  temperature:  {config.temperature}  max_tokens: {config.max_tokens}")
    print(f"  cases x reps: {estimate['cases']} x {estimate['repeats']} = {estimate['runs']} runs")
    prices = estimate["price_usd_per_mtok"]
    print(f"  price:        ${prices['input']:.2f} in / ${prices['output']:.2f} out per million tokens")
    typical, worst = estimate["typical"], estimate["worst_case"]
    print(
        f"  typical:      {typical['calls']} calls, ~{typical['input_tokens']:,} in + "
        f"~{typical['output_tokens']:,} out tokens = ${typical['usd']:.2f}"
    )
    if worst["usd"] is None:
        print(
            f"  worst case:   unknown: no price is recorded for {', '.join(worst['unpriced_models'])}, "
            "which the gateway may call as a fallback"
        )
    else:
        sdk = ", ".join(f"{count} {name}" for name, count in worst["sdk_requests_per_try"].items())
        print(
            f"  worst case:   ${worst['usd']:.2f}, the most the code can bill: per run "
            f"{worst['phase_attempts_per_run']} phase attempts x {len(worst['models'])} models "
            f"({', '.join(worst['models'])}) x {worst['gateway_tries_per_model']} gateway tries x "
            f"SDK requests per try ({sdk}), every response at max_tokens"
        )
        for item in worst["per_model"]:
            print(f"                {item['model']}: {item['calls']} calls = ${item['usd']:.2f}")
    if worst["skipped_models"]:
        print(
            f"  not counted:  {', '.join(worst['skipped_models'])} "
            "(the gateway never calls them: unsupported provider or no API key)"
        )


def print_results(summary: dict) -> None:
    print(f"\nModel {summary['model']}: {summary['matches']}/{summary['valid_runs']} valid runs matched")
    for item in summary["per_case"]:
        accuracy = "n/a" if item["accuracy"] is None else f"{item['accuracy']:.0%}"
        domains = ", ".join(f"{name or '(empty)'}={count}" for name, count in sorted(item["domains"].items()))
        invalid = {k: v for k, v in item["statuses"].items() if k != STATUS_OK}
        extra = f"  excluded: {invalid}" if invalid else ""
        print(
            f"  {item['case_id']:<5} expected {item['expected_domain']:<11} "
            f"{item['matches']}/{item['valid_runs']} ({accuracy})  [{domains}]{extra}"
        )
    if summary["accuracy"] is not None:
        print(
            f"  overall accuracy {summary['accuracy']:.1%}; spent ${summary['usd']:.2f} "
            "(every billed attempt, at the model that answered it)"
        )


# ═══════════ CLI ═══════════

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--cases-file",
        action="append",
        help=f"JSONL case file (repeatable). Default: {EVAL_CASES_PATH.name}",
    )
    parser.add_argument("--cases", help="Comma-separated case IDs (default: every case in the files)")
    parser.add_argument("--repeats", type=int, default=5, help="Runs per case (default: 5)")
    parser.add_argument(
        "--model",
        default="haiku",
        help="haiku, sonnet, or an exact model id with a recorded price (default: haiku)",
    )
    parser.add_argument(
        "--spend",
        action="store_true",
        help="Actually call the provider. Without it nothing is called and only the estimate is printed.",
    )
    parser.add_argument(
        "--max-usd",
        type=float,
        help="With --spend: refuse to start if the worst case (the billing ceiling) exceeds this many dollars",
    )
    parser.add_argument("--report", default=DEFAULT_REPORT_DIR, help="Directory for the JSON results")
    return parser


async def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.repeats < 1:
        parser.error("--repeats must be at least 1")
    try:
        model = resolve_model(args.model)
        case_files = args.cases_file or [str(EVAL_CASES_PATH)]
        ids = {item.strip() for item in args.cases.split(",") if item.strip()} if args.cases else None
        cases = select_cases(case_files, ids)
    except ValueError as exc:
        parser.error(str(exc))

    estimate = estimate_cost(cases, model, args.repeats)
    print_estimate(estimate, case_files=case_files)

    if not args.spend:
        print("\nDry run: no provider was called. Add --spend to run it.")
        return 0
    if estimate["worst_case"]["usd"] is None:
        print(
            "\nREFUSED: the worst case cannot be bounded: no price is recorded for "
            f"{', '.join(estimate['worst_case']['unpriced_models'])}, which the gateway may call "
            "as a fallback. Record its price before spending. No provider was called."
        )
        return 2
    if args.max_usd is not None and estimate["worst_case"]["usd"] > args.max_usd:
        print(
            f"\nREFUSED: worst-case estimate ${estimate['worst_case']['usd']:.2f} exceeds "
            f"--max-usd ${args.max_usd:.2f}. No provider was called."
        )
        return 2
    problems = preflight_problems(model)
    if problems:
        print("\nREFUSED before any provider call:")
        for problem in problems:
            print(f"  - {problem}")
        return 2

    runs = []
    with classify_model(model):
        for case in cases:
            for repeat in range(1, args.repeats + 1):
                run = await run_once(case, model, repeat)
                runs.append(run)
                print(describe_run(run))

    summary = summarize_runs(cases, runs, model)
    print_results(summary)

    report_dir = Path(args.report)
    report_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    report_path = report_dir / f"classify_only_{model}_{stamp}.json"
    report_path.write_text(
        json.dumps(
            {
                "timestamp": datetime.now().isoformat(),
                "case_files": case_files,
                "temperature": MODEL_ROUTING[PHASE].temperature,
                "estimate": estimate,
                "summary": summary,
                "runs": runs,
            },
            indent=2,
        )
    )
    print(f"Results written to {report_path}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
