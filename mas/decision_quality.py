"""Render the one Decision Quality value on every export surface.

Why this exists
───────────────
A pre-pilot run exported ``DQ=40`` from classify and ``DQ=0`` from
``project_state.json``. #132 made ``state.recorded_dq_total`` the single rule
for *what* a project's DQ is, and moved the workspace summary and the
calibration snapshot onto it. The export surfaces were left behind: the
operator classification summary and the dossier still printed the raw classify
list, and the machine archive still published the legacy six-link ``dq``
container, which no workflow code ever fills.

Contract
────────
This module adds no second rule. The total always comes from
``state.recorded_dq_total``; this module only says which recorded values
produced it and renders them the same way everywhere. Every function is pure:
nothing here writes to ``ProjectState``, so exporters stay observational.
An unscored project is ``available=False`` and renders as "Not measured" —
never as zero.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from state import recorded_dq_total

SCHEMA_VERSION = "decision_quality.v1"

SOURCE_CLASSIFY = "classify.dq"
SOURCE_LEGACY = "dq"


@dataclass(frozen=True)
class DQAssessment:
    available: bool
    total: float | None = None
    components: tuple[float, ...] = ()
    source: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "available": self.available,
            "total": self.total,
            "components": list(self.components),
            "source": self.source if self.available else "",
        }


def authoritative_dq(state: Any) -> DQAssessment:
    """The recorded DQ for this run and the values it came from. Pure."""
    total = recorded_dq_total(state)
    if total is None:
        return DQAssessment(available=False)
    classify_values = _numbers(getattr(getattr(state, "classify", None), "dq", None))
    if classify_values and sum(classify_values) > 0:
        return DQAssessment(True, total, tuple(classify_values), SOURCE_CLASSIFY)
    legacy = getattr(state, "dq", None)
    legacy_values = _numbers(list(legacy.model_dump().values())) if legacy is not None else []
    return DQAssessment(True, total, tuple(legacy_values), SOURCE_LEGACY)


def dq_export_projection(state: Any) -> dict[str, Any]:
    """Recorded DQ for exported state, computed without mutating it."""
    return authoritative_dq(state).as_dict()


def dq_display_text(state: Any) -> str:
    """One human-facing rendering of the value, used by every export."""
    assessment = authoritative_dq(state)
    if not assessment.available:
        return "Not measured"
    total = f"{assessment.total:g}"
    if not assessment.components:
        return f"{total} total"
    components = ", ".join(f"{value:g}" for value in assessment.components)
    return f"{total} total ({components}); source: {assessment.source}"


def _numbers(value: Any) -> list[float]:
    if not isinstance(value, (list, tuple)):
        return []
    numbers: list[float] = []
    for item in value:
        try:
            numbers.append(float(item))
        except (TypeError, ValueError):
            return []
    return numbers
