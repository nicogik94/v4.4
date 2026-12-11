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
from typing import Any, Iterable, Optional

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

# Who decided a requirement.
ORIGIN_LITERAL = "literal"  # strategy_must_mention found in strategy by _term_present; not asked
ORIGIN_JUDGE = "judge"      # ruled on by the judge, with a quote

# A literal strategy_must_mention is only the exact normalized phrase, as
# whole words ("reversibility" does not match "irreversibility").
LITERAL_EXACT_PHRASE = "exact_phrase"

# A quote verified across a key/value boundary counts only if its value pieces
# hold at least this many words that are not words of the requirement's name,
# so a key named after the requirement plus a few words is not evidence.
KEY_VALUE_MIN_VALUE_WORDS = 8

# How a verified quote was found.
QUOTE_MODE_CONTIGUOUS = "contiguous"            # inside one text value
QUOTE_MODE_KEY_VALUE = "key_value_boundary"     # split only where a JSON key separates values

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


def literal_must_mentions(requirements: list[dict], received: str) -> dict[str, dict]:
    """The strategy_must_mention terms found literally in the strategy the judge received.

    Literal means the exact normalized phrase, as whole words, inside the text
    values (never the keys) of the "strategy" phase in ``received``. Such a term
    is met without asking the judge. A term whose words occur only apart, or
    only inside longer words, is put to the judge like any other.
    """
    normalize, _ = _text_ops()
    strategy = phase_value_text(received_segments(received), STRATEGY_PHASE, normalize)
    return {
        req["id"]: {"match": LITERAL_EXACT_PHRASE}
        for req in requirements
        if req["kind"] == KIND_MUST_MENTION and _contains(strategy, normalize(req["term"]))
    }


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


def received_segments(received: str) -> list[tuple]:
    """The strings, numbers and literals of a (possibly cut) JSON serialization.

    Each item is (phase, kind, text): ``phase`` is the top-level key it falls
    under, ``kind`` is "key" or "value" and ``text`` is decoded. A string cut
    by the bound is kept up to the cut.
    """
    segments: list[tuple] = []
    depth, phase, i, n = 0, None, 0, len(received)
    while i < n:
        char = received[i]
        if char in "{[":
            depth += 1
            i += 1
        elif char in "}]":
            depth -= 1
            i += 1
        elif char == '"':
            j = i + 1
            while j < n and received[j] != '"':
                j += 2 if received[j] == "\\" else 1
            text = decode_json_text(received[i + 1:min(j, n)])
            k = j + 1
            while k < n and received[k] in " \t\r\n":
                k += 1
            is_key = k < n and received[k] == ":"
            if is_key and depth == 1:
                phase = text
            segments.append((phase, "key" if is_key else "value", text))
            i = j + 1
        elif char in ",: \t\r\n":
            i += 1
        else:
            j = i
            while j < n and received[j] not in ",]}":
                j += 1
            segments.append((phase, "value", received[i:j].strip()))
            i = j
    return segments


def phase_value_text(segments: list[tuple], phase: str, normalize) -> str:
    return " ".join(
        normalize(text) for seg_phase, kind, text in segments if seg_phase == phase and kind == "value"
    ).strip()


def _phase_streams(segments: list[tuple], normalize) -> dict[str, list[tuple]]:
    """Per phase, the normalized words in serialization order: (word, kind, segment index)."""
    streams: dict[str, list[tuple]] = {}
    for index, (phase, kind, text) in enumerate(segments):
        if phase is None:
            continue
        stream = streams.setdefault(phase, [])
        if kind == "key" and text == phase and not stream:
            continue  # the phase's own top-level key
        stream.extend((word, kind, index) for word in normalize(text).split())
    return streams


def _match_across_keys(words: list[str], stream: list[tuple]) -> Optional[str]:
    """Match a quote that crosses fields only where a JSON key separates them.

    Every word of the quote that is not a copied key name must match, in order,
    the words of consecutive text values; a key between two values may be
    copied into the quote or left out. Two values with no key between them
    (array items) are not joined. Returns the matched value text (the pieces,
    without key names), or None.
    """
    for start in range(len(stream)):
        qi, si = 0, start
        last_segment, key_since, keys_copied, pieces = None, False, 0, []
        while qi < len(words) and si < len(stream):
            word, kind, segment = stream[si]
            si += 1
            if kind == "key":
                if word == words[qi]:
                    qi += 1
                    keys_copied += 1
                key_since = True
                continue
            if word != words[qi]:
                break
            if segment != last_segment:
                if last_segment is not None and not key_since:
                    break
                pieces.append([])
            pieces[-1].append(word)
            last_segment, key_since = segment, False
            qi += 1
        if qi == len(words) and pieces and (len(pieces) > 1 or keys_copied):
            return " ".join(" ".join(piece) for piece in pieces)
    return None


