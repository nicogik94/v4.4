"""Per-requirement judge verdicts, verified against what the judge received.

The judge no longer returns a holistic score. For every requirement of a golden
case (each required framework, each term the strategy must mention and each term
it must not mention) it returns a verdict and a short verbatim quote from the
output. This module, which makes no provider call and has no side effects:

* builds the requirement list from the case (``build_requirements``);
* validates the judge's JSON strictly (``validate_response``): a response that
  does not cover every requirement exactly once, or whose quality ratings are
  not integers from 1 to 5, is a parse error, never a partial score;
* verifies every quote in code (``verify``): a quote counts only if, after the
  harness's own text normalization, it occurs in a text *value* (never a JSON
  key) of a phase the judge received, and, for strategy requirements, inside
  the ``strategy`` phase. The phase is located by the code, not taken from the
  judge;
* computes the score from the verified verdicts (``score``).

The score formula is provisional: its weights and caps are named constants so
the report can show every component (Q, C, caps) and the owner can set them.
"""
from __future__ import annotations

import math
import re
from typing import Any, Iterable

SCHEMA_VERSION = "judge_verdicts.v1"

KIND_FRAMEWORK = "framework"
KIND_MUST_MENTION = "strategy_must_mention"
KIND_MUST_NOT_MENTION = "strategy_must_not_mention"

VERDICT_PRESENT = "present"
VERDICT_ABSENT = "absent"
VERDICTS = (VERDICT_PRESENT, VERDICT_ABSENT)

# Per-requirement status after verification.
STATUS_MET = "met"                      # present, quote verified in scope
STATUS_ABSENT = "absent"                # the judge says absent
STATUS_UNVERIFIED = "unverified"        # present, but the quote is not in what the judge received
STATUS_WRONG_SECTION = "wrong_section"  # present, quote verified but outside strategy
STATUS_VIOLATION = "violation"          # forbidden term recommended, quote verified in strategy
STATUS_CLEAR = "clear"                  # forbidden term absent

QUALITY_DIMENSIONS = ("grounding", "concreteness", "data_labeling_honesty", "coherence")
QUALITY_MIN, QUALITY_MAX = 1, 5

STRATEGY_PHASE = "strategy"

# ── Provisional score formula (the owner decides weights, caps and the 65 bar) ──
#
#   Q = (mean of the four quality ratings - 1) / 4 * 100        (0-100)
#   C = requirements met / required requirements (frameworks + must-mention);
#       1.0 when the case has none
#   judge_overall = round(W_QUALITY * Q + W_COVERAGE * 100 * C), then capped:
#       at CAP_DOMAIN_MISMATCH when classify.domain is not the expected domain,
#       at CAP_FORBIDDEN when a forbidden term is recommended (verified quote).
SCORE_WEIGHT_QUALITY = 0.4
SCORE_WEIGHT_COVERAGE = 0.6
SCORE_CAP_DOMAIN_MISMATCH = 60
SCORE_CAP_FORBIDDEN = 40


def _text_ops():
    # Imported lazily: run_evals imports this module, and these two helpers are
    # the same normalization the deterministic checks use.
    from evals.run_evals import _normalize_eval_text, _term_present

    return _normalize_eval_text, _term_present


def _padded(text: str) -> str:
    return f" {text} "


def _contains(haystack_norm: str, needle_norm: str) -> bool:
    """Whole-token containment on normalized text ('cost' does not match 'costly')."""
    return bool(needle_norm) and _padded(needle_norm) in _padded(haystack_norm)


# ═══════════ requirements ═══════════


def build_requirements(case: dict) -> list[dict]:
    """The requirements the judge must rule on, with stable ids, in case order."""
    requirements: list[dict] = []
    groups = (
        ("fw", KIND_FRAMEWORK, case.get("must_contain_frameworks") or []),
        ("mm", KIND_MUST_MENTION, case.get("strategy_must_mention") or []),
        ("mnm", KIND_MUST_NOT_MENTION, case.get("strategy_must_not_mention") or []),
    )
    for prefix, kind, terms in groups:
        for index, term in enumerate(terms, start=1):
            requirements.append({"id": f"{prefix}{index}", "kind": kind, "term": str(term)})
    return requirements


def format_requirements(requirements: list[dict]) -> str:
    if not requirements:
        return "(none for this case: return an empty \"requirements\" list)"
    return "\n".join(f"- {item['id']} [{item['kind']}] {item['term']}" for item in requirements)


# ═══════════ response validation ═══════════


