"""Rejudge saved Gate A outputs offline. An analysis tool: not part of Gate A, not a gate.

Takes a report directory written by run_evals (its summary.json and the full
output of each case in cases/<id>.json, as Gate A uploads them) and runs only a
judge again. No phase of the workflow runs, so the outputs, and therefore the
deterministic checks, are exactly those of the original run; the script
recomputes them and reports any difference. Gate A itself is unchanged:
run_evals.py keeps its holistic judge.

Before anything else it checks that the saved outputs are what the original
judge saw: the serialized compact view of every case must have the length the
original run recorded (provenance judge.input_chars_pre_truncation). A case
whose length differs is refused.

By default it calls no provider: it builds every judge prompt locally, prints
the estimated cost and exits. Calling the judge requires --spend and --max-usd,
and is refused when the worst case exceeds --max-usd.
For the promotion protocol, --promotion-run 1 or 2 limits each case to one
attempt and each run to USD 1. See REJUDGE_PROTOCOL.md before spending.

Two judges can be run on the same outputs (--design):

* ``a`` (default): the per-requirement judge of evals/judge_verdicts.py, with
  its own prompt, max_tokens (JUDGE_MAX_TOKENS below) and score: verdicts with
  verified passages; judge_overall computed in code. "passed" applies Gate A's
  pass_fail to that score, as a counterfactual.
* ``current``: Gate A's own holistic 0-100 judge, sending exactly what
  run_evals.judge_case() sends (JUDGE_PROMPT_TEMPLATE, max_tokens 1000), as a
  control for run-to-run noise.

A judgment counts only if the judge model itself answered: a case whose
provider-observed model (provenance effective_model) is not JUDGE_MODEL, or
whose call used a fallback, is recorded as invalid and not scored.

--rescore DIR [DIR ...] calls nothing: it takes the raw judge responses saved
by earlier --design a runs and scores them again under the current rules. A
case is rescored only if its saved response rules on exactly the requirements
the current rules put to the judge; the others are listed with the cost of
judging them again, which needs --spend like any other run.

Usage (from mas/):
    python -m evals.rejudge --report path/to/gate-a-report             # estimate only
    python -m evals.rejudge --report path/to/gate-a-report \
        --rescore evals/out/rejudge/RUN1 evals/out/rejudge/RUN2        # offline, free
    python -m evals.rejudge --report path/to/gate-a-report --design current
    python -m evals.rejudge --report path/to/gate-a-report --cases G01,G04
    python -m evals.rejudge --report path/to/gate-a-report \\
        --spend --max-usd 15                                            # billable

The results go to a new directory (default evals/out/rejudge/<UTC time>), never
into the report directory: summary.json with, per case, the original score and
verdict, the new judge record (raw response, verified verdicts, Q, C, caps) and
the recomputed deterministic checks; and table.md, one row per case.

The standard worst case uses estimated input and includes every
request the judge call may send (every model the gateway may fall back to,
every gateway retry and every retry the provider SDK makes on its own), each
answered at that model's max_tokens and priced at that model.
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import hashlib
import json
import math
import sys
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from functools import partial
from pathlib import Path
from typing import Optional
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import llm_client  # noqa: E402
from config import ModelConfig, Provider, RUNTIME_LAYER  # noqa: E402
from evals import judge_verdicts  # noqa: E402
from evals import provenance, rejudge_budget, release_gates  # noqa: E402
from evals import run_evals as ev  # noqa: E402
# Prices and retry counts are taken from the classify-only check so the two
# estimates cannot drift apart.
from evals.run_classify_only import (  # noqa: E402
    GATEWAY_TRIES_PER_CANDIDATE,
    PRICING_USD_PER_MTOK,
    SDK_REQUESTS_PER_TRY,
    usd,
)
from runtime import provider_gateway  # noqa: E402
from runtime.provider_gateway import select_model_candidates  # noqa: E402

PHASE = "eval_judge"
DEFAULT_OUT_ROOT = "evals/out/rejudge"

# Output cap for one --design a call. Its response holds a verdict and up to
# three passages per requirement plus four ratings and a rationale; the longest
# seen in the rejudges of Gate A run 48844214053 was 834 tokens.
JUDGE_MAX_TOKENS = 2000

# Measured 3.40-3.86 characters per input token on the judge prompts of Gate A
# run 48844214053 (artifact 16556928100). 3.0 overestimates on purpose.
CHARS_PER_TOKEN_ESTIMATE = 3.0
# Not measured yet: a judge response is about 300 tokens of ratings, failures
# and rationale plus about 60 per requirement (passages of about 25 words in
# all). The worst case does not use these: it bills every call at max_tokens.
TYPICAL_OUTPUT_TOKENS_BASE = 300
TYPICAL_OUTPUT_TOKENS_PER_REQUIREMENT = 60
# The holistic judge answered in 114-372 output tokens in that run.
CURRENT_TYPICAL_OUTPUT_TOKENS = 400
# judge_case() at 709d8aa asked for at most 1000 output tokens.
CURRENT_JUDGE_MAX_TOKENS = 1000

DESIGN_A = "a"
DESIGN_CURRENT = "current"
DESIGNS = (DESIGN_A, DESIGN_CURRENT)

# How a case ended, so a response that could not be scored is never read as a
# low score.
OUTCOME_SCORED = "scored"
OUTCOME_PARSE_ERROR = "parse_error"
OUTCOME_CUT_AT_MAX_TOKENS = "cut_at_max_tokens"
OUTCOME_PROVIDER_ERROR = "provider_error"
OUTCOME_VERIFICATION_ERROR = "verification_error"
OUTCOME_INVALID_MODEL = "invalid_model"
# judge_case() makes one judge call per case; a response that does not parse is
# scored 0, never retried.
JUDGE_CALLS_PER_CASE = 1

# The deterministic fields of a case, as run_evals records them.
DETERMINISTIC_FIELDS = (
    "domain_match",
    "hypothesis_count_ok",
    "frameworks_covered",
    "must_mention_hits",
    "must_not_mention_violations",
    "data_labeling_correct",
    "citation_resolvability_ok",
)


class RefusedError(Exception):
    """A reason to stop before any provider call."""


# ═══════════ inputs ═══════════


@dataclasses.dataclass
class Item:
    case: dict
    output: dict
    original: dict  # the case's entry in the report's summary.json
    built: judge_verdicts.JudgePrompt

    def current_prompt(self) -> str:
        """The prompt run_evals.judge_case() sends (Gate A's holistic judge)."""
        case = self.case
        return ev.JUDGE_PROMPT_TEMPLATE.format(
            brief=case["brief"],
            expected_domain=case["expected_domain"],
            min_h=case["min_hypotheses"],
            max_h=case["max_hypotheses"],
            required_fw=", ".join(case.get("must_contain_frameworks", [])),
            must_mention=", ".join(case.get("strategy_must_mention", [])),
            must_not_mention=", ".join(case.get("strategy_must_not_mention", [])),
            data_based=case.get("data_based_expected", False),
            output=self.built.judge_input,
        )


def load_items(report_dir: Path, subset: Optional[set[str]] = None) -> tuple[list[Item], list[str]]:
    """The cases of a report that can be rejudged, and notes on those that cannot."""
    summary_path = report_dir / "summary.json"
    if not summary_path.is_file():
        raise RefusedError(f"{summary_path} not found")
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    golden = {case["id"]: case for case in ev.load_cases()}
    items: list[Item] = []
    notes: list[str] = []
    mismatched: list[str] = []
    for original in summary.get("cases", []):
        case_id = str(original.get("case_id", ""))
        if subset is not None and case_id not in subset:
            continue
        if case_id not in golden:
            notes.append(f"{case_id}: not a golden case; skipped")
            continue
        path = ev.case_output_path(report_dir, case_id)
        if not path.is_file():
            notes.append(f"{case_id}: no saved output ({path.name}); skipped")
            continue
        output = json.loads(path.read_text(encoding="utf-8"))
        built = judge_verdicts.build_judge_prompt(golden[case_id], output)
        recorded = ((original.get("provenance") or {}).get("judge") or {}).get(
            "input_chars_pre_truncation"
        )
        if recorded is None:
            notes.append(f"{case_id}: the original judge input length was not recorded; not checked")
        elif recorded != len(built.serialized_output):
            mismatched.append(f"{case_id} (recorded {recorded}, rebuilt {len(built.serialized_output)})")
        items.append(Item(golden[case_id], output, original, built))
    if subset is not None:
        found = {item.case["id"] for item in items}
        notes.extend(f"{case_id}: not in the report; skipped" for case_id in sorted(subset - found))
    if mismatched:
        raise RefusedError(
            "the saved outputs do not rebuild what the original judge saw: " + ", ".join(mismatched)
        )
    return items, notes


# ═══════════ estimate ═══════════


def judge_config_for(design: str) -> ModelConfig:
    if design == DESIGN_CURRENT:
        return ModelConfig(
            provider=Provider.ANTHROPIC,
            model=ev.JUDGE_MODEL,
            max_tokens=CURRENT_JUDGE_MAX_TOKENS,
            temperature=0.0,
        )
    return ModelConfig(
        provider=Provider.ANTHROPIC,
        model=ev.JUDGE_MODEL,
        max_tokens=JUDGE_MAX_TOKENS,
        temperature=0.0,
    )


def prompt_for(item: Item, design: str) -> str:
    return item.current_prompt() if design == DESIGN_CURRENT else item.built.prompt


def input_tokens_estimate(item: Item, design: str = DESIGN_A) -> int:
    chars = len(ev.JUDGE_SYSTEM_PROMPT) + len(prompt_for(item, design))
    return math.ceil(chars / CHARS_PER_TOKEN_ESTIMATE)


def typical_output_tokens(item: Item, design: str = DESIGN_A) -> int:
    if design == DESIGN_CURRENT:
        return CURRENT_TYPICAL_OUTPUT_TOKENS
    return TYPICAL_OUTPUT_TOKENS_BASE + TYPICAL_OUTPUT_TOKENS_PER_REQUIREMENT * len(item.built.judged)


def _label(config) -> str:
    return f"{config.provider.value}/{config.model}"


def gateway_candidates(design: str = DESIGN_A) -> tuple[list, list]:
    """The models the gateway may call for one judge request, and those it skips.

    The gateway's own candidate list for the judge's config_override, filtered as
    DefaultProviderGateway.call filters it: a supported provider with an API key.
    Anthropic is counted even without a key, because --spend refuses without one.
    """
    available = {Provider.ANTHROPIC: True, Provider.OPENAI: bool(llm_client.OPENAI_API_KEY)}
    supported = provider_gateway.V7_SUPPORTED_PROVIDERS
    candidates = [
        config for config, _ in select_model_candidates(PHASE, config_override=judge_config_for(design))
    ]

    def called(config) -> bool:
        return config.provider in supported and available.get(config.provider, False)

    return [c for c in candidates if called(c)], [c for c in candidates if not called(c)]


def estimate_cost(items: list[Item], design: str = DESIGN_A, *, promotion: bool = False) -> dict:
    per_case = [
        {
            "case_id": item.case["id"],
            "requirements": len(item.built.requirements),
            "input_tokens": input_tokens_estimate(item, design),
            "typical_output_tokens": typical_output_tokens(item, design),
        }
        for item in items
    ]
    total_in = sum(row["input_tokens"] for row in per_case)
    total_out = sum(row["typical_output_tokens"] for row in per_case)
    if promotion:
        tried, skipped = [judge_config_for(design)], []
        tries, sdk_requests = 1, {Provider.ANTHROPIC: 1}
    else:
        tried, skipped = gateway_candidates(design)
        tries, sdk_requests = GATEWAY_TRIES_PER_CANDIDATE, SDK_REQUESTS_PER_TRY
    precision = 6 if promotion else 4
    unpriced = [
        _label(c) for c in tried if c.model not in PRICING_USD_PER_MTOK or c.provider not in sdk_requests
    ]
    per_model = []
    for config in tried:
        if _label(config) in unpriced:
            continue
        requests = JUDGE_CALLS_PER_CASE * tries * sdk_requests[config.provider]
        input_tokens = total_in * requests
        output_tokens = config.max_tokens * requests * len(items)
        per_model.append(
            {
                "model": _label(config),
                "calls": requests * len(items),
                "max_tokens": config.max_tokens,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "usd": round(usd(input_tokens, output_tokens, config.model), precision),
            }
        )
    return {
        "design": design,
        "model": ev.JUDGE_MODEL,
        "max_tokens": judge_config_for(design).max_tokens,
        "cases": len(items),
        "chars_per_token_estimate": CHARS_PER_TOKEN_ESTIMATE,
        "per_case": per_case,
        "typical": {
            "calls": len(items) * JUDGE_CALLS_PER_CASE,
            "input_tokens": total_in,
            "output_tokens": total_out,
            "usd": round(usd(total_in, total_out, ev.JUDGE_MODEL), 4),
        },
        "worst_case": {
            "usd": None if unpriced else round(sum(row["usd"] for row in per_model), precision),
            "gateway_tries_per_model": tries,
            "sdk_requests_per_try": {p.value: n for p, n in sdk_requests.items()},
            "per_model": per_model,
            "unpriced_models": unpriced,
            "skipped_models": [_label(c) for c in skipped],
        },
    }


def print_estimate(estimate: dict, *, report_dir: Path, notes: list[str]) -> None:
    print("Rejudge (only the judge runs; the saved outputs are reused)")
    print(f"  report:       {report_dir}")
    print(f"  design:       {estimate['design']}")
    print(f"  judge:        {estimate['model']}  max_tokens: {estimate['max_tokens']}  temperature: 0.0")
    print(f"  cases:        {estimate['cases']}")
    for note in notes:
        print(f"  note:         {note}")
    typical, worst = estimate["typical"], estimate["worst_case"]
    print(
        f"  typical:      {typical['calls']} calls, ~{typical['input_tokens']:,} in + "
        f"~{typical['output_tokens']:,} out tokens = ${typical['usd']:.2f}"
    )
    if worst["usd"] is None:
        print(f"  worst case:   unknown: no price is recorded for {', '.join(worst['unpriced_models'])}")
    else:
        sdk = ", ".join(f"{n} {p}" for p, n in worst["sdk_requests_per_try"].items())
        print(
            f"  worst case:   ${worst['usd']:.6f} with estimated input. Per case "
            f"{len(worst['per_model'])} models x {worst['gateway_tries_per_model']} gateway tries x "
            f"SDK requests per try ({sdk}), every response at that model's max_tokens"
        )
        for row in worst["per_model"]:
            print(f"                {row['model']} (max_tokens {row['max_tokens']}): {row['calls']} calls = ${row['usd']:.2f}")
    if worst["skipped_models"]:
        print(f"  not counted:  {', '.join(worst['skipped_models'])} (unsupported provider or no API key)")


# ═══════════ execution (only with --spend) ═══════════


def preflight_problems() -> list[str]:
    """Reasons not to call a provider at all. Makes no provider call."""
    problems = []
    if not llm_client.ANTHROPIC_API_KEY:
        problems.append("ANTHROPIC_API_KEY is not set")
    if RUNTIME_LAYER.cache_enabled:
        problems.append(
            "the semantic response cache is enabled (SEMANTIC_CACHE_ENABLED); "
            "a cached answer would not be a new judgment"
        )
    # Taken from the eval harness, as run_classify_only takes its telemetry binding.
    if ev.configured_posture() != "off":
        problems.append(
            "provider telemetry is configured for this process; the eval-local recorder "
            "that observes which model answered cannot be used"
        )
    return problems


def make_recorder(case_id: str):
    """The eval-local recorder that observes which model answered the judge call."""
    return provenance.EvalProvenanceRecorder(case_id=case_id)


def check_validity(judge_record: dict) -> tuple[bool, str]:
    """A judgment counts only if JUDGE_MODEL itself answered, with no fallback."""
    if not judge_record:
        return False, "no judge provenance record"
    effective = judge_record.get("effective_model") or {}
    if effective.get("status") != "valid":
        return False, f"effective_model not observed ({effective.get('status') or 'missing'})"
    if effective.get("value") != ev.JUDGE_MODEL:
        return False, f"effective_model is {effective.get('value')!r}, not {ev.JUDGE_MODEL!r}"
    if judge_record.get("fallback_used"):
        return False, "the gateway used a fallback"
    return True, ""


async def _call_judge(case: dict, output: dict, recorder, prompt: str, config: ModelConfig, *, invoke=None):
    """One judge call, made and recorded the way run_evals.judge_case() makes it."""
    serialized_output = json.dumps(ev._compact_output_for_judge(output), default=str)
    judge_input = serialized_output[: ev.JUDGE_INPUT_MAX_CHARS]
    with ev._shape_observer(recorder):
        async with ev.telemetry_scope(
            entry_point=ev.ENTRY_POINT_EVALUATION_JUDGE,
            project_id=f"eval-{case['id']}",
            run_id=f"eval-{case['id']}",
            phase="eval_judge",
            expected_phases=("eval_judge",),
            **ev._provenance_session_kwargs(recorder),
        ):
            call = invoke or ev.call_llm
            resp = await call(
                "eval_judge",
                ev.JUDGE_SYSTEM_PROMPT,
                prompt,
                config_override=config,
                project_id=f"eval-{case['id']}",
            )
    ev._record_judge_provenance(
        recorder,
        judge_config=config,
        pre_truncation_chars=len(serialized_output),
        post_truncation_chars=len(judge_input),
        response=resp,
    )
    return resp


async def judge_case_a(case: dict, output: dict, recorder, built: judge_verdicts.JudgePrompt,
                       *, promotion: bool = False) -> judge_verdicts.JudgeOutcome:
    """The per-requirement judge: its own prompt, cap and score."""
    call = partial(_call_judge, invoke=rejudge_budget.call_once) if promotion else _call_judge
    resp = await call(case, output, recorder, built.prompt, judge_config_for(DESIGN_A))
    return judge_verdicts.score_judge_response(case, output, built, resp, max_tokens=JUDGE_MAX_TOKENS)


async def judge_case_current(case: dict, output: dict, recorder, prompt: str) -> judge_verdicts.JudgeOutcome:
    """Gate A's holistic judge, sending what run_evals.judge_case() sends, with the raw response kept."""
    resp = await _call_judge(case, output, recorder, prompt, judge_config_for(DESIGN_CURRENT))
    facts = judge_verdicts.response_facts(resp)
    raw = getattr(resp, "text", "") or ""
    if not resp.ok:
        return judge_verdicts.JudgeOutcome(
            0, f"judge error: {resp.error}", {"status": "provider_error", "raw_response": raw, **facts}
        )
    try:
        data = ev.parse_json(raw)
        if not isinstance(data, dict):
            raise ValueError("judge response did not contain a JSON object")
        if "score" not in data:
            raise ValueError("judge response missing score")
        score = int(data["score"])
    except Exception as e:
        return judge_verdicts.JudgeOutcome(
            0, f"judge parse error: {e}", {"status": "parse_error", "raw_response": raw, "error": str(e), **facts}
        )
    rationale = data.get("rationale", "")
    return judge_verdicts.JudgeOutcome(
        score,
        rationale,
        {
            "status": "scored",
            "design": DESIGN_CURRENT,
            "raw_response": raw,
            **facts,
            "judge_overall": score,
            "critical_failures": data.get("critical_failures", []),
            "rationale": rationale,
        },
    )


def outcome_of(verdicts: dict, valid: bool) -> str:
    status = verdicts.get("status")
    # No answer at all: a provider failure, whatever model would have answered.
    if status == "provider_error":
        return OUTCOME_PROVIDER_ERROR
    if not valid:
        return OUTCOME_INVALID_MODEL
    if status == "parse_error" and verdicts.get("stop_reason") == "max_tokens":
        return OUTCOME_CUT_AT_MAX_TOKENS
    return {
        "scored": OUTCOME_SCORED,
        "parse_error": OUTCOME_PARSE_ERROR,
        "provider_error": OUTCOME_PROVIDER_ERROR,
        "verification_error": OUTCOME_VERIFICATION_ERROR,
    }.get(status, str(status))


def actual_usd(record: dict) -> Optional[float]:
    """The cost of one judge call.

    The gateway's accumulated cost_usd when it is there: it sums every attempt,
    each at its own model's price, whereas model_used names only the model that
    answered last. Otherwise (records saved without it) the tokens are priced
    at the model that answered.
    """
    cost = record.get("cost_usd")
    if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost > 0:
        return round(float(cost), 6)
    model = str(record.get("model_used") or "")
    tokens_in, tokens_out = record.get("input_tokens"), record.get("output_tokens")
    if not isinstance(tokens_in, int) or not isinstance(tokens_out, int):
        return None
    for known in PRICING_USD_PER_MTOK:
        if model == known or model.startswith(known + "-"):
            return usd(tokens_in, tokens_out, known)
    return None


def compare_deterministic(original: dict, rescored: ev.CaseResult) -> dict:
    return {
        name: {"original": original.get(name), "rejudge": getattr(rescored, name)}
        for name in DETERMINISTIC_FIELDS
        if original.get(name) != getattr(rescored, name)
    }


def output_sha256(item: Item) -> str:
    """Bind a judgment to the entire saved output, including text beyond the judge window."""
    return hashlib.sha256(json.dumps(item.output, separators=(",", ":")).encode()).hexdigest()


def judge_minimum() -> Optional[int]:
    """Observe the bar used by pass_fail without duplicating its threshold here."""
    probe = ev.CaseResult(
        case_id="probe", domain_match=True, hypothesis_count_ok=True,
        frameworks_covered=1.0, must_mention_hits=1.0, data_labeling_correct=True,
    )
    for score in range(101):
        probe.judge_overall = score
        if ev.pass_fail(probe):
            return score
    return None


async def rejudge_item(item: Item, design: str = DESIGN_A, *, promotion: bool = False) -> dict:
    case_id = item.case["id"]
    result = ev.score_deterministic(item.case, item.output)
    result.judge_window = ev.build_judge_window(item.output)
    recorder = make_recorder(case_id)
    if design == DESIGN_CURRENT:
        judged = await judge_case_current(item.case, item.output, recorder, item.current_prompt())
    else:
        judged = await judge_case_a(item.case, item.output, recorder, item.built, promotion=promotion)
    judge_record = getattr(recorder, "judge_record", {}) or {}
    valid, invalid_reason = check_validity(judge_record)
    outcome = outcome_of(judged.verdicts, valid)
    result.provenance = {"judge": judge_record}
    if outcome in (OUTCOME_INVALID_MODEL, OUTCOME_PROVIDER_ERROR):
        # Not scored: no judgment by the judge model to measure.
        result.judge_overall, result.passed = None, None
        result.judge_rationale = judged.rationale if outcome == OUTCOME_PROVIDER_ERROR else ""
    else:
        result.judge_overall, result.judge_rationale = judged.score, judged.rationale
        result.passed = ev.pass_fail(result)
    return {
        "case_id": case_id,
        "design": design,
        "outcome": outcome,
        "invalid_reason": invalid_reason,
        "original": {
            "judge_overall": item.original.get("judge_overall"),
            "judge_rationale": item.original.get("judge_rationale"),
            "passed": item.original.get("passed"),
        },
        "prompt_sha256": prompt_sha256(prompt_for(item, design)),
        "output_sha256": output_sha256(item),
        "deterministic_differences": compare_deterministic(item.original, result),
        "usd": actual_usd(judged.verdicts),
        # Gate A's CaseResult has no judge_verdicts field: the record is kept beside it.
        "rejudge": {**dataclasses.asdict(result), "judge_verdicts": judged.verdicts},
    }


def _fmt(value) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.2f}"
    return str(value)


