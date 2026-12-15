"""Read two saved rejudges and report the promotion criterion. No provider calls.

Run from mas/ with python -m evals.compare_rejudges --report REPORT RUN1 RUN2.
See REJUDGE_PROTOCOL.md for the review procedure and exit codes.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from evals import judge_verdicts as jv
from evals import rejudge, rejudge_budget, release_gates
from evals import run_evals as ev

PROTOCOL = "rejudge_promotion.v1"
CASE_IDS = rejudge_budget.CASE_IDS
MODEL = rejudge_budget.MODEL
MAX_TOKENS = rejudge_budget.MAX_TOKENS
MINIMUM = 65
BUDGET = rejudge_budget.PAIR_USD


@dataclass
class Run:
    run_id: str
    summary_sha256: str
    results: dict[str, str]
    cost: Decimal
    budget: dict | None


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _index(rows):
    by_id = {row["case_id"]: row for row in rows}
    _require(len(rows) == len(CASE_IDS) and set(by_id) == set(CASE_IDS),
             "expected G01 through G12 exactly once")
    return by_id


def _check_config(summary):
    # Compare both runs to the protocol. Identical drift in both is still drift.
    formula = jv.formula()
    _require(formula["weights"] == {"W_QUALITY": 0.4, "W_COVERAGE": 0.6}
             and formula["caps"] == {"domain_mismatch": 60, "forbidden_term_recommended": 40}
             and rejudge.judge_minimum() == MINIMUM and ev.JUDGE_MODEL == MODEL
             and rejudge.JUDGE_MAX_TOKENS == MAX_TOKENS, "local scoring configuration changed")
    _require("mode" not in summary and "rescored_from" not in summary and summary["notes"] == [],
             "expected a direct run without skipped or unchecked cases")
    expected = {
        "kind": "rejudge", "design": rejudge.DESIGN_A, "schema_version": jv.SCHEMA_VERSION,
        "judge_model": MODEL, "judge_max_tokens": MAX_TOKENS, "judge_minimum": MINIMUM,
        "formula": formula, "system_prompt_sha256": rejudge.prompt_sha256(ev.JUDGE_SYSTEM_PROMPT),
        "invalid_case_ids": [], "usd_unpriced_cases": [],
    }
    for field, value in expected.items():
        _require(summary[field] == value, f"unexpected {field}")


def _check_case(item, row):
    """Replay the original, unedited response locally, including parse failures."""
    case_id = item.case["id"]
    result = row["rejudge"]
    record = result["provenance"]["judge"]
    saved = result["judge_verdicts"]
    _require(row["design"] == rejudge.DESIGN_A and "rescored_from" not in row
             and result["case_id"] == case_id and not row["invalid_reason"], "invalid case identity")
    _require(row["output_sha256"] == rejudge.output_sha256(item), "changed source output")
    _require(row["prompt_sha256"] == rejudge.prompt_sha256(item.built.prompt), "changed prompt")
    valid, why = rejudge.check_validity(record)
    _require(valid, why)
    _require(record["requested_provider"] == record["used_provider"] == "anthropic"
             and record["requested_model"] == MODEL and record["requested_temperature"] == 0
             and saved["model_used"] == MODEL and saved["provider_used"] == "anthropic"
             and record["requested_max_tokens"] == MAX_TOKENS and record["response_ok"] is True
             and record["fallback_used"] is False, "invalid judge configuration or response")
    _require(row["outcome"] in (rejudge.OUTCOME_SCORED, rejudge.OUTCOME_PARSE_ERROR)
             and saved["stop_reason"] == "end_turn" and saved["raw_response"].strip(),
             "incomplete or invalid judgment")

    replay = jv.score_judge_response(
        item.case, item.output, item.built,
        ev.LLMResponse(text=saved["raw_response"], stop_reason=saved["stop_reason"]),
        max_tokens=MAX_TOKENS,
    )
    _require(replay.verdicts["status"] == saved["status"] == row["outcome"]
             and replay.score == result["judge_overall"], "judge result differs on replay")
    if row["outcome"] == rejudge.OUTCOME_SCORED:
        for field in ("formula", "requirements", "quality", "judge_overall"):
            _require(saved[field] == replay.verdicts[field], f"changed {field}")

    checks = ev.score_deterministic(item.case, item.output)
    _require(row["deterministic_differences"] == {}
             and not rejudge.compare_deterministic(item.original, checks)
             and not rejudge.compare_deterministic(result, checks), "deterministic checks changed")
    checks.judge_overall = replay.score
    _require(result["passed"] is ev.pass_fail(checks), "inconsistent pass/fail")
    if result["passed"]:
        return "passed"
    # Holding every other check fixed, can a better judge score flip this case?
    checks.judge_overall = 100
    if not ev.pass_fail(checks):
        return "independent_failure"
    if row["outcome"] == rejudge.OUTCOME_PARSE_ERROR:
        # A missing rating or verdict also yields parse_error. We cannot
        # attribute that to quotation format or infer the missing judgment.
        if ev.parse_json(saved["raw_response"]) is not None:
            return "invalid_schema"
        return "format_only"
    return "needs_review"


def _read_run(directory, items, number) -> Run:
    raw = (directory / "summary.json").read_bytes()
    summary = json.loads(raw, object_pairs_hook=_unique_fields)
    _check_config(summary)
    if "budget" in summary:
        rejudge_budget.check_completed(summary, number, rejudge.promotion_fingerprint(items.values()))
    rows = _index(summary["cases"])
    classifications = {}
    total = Decimal(0)
    for case_id, item in items.items():
        row = rows[case_id]
        try:
            classifications[case_id] = _check_case(item, row)
            cost = row["usd"]
            _require(type(cost) in (int, float) and math.isfinite(cost) and cost > 0
                     and cost == rejudge.actual_usd(row["rejudge"]["judge_verdicts"]),
                     "unknown or inconsistent cost")
            total += Decimal(str(cost))
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ValueError(f"{directory} {case_id}: {exc}") from exc
    _require(summary["usd_actual"] == round(sum(row["usd"] for row in rows.values()), 4),
             "inconsistent run total")
    return Run(summary["run_id"], hashlib.sha256(raw).hexdigest(), classifications, total, summary.get("budget"))


def _apply_reviews(reviews, hashes, results):
    _require(reviews["summaries"] == hashes, "review belongs to a different pair of runs")
    for key, review in reviews["failures"].items():
        _require(key in results and results[key] == "needs_review", f"unexpected review for {key}")
        classification = review["classification"]
        _require(classification in ("format_only", "substantive", "ambiguous"),
                 f"{key}: invalid classification")
        for field in ("reviewer", "evidence"):
            _require(isinstance(review[field], str) and review[field].strip(), f"{key}: missing {field}")
        results[key] = classification


def compare(report: Path, first: Path, second: Path, reviews=None) -> dict:
    source = json.loads((report / "summary.json").read_text(encoding="utf-8"), object_pairs_hook=_unique_fields)
    _require(source["provider_gate"] == release_gates.GATE_A and source["aggregation_errors"] == [],
             "expected a complete Gate A report")
    _index(source["cases"])
    loaded, notes = rejudge.load_items(report)
    _require(not notes and len(loaded) == len(CASE_IDS), f"incomplete source report: {notes}")
    items = {item.case["id"]: item for item in loaded}
    runs = [_read_run(directory, items, n) for n, directory in enumerate((first, second), 1)]
    if any(run.budget is not None for run in runs):
        _require(all(run.budget is not None for run in runs)
                 and runs[1].budget["previous_run_id"] == runs[0].run_id, "different promotion pairs")
    ids = [run.run_id for run in runs]
    hashes = [run.summary_sha256 for run in runs]
    total = sum(run.cost for run in runs)
    _require(all(isinstance(v, str) and v.strip() for v in ids) and ids[0] != ids[1],
             "two distinct original runs required")
    results = {f"{n}/{case_id}": run.results[case_id]
               for n, run in enumerate(runs, 1) for case_id in CASE_IDS}
    if reviews is not None:
        _apply_reviews(reviews, hashes, results)

    disagreements = [key for key in CASE_IDS if (results[f"1/{key}"] == "passed")
                     != (results[f"2/{key}"] == "passed")]
    format_only = sorted({key.split("/")[1] for key, value in results.items() if value == "format_only"})
    pending = [key for key, value in results.items() if value in ("needs_review", "ambiguous", "invalid_schema")]
    met = not (disagreements or format_only or pending)
    return {
        "protocol": PROTOCOL, "run_ids": ids, "summaries": hashes,
        "results": results, "agreements": len(CASE_IDS) - len(disagreements),
        "disagreements": disagreements, "format_only_cases": format_only, "pending": pending,
        "reviews": reviews["failures"] if reviews is not None else {},
        "usd_per_run": [float(run.cost) for run in runs], "usd_total": float(total),
        "within_budget": total <= BUDGET, "criterion_met": met,
        "decision": "eligible_for_owner_review" if met and total <= BUDGET else "defer",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, required=True, help="original Gate A report directory")
    parser.add_argument("runs", nargs=2, type=Path, help="two original design A rejudge directories")
    parser.add_argument("--reviews", type=Path, help="case classifications with reviewer and evidence (JSON)")
    args = parser.parse_args(argv)
    try:
        reviews = None
        if args.reviews:
            reviews = json.loads(args.reviews.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields)
            _require(isinstance(reviews, dict), "expected a review object")
        report = compare(args.report, *args.runs, reviews=reviews)
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 0 if report["decision"] == "eligible_for_owner_review" else 1


if __name__ == "__main__":
    sys.exit(main())