def verify(
    normalized: dict,
    requirements: list[dict],
    compact: dict,
    received: str,
    visible_phases: Iterable[str],
    literal: Optional[dict] = None,
) -> list[dict]:
    """Check every verdict's quote against what the judge received.

    ``compact`` is the judge view, ``received`` the exact serialized text the
    judge was sent and ``visible_phases`` the phases at least partly inside it
    (from the judge window). A quote is verified when its normalized text is a
    whole-token substring of one text value of a visible phase, as received, or
    when it crosses fields only at key/value boundaries and each piece is
    literal in a value (see _match_across_keys). ``literal`` holds the
    strategy_must_mention terms met by a literal match, which the judge was not
    asked about.
    """
    literal = literal or {}
    normalize, term_present = _text_ops()
    segments = received_segments(received)
    streams = _phase_streams(segments, normalize)
    visible = [phase for phase in visible_phases if phase in compact]
    # Each text value the judge received, normalized, per visible phase: a
    # contiguous quote must lie inside one of them.
    phase_values = {
        phase: [normalize(text) for seg_phase, kind, text in segments if seg_phase == phase and kind == "value"]
        for phase in visible
    }
    phase_text = {phase: " ".join(values) for phase, values in phase_values.items()}
    all_values = " ".join(phase_text.values())
    strategy_text = phase_text.get(STRATEGY_PHASE, "")

    results: list[dict] = []
    for req in requirements:
        if req["id"] in literal:
            results.append(
                {
                    "id": req["id"],
                    "kind": req["kind"],
                    "term": req["term"],
                    "origin": ORIGIN_LITERAL,
                    "literal_match": literal[req["id"]]["match"],
                    "verdict": None,
                    "quote": "",
                    "status": STATUS_MET,
                    "quote_verified": None,
                    "quote_mode": None,
                    "quote_rejected": "",
                    "quote_phases": [STRATEGY_PHASE],
                    "quote_contains_term": None,
                    "disagreement": False,
                }
            )
            continue
        verdict = normalized["verdicts"][req["id"]]
        quote = verdict["quote"]
        quote_norm = ""
        phases: list[str] = []
        verified = False
        mode = None
        term_text = ""
        rejected = ""
        # The judge reads JSON-escaped text (json.dumps escapes non-ASCII as
        # \uXXXX), so it may copy an escape sequence rather than the character.
        # Both readings are tried; either must be found in the same places.
        for candidate in dict.fromkeys(normalize(text) for text in (quote, decode_json_text(quote)) if text):
            candidate_phases = [
                phase for phase, values in phase_values.items() if any(_contains(v, candidate) for v in values)
            ]
            if candidate_phases:
                quote_norm, phases, verified = candidate, candidate_phases, True
                mode, term_text = QUOTE_MODE_CONTIGUOUS, candidate
                break
            if not quote_norm:
                quote_norm, phases = candidate, candidate_phases
        if not verified:
            for candidate in dict.fromkeys(normalize(text) for text in (quote, decode_json_text(quote)) if text):
                matched = {
                    phase: _match_across_keys(candidate.split(), streams.get(phase, []))
                    for phase in phase_text
                }
                matched = {phase: text for phase, text in matched.items() if text}
                if matched:
                    # Only the value pieces count, and only with enough words of
                    # their own beyond the requirement's name.
                    name_words = set(normalize(req["term"]).split())
                    value_text = next(iter(matched.values()))
                    value_words = sum(1 for word in value_text.split() if word not in name_words)
                    if value_words >= KEY_VALUE_MIN_VALUE_WORDS:
                        phases, verified, mode = list(matched), True, QUOTE_MODE_KEY_VALUE
                        term_text = value_text
                    else:
                        phases = list(matched)
                        rejected = (
                            f"key_value_boundary with {value_words} value words "
                            f"(fewer than {KEY_VALUE_MIN_VALUE_WORDS})"
                        )
                    break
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
                "origin": ORIGIN_JUDGE,
                "literal_match": None,
                "verdict": verdict["verdict"],
                "quote": quote,
                "status": status,
                "quote_verified": verified,
                "quote_mode": mode,
                "quote_rejected": rejected,
                "quote_phases": phases,
                "quote_contains_term": bool(term_text or quote_norm)
                and term_present(req["term"].lower(), term_text or quote_norm),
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
        "met_literal": n(lambda r: r["status"] == STATUS_MET and r.get("origin") == ORIGIN_LITERAL),
        "met_judge": n(lambda r: r["status"] == STATUS_MET and r.get("origin") == ORIGIN_JUDGE),
        "quotes_key_value_boundary": n(lambda r: r.get("quote_mode") == QUOTE_MODE_KEY_VALUE),
        # Met on a verified quote that does not contain the term: a judgment of
        # meaning the code cannot check, counted so a reader can review it.
        "met_without_term_in_quote": n(
            lambda r: r["status"] == STATUS_MET
            and r.get("origin") == ORIGIN_JUDGE
            and not r["quote_contains_term"]
        ),
    }


def format_summary(record: dict) -> str:
    """One line for the console: the score and what it is made of."""
    c = record.get("counts") or {}
    caps = ",".join(cap["cap"] for cap in record.get("caps_applied") or []) or "none"
    return (
        f"overall={record.get('judge_overall')} Q={record.get('Q')} C={record.get('C')} "
        f"({record.get('requirements_met')}/{record.get('requirements_required')} met: "
        f"{c.get('met_literal', 0)} literal, {c.get('met_judge', 0)} judge) "
        f"unverified={c.get('quotes_unverified', 0)} wrong_section={c.get('wrong_section', 0)} "
        f"violations={c.get('violations', 0)} disagreements={c.get('disagreements', 0)} "
        f"met_without_term={c.get('met_without_term_in_quote', 0)} caps={caps}"
    )


def empty_record(status: str, **extra) -> dict:
    return {"schema_version": SCHEMA_VERSION, "status": status, **extra}