def _is_rating(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return QUALITY_MIN <= value <= QUALITY_MAX
    if isinstance(value, float) and value.is_integer():
        return QUALITY_MIN <= int(value) <= QUALITY_MAX
    return False


def validate_response(data: Any, requirements: list[dict]) -> tuple[dict, list[str]]:
    """Return (normalized response, errors). Any error makes the whole response unusable."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return {}, ["judge response is not a JSON object"]

    expected_ids = [item["id"] for item in requirements]
    items = data.get("requirements")
    verdicts: dict[str, dict] = {}
    if not isinstance(items, list):
        errors.append("missing 'requirements' list")
        items = []
    for item in items:
        if not isinstance(item, dict):
            errors.append("a requirement verdict is not an object")
            continue
        req_id = item.get("id")
        verdict = item.get("verdict")
        quote = item.get("quote", "")
        if req_id not in expected_ids:
            errors.append(f"unknown requirement id {req_id!r}")
            continue
        if req_id in verdicts:
            errors.append(f"duplicate verdict for {req_id}")
            continue
        verdict = verdict.strip().lower() if isinstance(verdict, str) else verdict
        if verdict not in VERDICTS:
            errors.append(f"{req_id}: verdict must be 'present' or 'absent', got {item.get('verdict')!r}")
            continue
        if quote is None:
            quote = ""
        if not isinstance(quote, str):
            errors.append(f"{req_id}: quote must be a string")
            continue
        verdicts[req_id] = {"verdict": verdict, "quote": quote}
    missing = [req_id for req_id in expected_ids if req_id not in verdicts]
    if missing:
        errors.append(f"no verdict for {', '.join(missing)}")

    quality_in = data.get("quality")
    quality: dict[str, int] = {}
    if not isinstance(quality_in, dict):
        errors.append("missing 'quality' object")
    else:
        for dim in QUALITY_DIMENSIONS:
            value = quality_in.get(dim)
            if not _is_rating(value):
                errors.append(f"quality.{dim} must be an integer from {QUALITY_MIN} to {QUALITY_MAX}, got {value!r}")
            else:
                quality[dim] = int(value)

    failures = data.get("critical_failures", [])
    if not isinstance(failures, list) or not all(isinstance(f, str) for f in failures):
        errors.append("'critical_failures' must be a list of strings")
        failures = []

    rationale = data.get("rationale", "")
    if not isinstance(rationale, str):
        errors.append("'rationale' must be a string")
        rationale = ""

    normalized = {
        "verdicts": verdicts,
        "quality": quality,
        "critical_failures": list(failures),
        "rationale": rationale,
    }
    return normalized, errors


# ═══════════ quote verification ═══════════


def _values_text(value: Any) -> str:
    """Every text value under ``value``, joined; dict keys are left out."""
    if isinstance(value, dict):
        return " ".join(_values_text(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return " ".join(_values_text(v) for v in value)
    if value is None:
        return ""
    return str(value)


_ESCAPE = re.compile(r"\\(u[0-9a-fA-F]{4}|.)", re.DOTALL)
_SIMPLE_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", '"': '"', "\\": "\\", "/": "/"}


def decode_json_text(serialized_prefix: str) -> str:
    """Undo JSON string escapes in a (possibly cut) serialization, for text matching."""
    def replace(match: re.Match) -> str:
        token = match.group(1)
        if token.startswith("u") and len(token) == 5:
            return chr(int(token[1:], 16))
        return _SIMPLE_ESCAPES.get(token, token)

    decoded = _ESCAPE.sub(replace, serialized_prefix)
    # Recombine surrogate pairs produced by \\ud83d\\ude00-style escapes.
    return decoded.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def verify(
    normalized: dict,
    requirements: list[dict],
    compact: dict,
    received: str,
    visible_phases: Iterable[str],
) -> list[dict]:
    """Check every verdict's quote against what the judge received.

    ``compact`` is the judge view, ``received`` the exact serialized text the
    judge was sent and ``visible_phases`` the phases at least partly inside it
    (from the judge window). A quote is verified when its normalized text is a
    whole-token substring of a visible phase's values and of the received text.
    """
    normalize, term_present = _text_ops()
    received_norm = normalize(decode_json_text(received))
    phase_text = {
        phase: normalize(_values_text(compact.get(phase)))
        for phase in visible_phases
        if phase in compact
    }
    all_values = " ".join(phase_text.values())
    strategy_text = phase_text.get(STRATEGY_PHASE, "")

    results: list[dict] = []
    for req in requirements:
        verdict = normalized["verdicts"][req["id"]]
        quote = verdict["quote"]
        quote_norm = ""
        phases: list[str] = []
        verified = False
        # The judge reads JSON-escaped text (json.dumps escapes non-ASCII as
        # \uXXXX), so it may copy an escape sequence rather than the character.
        # Both readings are tried; either must be found in the same places.
        for candidate in dict.fromkeys(normalize(text) for text in (quote, decode_json_text(quote)) if text):
            candidate_phases = [p for p, text in phase_text.items() if _contains(text, candidate)]
            if candidate_phases and _contains(received_norm, candidate):
                quote_norm, phases, verified = candidate, candidate_phases, True
                break
            if not quote_norm:
                quote_norm, phases = candidate, candidate_phases
        term_norm = normalize(req["term"])
        scope_text = all_values if req["kind"] == KIND_FRAMEWORK else strategy_text
        literal_in_scope = _contains(scope_text, term_norm)

        if verdict["verdict"] == VERDICT_ABSENT:
            status = STATUS_CLEAR if req["kind"] == KIND_MUST_NOT_MENTION else STATUS_ABSENT
        elif not verified:
            status = STATUS_UNVERIFIED
        elif req["kind"] == KIND_FRAMEWORK:
            status = STATUS_MET
        elif STRATEGY_PHASE not in phases:
            status = STATUS_WRONG_SECTION
        else:
            status = STATUS_VIOLATION if req["kind"] == KIND_MUST_NOT_MENTION else STATUS_MET

        results.append(
            {
                "id": req["id"],
                "kind": req["kind"],
                "term": req["term"],
                "verdict": verdict["verdict"],
                "quote": quote,
                "status": status,
                "quote_verified": verified,
                "quote_phases": phases,
                "quote_contains_term": bool(quote_norm) and term_present(req["term"].lower(), quote_norm),
                # The judge says absent, yet the term occurs literally where the
                # rubric looks for it (strategy; anywhere for a framework). The
                # verdict stands: for a forbidden term a literal mention may be a
                # negation. Reported so a reader can check it.
                "disagreement": verdict["verdict"] == VERDICT_ABSENT and literal_in_scope,
            }
        )
    return results


# ═══════════ score ═══════════


def quality_score(quality: dict[str, int]) -> float:
    """Q = (mean of the four ratings - 1) / 4 * 100."""
    mean = sum(quality[dim] for dim in QUALITY_DIMENSIONS) / len(QUALITY_DIMENSIONS)
    return (mean - QUALITY_MIN) / (QUALITY_MAX - QUALITY_MIN) * 100


def coverage(results: list[dict]) -> tuple[float, int, int]:
    """C = met / required (frameworks + must-mention). 1.0 when there are none."""
    required = [r for r in results if r["kind"] in (KIND_FRAMEWORK, KIND_MUST_MENTION)]
    met = sum(1 for r in required if r["status"] == STATUS_MET)
    return (met / len(required) if required else 1.0), met, len(required)


def _round_half_up(value: float) -> int:
    return int(math.floor(value + 0.5))


def score(results: list[dict], quality: dict[str, int], *, domain_match: bool) -> dict:
    q = quality_score(quality)
    c, met, required = coverage(results)
    base = SCORE_WEIGHT_QUALITY * q + SCORE_WEIGHT_COVERAGE * 100 * c
    caps = []
    capped = base
    if not domain_match:
        caps.append({"cap": "domain_mismatch", "max": SCORE_CAP_DOMAIN_MISMATCH})
        capped = min(capped, SCORE_CAP_DOMAIN_MISMATCH)
    if any(r["status"] == STATUS_VIOLATION for r in results):
        caps.append({"cap": "forbidden_term_recommended", "max": SCORE_CAP_FORBIDDEN})
        capped = min(capped, SCORE_CAP_FORBIDDEN)
    return {
        "judge_overall": _round_half_up(capped),
        "Q": round(q, 2),
        "C": round(c, 4),
        "requirements_met": met,
        "requirements_required": required,
        "uncapped": round(base, 2),
        "caps_applied": caps,
    }


def formula() -> dict:
    """The provisional formula, recorded with every scored case."""
    return {
        "status": "provisional",
        "Q": "(mean(grounding, concreteness, data_labeling_honesty, coherence) - 1) / 4 * 100",
        "C": "met / (frameworks + strategy_must_mention); 1.0 when none",
        "judge_overall": "round(W_QUALITY * Q + W_COVERAGE * 100 * C), then caps",
        "weights": {"W_QUALITY": SCORE_WEIGHT_QUALITY, "W_COVERAGE": SCORE_WEIGHT_COVERAGE},
        "caps": {"domain_mismatch": SCORE_CAP_DOMAIN_MISMATCH, "forbidden_term_recommended": SCORE_CAP_FORBIDDEN},
    }


def counts(results: list[dict]) -> dict:
    def n(predicate) -> int:
        return sum(1 for r in results if predicate(r))

    return {
        "requirements": len(results),
        "quotes_unverified": n(lambda r: r["status"] == STATUS_UNVERIFIED),
        "wrong_section": n(lambda r: r["status"] == STATUS_WRONG_SECTION),
        "violations": n(lambda r: r["status"] == STATUS_VIOLATION),
        "disagreements": n(lambda r: r["disagreement"]),
        # Met on a verified quote that does not contain the term: a judgment of
        # meaning the code cannot check, counted so a reader can review it.
        "met_without_term_in_quote": n(
            lambda r: r["status"] == STATUS_MET and not r["quote_contains_term"]
        ),
    }


def format_summary(record: dict) -> str:
    """One line for the console: the score and what it is made of."""
    c = record.get("counts") or {}
    caps = ",".join(cap["cap"] for cap in record.get("caps_applied") or []) or "none"
    return (
        f"overall={record.get('judge_overall')} Q={record.get('Q')} C={record.get('C')} "
        f"({record.get('requirements_met')}/{record.get('requirements_required')} met) "
        f"unverified={c.get('quotes_unverified', 0)} wrong_section={c.get('wrong_section', 0)} "
        f"violations={c.get('violations', 0)} disagreements={c.get('disagreements', 0)} "
        f"met_without_term={c.get('met_without_term_in_quote', 0)} caps={caps}"
    )


def empty_record(status: str, **extra) -> dict:
    return {"schema_version": SCHEMA_VERSION, "status": status, **extra}
