"""Which phases of a case's output fit inside the judge's input window.

Observational only. Nothing here changes what the judge receives: the harness
still sends ``json.dumps(_compact_output_for_judge(output), default=str)``
sliced to ``JUDGE_INPUT_MAX_CHARS``. This module re-derives, from that same
compact view and that same bound, where each phase's value starts and ends
inside the serialized string, so a reader of the report can tell which phases
the judge actually saw, which one the cut fell in, and which it never saw.

The offsets are exact, not estimated: the serialized string is rebuilt piece by
piece and compared with the real serialization. If the two ever differ, the
window is reported as unavailable rather than guessed.
"""
from __future__ import annotations

import json
from typing import Any, Iterable

SCHEMA_VERSION = "judge_window.v1"

STATUS_COMPUTED = "computed"
STATUS_UNAVAILABLE = "unavailable"

# Per-phase visibility inside the window.
PHASE_FULL = "full"            # the whole value is inside the window
PHASE_PARTIAL = "partial"      # the window ends inside this value
PHASE_EXCLUDED = "excluded"    # the value starts at or after the end of the window
PHASE_ABSENT = "absent"        # the phase ran (or was expected) but is not in the judge view


def describe_judge_window(
    compact: dict,
    *,
    max_chars: int,
    expected_phases: Iterable[str] = (),
) -> dict:
    """Describe how ``compact`` is cut at ``max_chars``.

    ``compact`` is the dict the judge input is serialized from, in its order.
    ``expected_phases`` names phases that should be reported even when they are
    missing from ``compact`` (they are listed as ``absent``). Keys present in
    ``compact`` but not expected are still reported, in their serialized order.
    """
    serialized = json.dumps(compact, default=str)
    pre = len(serialized)
    post = min(pre, max_chars)

    spans: list[tuple[str, int, int]] = []
    pieces: list[str] = []
    position = 1  # after "{"
    for index, (key, value) in enumerate(compact.items()):
        if index:
            position += 2  # ", "
        key_json = json.dumps(key)
        value_json = json.dumps(value, default=str)
        value_start = position + len(key_json) + 2  # ": "
        value_end = value_start + len(value_json)
        spans.append((str(key), value_start, value_end))
        pieces.append(f"{key_json}: {value_json}")
        position = value_end

    if "{" + ", ".join(pieces) + "}" != serialized:
        return {
            "schema_version": SCHEMA_VERSION,
            "status": STATUS_UNAVAILABLE,
            "reason": "serialization_mismatch",
            "max_chars": max_chars,
            "pre_truncation_chars": pre,
            "post_truncation_chars": post,
        }

    phases: list[dict[str, Any]] = []
    seen: set[str] = set()
    for name, start, end in spans:
        seen.add(name)
        length = end - start
        if end <= max_chars:
            status, visible = PHASE_FULL, length
        elif start < max_chars:
            status, visible = PHASE_PARTIAL, max_chars - start
        else:
            status, visible = PHASE_EXCLUDED, 0
        phases.append(
            {
                "phase": name,
                "status": status,
                "value_start": start,
                "value_end": end,
                "chars": length,
                "visible_chars": visible,
                "visible_fraction": round(visible / length, 4) if length else 1.0,
            }
        )
    for name in expected_phases:
        if name not in seen:
            phases.append({"phase": name, "status": PHASE_ABSENT})

    def _names(status: str) -> list[str]:
        return [item["phase"] for item in phases if item["status"] == status]

    partial = _names(PHASE_PARTIAL)
    return {
        "schema_version": SCHEMA_VERSION,
        "status": STATUS_COMPUTED,
        "max_chars": max_chars,
        "pre_truncation_chars": pre,
        "post_truncation_chars": post,
        "truncated": pre > max_chars,
        "cut_in_phase": partial[0] if partial else None,
        "fully_visible_phases": _names(PHASE_FULL),
        "partially_visible_phases": partial,
        "excluded_phases": _names(PHASE_EXCLUDED),
        "absent_phases": _names(PHASE_ABSENT),
        "phases": phases,
    }


def format_judge_window(window: dict) -> str:
    """One console line, e.g. ``classify=full hypotheses=partial(89%) strategy=excluded``."""
    if not window or window.get("status") != STATUS_COMPUTED:
        return "unavailable"
    parts = []
    for item in window.get("phases", []):
        status = item["status"]
        if status == PHASE_PARTIAL:
            parts.append(f"{item['phase']}=partial({item['visible_fraction']:.0%})")
        else:
            parts.append(f"{item['phase']}={status}")
    return " ".join(parts)