def table(rows: list[dict]) -> str:
    head = (
        "| case | old score | old pass | new overall | Q | C | met/req | met literal/judge | unverified | wrong section "
        "| violations | disagreements | met w/o term | caps | new pass | outcome |\n"
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"
    )
    lines = [head]
    for row in rows:
        verdicts = row["rejudge"]["judge_verdicts"]
        counts = verdicts.get("counts") or {}
        caps = ",".join(c["cap"] for c in verdicts.get("caps_applied") or []) or "-"
        met = (
            f"{verdicts.get('requirements_met')}/{verdicts.get('requirements_required')}"
            if verdicts.get("status") == "scored"
            else "-"
        )
        lines.append(
            "| " + " | ".join(
                [
                    row["case_id"],
                    _fmt(row["original"]["judge_overall"]),
                    _fmt(row["original"]["passed"]),
                    _fmt(row["rejudge"]["judge_overall"]),
                    _fmt(verdicts.get("Q")),
                    _fmt(verdicts.get("C")),
                    met,
                    f"{_fmt(counts.get('met_literal'))}/{_fmt(counts.get('met_judge'))}",
                    _fmt(counts.get("quotes_unverified")),
                    _fmt(counts.get("wrong_section")),
                    _fmt(counts.get("violations")),
                    _fmt(counts.get("disagreements")),
                    _fmt(counts.get("met_without_term_in_quote")),
                    caps,
                    _fmt(row["rejudge"]["passed"]),
                    row.get("outcome", verdicts.get("status", "")),
                ]
            ) + " |"
        )
    return "\n".join(lines)


def _cell(text) -> str:
    return str(text if text is not None else "").replace("|", "\\|").replace("\n", " ")


def review_markdown(rows: list[dict]) -> str:
    """Every requirement met on the judge's word (not by a literal match), for review."""
    items = [
        (row["case_id"], item)
        for row in rows
        for item in (row["rejudge"]["judge_verdicts"] or {}).get("requirements") or []
        if item.get("status") == judge_verdicts.STATUS_MET
        and item.get("origin") == judge_verdicts.ORIGIN_JUDGE
    ]
    lines = [
        "# Requirements met by the judge (not by a literal match)",
        "",
        f"{len(items)} requirements. Each was counted as met because the judge said present",
        "and every one of its passages was found in what the judge received. Whether the",
        "passages really show the requirement is a judgment the code cannot check.",
        "Passages are separated by ` ‖ `.",
        "",
        "| case | requirement | kind | term | phase | words beyond name | term in passages | passages |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for case_id, item in items:
        cells = (
            case_id,
            item["id"],
            item["kind"],
            item["term"],
            ", ".join(item.get("quote_phases") or []),
            item.get("quote_own_words"),
            "yes" if item.get("quote_contains_term") else "no",
            " ‖ ".join(q["text"] for q in item.get("quotes") or []),
        )
        lines.append("| " + " | ".join(_cell(value) for value in cells) + " |")
    return "\n".join(lines) + "\n"


def prompt_sha256(prompt: str) -> str:
    """The hash of the prompt sent to the judge, saved with each row for --rescore."""
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def load_prior_rows(dirs: list[str]) -> dict[str, tuple[str, dict]]:
    """The scored --design a rows of earlier rejudge runs, by case (a later directory wins)."""
    rows: dict[str, tuple[str, dict]] = {}
    for directory in dirs:
        summary = json.loads((Path(directory) / "summary.json").read_text(encoding="utf-8"))
        if summary.get("design", DESIGN_A) != DESIGN_A:
            raise RefusedError(f"{directory} is not a --design a run")
        for row in summary.get("cases", []):
            if row.get("outcome") == OUTCOME_SCORED:
                rows[row["case_id"]] = (str(directory), row)
    return rows


def rescore_item(item: Item, source: str, prior: dict) -> tuple[Optional[dict], str]:
    """Score a saved response again under the current rules. Makes no call.

    Returns (row, "") or (None, why the case needs a new judge call).
    """
    # A saved response answers the prompt it was given: rescore it only if the
    # current rules build the same prompt for this output.
    saved_hash = prior.get("prompt_sha256")
    if not saved_hash:
        return None, "the saved row has no prompt hash"
    if saved_hash != prompt_sha256(item.built.prompt):
        return None, "the saved response answered a different prompt"
    saved = prior["rejudge"]["judge_verdicts"]
    raw = saved.get("raw_response") or ""
    try:
        data = ev.parse_json(raw)
        answered = {entry.get("id") for entry in data.get("requirements", []) if isinstance(entry, dict)}
    except Exception:  # noqa: BLE001 - an unreadable saved response needs a new call
        return None, "the saved response cannot be read"
    asked = {req["id"] for req in item.built.judged}
    if answered != asked:
        missing = sorted(asked - answered)
        extra = sorted(answered - asked)
        parts = []
        if missing:
            parts.append(f"no saved verdict for {', '.join(missing)}")
        if extra:
            parts.append(f"saved verdicts for {', '.join(extra)}, no longer put to the judge")
        return None, "; ".join(parts)
    response = ev.LLMResponse(
        text=raw,
        ok=True,
        stop_reason=saved.get("stop_reason") or "",
        model_used=saved.get("model_used") or "",
        provider_used=saved.get("provider_used") or "",
        input_tokens=saved.get("input_tokens"),
        output_tokens=saved.get("output_tokens"),
    )
    judged = judge_verdicts.score_judge_response(
        item.case, item.output, item.built, response, max_tokens=JUDGE_MAX_TOKENS
    )
    result = ev.score_deterministic(item.case, item.output)
    result.judge_window = ev.build_judge_window(item.output)
    result.judge_overall, result.judge_rationale = judged.score, judged.rationale
    result.provenance = prior["rejudge"].get("provenance") or {}
    result.passed = ev.pass_fail(result)
    outcome = outcome_of(judged.verdicts, True)
    return {
        "case_id": item.case["id"],
        "design": DESIGN_A,
        "outcome": outcome,
        "invalid_reason": "",
        "rescored_from": source,
        "prompt_sha256": saved_hash,
        "original": prior["original"],
        "deterministic_differences": compare_deterministic(item.original, result),
        "usd": 0.0,
        "rejudge": {**dataclasses.asdict(result), "judge_verdicts": judged.verdicts},
    }, ""


def write_results(out_dir: Path, summary: dict, rows: list[dict], design: str) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    (out_dir / "table.md").write_text(table(rows) + "\n", encoding="utf-8")
    if design == DESIGN_A:
        (out_dir / "met_by_judge.md").write_text(review_markdown(rows), encoding="utf-8")


def run_rescore(args, items: list[Item], notes: list[str], report_dir: Path, out_dir: Path) -> int:
    try:
        prior = load_prior_rows(args.rescore)
    except (RefusedError, OSError, ValueError) as exc:
        print(f"REFUSED: {exc}. No provider was called.")
        return 2
    rows, pending = [], []
    for item in items:
        case_id = item.case["id"]
        if case_id not in prior:
            pending.append((item, "no scored response saved"))
            continue
        row, why = rescore_item(item, *prior[case_id])
        if row is None:
            pending.append((item, why))
        else:
            rows.append(row)
    print(f"Rescored offline (no provider called): {len(rows)} of {len(items)} cases")
    for row in rows:
        verdicts = row["rejudge"]["judge_verdicts"]
        if row["outcome"] == OUTCOME_SCORED:
            print(f"  [{row['case_id']}] {judge_verdicts.format_summary(verdicts)}")
        else:
            print(f"  [{row['case_id']}] {row['outcome']}: {row['rejudge']['judge_rationale'][:200]}")
    estimate = None
    if pending:
        print("\nThese cases need a new judge call:")
        for item, why in pending:
            print(f"  [{item.case['id']}] {why}")
        estimate = estimate_cost([item for item, _ in pending], DESIGN_A)
        print()
        print_estimate(estimate, report_dir=report_dir, notes=[])
        cases = ",".join(item.case["id"] for item, _ in pending)
        print(f"\nTo judge them: --design a --cases {cases} --spend --max-usd N")
    summary = {
        "kind": "rejudge",
        "mode": "rescore",
        "design": DESIGN_A,
        "schema_version": judge_verdicts.SCHEMA_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_report": str(report_dir),
        "rescored_from": list(args.rescore),
        "judge_model": ev.JUDGE_MODEL,
        "formula": judge_verdicts.formula(),
        "notes": notes,
        "usd_actual": 0.0,
        "needs_call": [{"case_id": item.case["id"], "reason": why} for item, why in pending],
        "needs_call_estimate": estimate,
        "cases": rows,
    }
    write_results(out_dir, summary, rows, DESIGN_A)
    if rows:
        print("\n" + table(rows))
    print(f"\nWritten to {out_dir}/summary.json, table.md and met_by_judge.md")
    return 0


def default_out_dir() -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return Path(DEFAULT_OUT_ROOT) / stamp


def check_out_dir(out_dir: Path, report_dir: Path) -> None:
    out, report = out_dir.resolve(), report_dir.resolve()
    if out == report or report in out.parents:
        raise RefusedError(f"--out {out_dir} is inside the report directory, which is never written")


# ═══════════ CLI ═══════════


def promotion_fingerprint(items) -> str:
    inputs = sorted((i.case["id"], output_sha256(i), prompt_sha256(i.built.prompt)) for i in items)
    return prompt_sha256(json.dumps([ev.JUDGE_SYSTEM_PROMPT, judge_verdicts.formula(), inputs]))


def promotion_budget(args, report_dir: Path, items: list[Item], notes: list[str]) -> rejudge_budget.Budget:
    if args.design != DESIGN_A or args.cases is not None or args.rescore or not args.out:
        raise ValueError("--promotion-run requires --out PAIR, design a and all cases without --rescore")
    source = json.loads((report_dir / "summary.json").read_bytes())
    ids = sorted(item.case["id"] for item in items)
    if (source.get("provider_gate") != release_gates.GATE_A or source.get("aggregation_errors") != []
            or notes or ids != list(rejudge_budget.CASE_IDS)):
        raise ValueError("expected a complete Gate A report with G01 through G12 exactly once")
    if (ev.JUDGE_MODEL != rejudge_budget.MODEL or JUDGE_MAX_TOKENS != rejudge_budget.MAX_TOKENS
            or JUDGE_CALLS_PER_CASE != 1):
        raise ValueError("unexpected promotion judge configuration")
    rejudge_budget.check_pricing(PRICING_USD_PER_MTOK)
    limit = args.max_usd if args.max_usd is not None else rejudge_budget.RUN_USD
    if limit > rejudge_budget.RUN_USD:
        raise ValueError("promotion runs have a maximum of USD 1 each")
    return rejudge_budget.Budget(args.promotion_run, int(limit * 1_000_000), promotion_fingerprint(items))


def _usd_limit(text: str) -> Decimal:
    try:
        return Decimal(text)
    except InvalidOperation as exc:
        raise argparse.ArgumentTypeError("invalid dollar amount") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Rejudge saved Gate A outputs (estimate only by default)")
    parser.add_argument("--report", required=True, help="Report directory with summary.json and cases/*.json")
    parser.add_argument("--cases", help="Comma-separated case IDs (default: every case with a saved output)")
    parser.add_argument("--out", help=f"Results directory (default: {DEFAULT_OUT_ROOT}/<UTC time>)")
    parser.add_argument("--design", choices=DESIGNS, default=DESIGN_A, help="Judge to run (default: a)")
    parser.add_argument("--spend", action="store_true", help="Call the judge (billable)")
    parser.add_argument("--max-usd", type=_usd_limit, help="Required with --spend: refuse if the worst case exceeds it")
    parser.add_argument("--promotion-run", type=int, choices=(1, 2),
                        help="One attempt per case, up to USD 1. Use the same --out PAIR for both runs.")
    parser.add_argument(
        "--rescore",
        nargs="+",
        metavar="DIR",
        help="Score saved --design a responses from these rejudge runs again, offline",
    )
    return parser


async def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    report_dir = Path(args.report)
    out_dir = Path(args.out) if args.out else default_out_dir()
    subset = {part.strip() for part in args.cases.split(",") if part.strip()} if args.cases else None
    budget = None
    try:
        if args.max_usd is not None and (not args.max_usd.is_finite() or args.max_usd <= 0):
            raise ValueError("--max-usd must be finite and positive")
        check_out_dir(out_dir, report_dir)
        items, notes = load_items(report_dir, subset)
        if args.promotion_run:
            budget = promotion_budget(args, report_dir, items, notes)
            out_dir = out_dir / f"run-{budget.run}"
            check_out_dir(out_dir, report_dir)
    except (RefusedError, OSError, ValueError) as exc:
        print(f"REFUSED: {exc}. No provider was called.")
        return 2
    if not items:
        print("REFUSED: no case to rejudge. No provider was called.")
        return 2
    if args.rescore:
        if args.spend or args.design != DESIGN_A:
            print("REFUSED: --rescore calls nothing and only rescores --design a; drop --spend/--design.")
            return 2
        for directory in args.rescore:
            try:
                check_out_dir(out_dir, Path(directory))
            except RefusedError as exc:
                print(f"REFUSED: {exc}. No provider was called.")
                return 2
        return run_rescore(args, items, notes, report_dir, out_dir)
    estimate = estimate_cost(items, args.design, promotion=bool(budget))
    print_estimate(estimate, report_dir=report_dir, notes=notes)
    if budget:
        print(f"  promotion:    run {budget.run} of 2, limit ${budget.limit_microusd / 1_000_000:.6f}, "
              "no retries or fallback. A request that does not fit stops the run.")

    if not args.spend:
        print("\nDry run: no provider was called. Add --spend --max-usd N to run it.")
        return 0
    worst = estimate["worst_case"]["usd"]
    if args.max_usd is None:
        print("\nREFUSED: --spend requires --max-usd. No provider was called.")
        return 2
    if worst is None:
        print("\nREFUSED: the worst case cannot be priced. No provider was called.")
        return 2
    if Decimal(str(worst)) > args.max_usd:
        print(f"\nREFUSED: worst-case estimate ${worst:.6f} exceeds --max-usd ${args.max_usd:.6f}. No provider was called.")
        return 2
    problems = preflight_problems()
    if problems:
        for problem in problems:
            print(f"REFUSED: {problem}. No provider was called.")
        return 2

    if budget:
        try:
            budget.claim(out_dir)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"REFUSED: cannot start promotion run {budget.run}: {exc}. No provider was called.")
            return 2
    rows = []
    for item in items:
        if budget and not budget.reserve(rejudge_budget.reservation(ev.JUDGE_SYSTEM_PROMPT, item.built.prompt)):
            break
        print(f"  [{item.case['id']}] judging...")
        row = await rejudge_item(item, args.design, promotion=bool(budget))
        rows.append(row)
        if budget:
            budget.settle(row)
            if budget.stopped:
                break
        verdicts = row["rejudge"]["judge_verdicts"]
        if row["outcome"] == OUTCOME_INVALID_MODEL:
            print(f"     INVALID (not scored): {row['invalid_reason']}")
        elif row["outcome"] != OUTCOME_SCORED:
            print(f"     {row['outcome']}: {row['rejudge']['judge_rationale'][:200]}")
        elif args.design == DESIGN_A:
            print(f"     {judge_verdicts.format_summary(verdicts)}")
        else:
            print(f"     score={verdicts.get('judge_overall')}")
        if row["deterministic_differences"]:
            print(f"     WARNING: deterministic checks differ from the original: {row['deterministic_differences']}")

    costs = [row["usd"] for row in rows]
    summary = {
        "kind": "rejudge",
        "design": args.design,
        "schema_version": judge_verdicts.SCHEMA_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_report": str(report_dir),
        "judge_model": ev.JUDGE_MODEL,
        "judge_max_tokens": judge_config_for(args.design).max_tokens,
        "formula": judge_verdicts.formula() if args.design == DESIGN_A else None,
        "outcomes": {name: sum(1 for row in rows if row["outcome"] == name) for name in dict.fromkeys(r["outcome"] for r in rows)},
        "invalid_case_ids": [row["case_id"] for row in rows if row["outcome"] == OUTCOME_INVALID_MODEL],
        "estimate": estimate,
        "notes": notes,
        "usd_actual": None if any(c is None for c in costs) else round(sum(costs), 4),
        "usd_unpriced_cases": [row["case_id"] for row in rows if row["usd"] is None],
        "cases": rows,
    }
    if args.design == DESIGN_A:
        summary.update(
            run_id=str(uuid4()),
            system_prompt_sha256=prompt_sha256(ev.JUDGE_SYSTEM_PROMPT),
            judge_minimum=judge_minimum(),
        )
    if budget:
        summary["budget"] = budget.summary()
        if budget.stopped:
            summary["notes"].append(budget.stopped)
    write_results(out_dir, summary, rows, args.design)
    print("\n" + table(rows))
    spent = summary["usd_actual"]
    print(f"\nActual cost: {'unknown' if spent is None else f'${spent:.2f}'}")
    extra = " and met_by_judge.md" if args.design == DESIGN_A else ""
    print(f"Written to {out_dir}/summary.json, table.md{extra}")
    if budget and budget.stopped:
        print(f"STOPPED: {budget.stopped}. Incomplete evidence. Do not retry.")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
