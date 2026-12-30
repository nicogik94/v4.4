"""Decision ledger, stages 1 and 2: verifiable predictions and their outcomes.

At report finalization the structured state is read for predictions that can
later be checked against reality, each with a metric, a threshold, a
comparator, a future due date and a probability. Nothing here calls a model or
reads prose for meaning: every value is a structured field, an identifier
lookup, or one of three whole-field patterns (an ISO date, a relative horizon
such as ``Day 30``, a bare ``>70%`` comparison).

Sources (in priority order)
    ``strategy.measurable_criteria``   threshold = required_successes, ``>=``;
                                       without it, the criterion's own
                                       comparator + threshold_value, with a
                                       unit of "%" or none. Another unit
                                       (USD, $, ms) is stored as none and
                                       kept in the metric text, with a
                                       threshold_unit_moved_to_metric
                                       diagnostic; the value is never
                                       changed. A unit that reads as a
                                       percentage but is not "%" is
                                       rejected, never normalized.
    ``strategy.success_metrics``       only when there are no measurable
                                       criteria; a count ratio read by
                                       decision_integrity's ratio reader.
    hypotheses with a NEEDS_MONITORING verdict
                                       metric = signal; threshold and
                                       comparator only from a whole-field
                                       ``<op><number>[%]`` confirm value.
    ``monitor.canaries``               metric = signal, comparator from
                                       direction, threshold only from a
                                       verified provenance record. A canary
                                       carries no probability, so it is always
                                       rejected today; it is listed so the
                                       operator sees why.
    Circuit breakers are not a source: they carry no structured comparator.

Probability
    A hypothesis prediction, and a criterion whose statement cites exactly one
    known hypothesis id, uses that hypothesis's posterior alpha/(alpha+beta)
    (phase ``ledger:hypothesis``). A criterion that cites none uses the
    strategy's stated confidence label, High/Medium/Low -> 0.75/0.60/0.40
    (phase ``ledger:strategy_confidence``). The two are kept apart so each gets
    its own Brier score in jobs/update_priors.py, and neither phase name is one
    priors.get_prior_hint() injects into a prompt.

Due date
    A measurable criterion's own ``due`` first; one that is set but cannot be
    read rejects the criterion and never falls back. Otherwise
    ``strategy.review_date`` (a canary's ``window`` first). A relative horizon
    is anchored to the time the strategy phase completed, never to the report,
    so finalizing again on another day gives the same date. The due date is not
    part of the prediction key.

Validation
    Future due date, metric, threshold and comparator present, probability in
    [0.05, 0.95]; at most five per finalization, primary-decision predictions
    first. No valid prediction, or none tied to the primary decision, is an
    operator warning and never blocks delivery.

Lifecycle (persisted as ``outcomes`` rows, sql/v65)
    pending -> resolved (operator), pending -> expired (update_priors, past due),
    expired -> resolved (operator; an outcome measured on the due date is often
    recorded later), pending -> superseded (a later finalization no longer
    derives the key). Only a resolved or superseded prediction cannot be
    resolved. Resolved and expired rows are never changed by a finalization,
    and an expired one counts in Brier only once it is resolved. Time passing
    alone never supersedes: a key whose only rejection today is a due date now
    in the past is retained.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "prediction_ledger.v1"

MAX_PREDICTIONS_PER_FINALIZATION = 5
MIN_PROBABILITY = 0.05
MAX_PROBABILITY = 0.95
CONFIDENCE_LABEL_PROBABILITY = {"high": 0.75, "medium": 0.60, "low": 0.40}

PHASE_HYPOTHESIS = "ledger:hypothesis"
PHASE_STRATEGY_CONFIDENCE = "ledger:strategy_confidence"
LEDGER_PHASES = (PHASE_HYPOTHESIS, PHASE_STRATEGY_CONFIDENCE)

PROBABILITY_SOURCE_HYPOTHESIS = "hypothesis_posterior"
PROBABILITY_SOURCE_CONFIDENCE = "confidence_label"

SOURCE_MEASURABLE_CRITERION = "measurable_criteria"
SOURCE_SUCCESS_METRIC = "success_metric"
SOURCE_HYPOTHESIS = "hypothesis"
SOURCE_CANARY = "canary"
PRIMARY_DECISION_SOURCES = frozenset({SOURCE_MEASURABLE_CRITERION, SOURCE_SUCCESS_METRIC})

STATUS_PENDING = "pending"
STATUS_RESOLVED = "resolved"
STATUS_EXPIRED = "expired"
STATUS_SUPERSEDED = "superseded"
STATUSES = (STATUS_PENDING, STATUS_RESOLVED, STATUS_EXPIRED, STATUS_SUPERSEDED)

COMPARATORS = (">=", "<=", ">", "<", "=")

REASON_MISSING_METRIC = "missing_metric"
REASON_MISSING_THRESHOLD = "missing_threshold"
REASON_MISSING_COMPARATOR = "missing_comparator"
REASON_MISSING_DUE_DATE = "missing_due_date"
REASON_UNREADABLE_DUE_DATE = "unreadable_due_date"
REASON_NO_ANCHOR = "no_strategy_completion_time"
REASON_DUE_DATE_NOT_FUTURE = "due_date_not_in_future"
REASON_MISSING_PROBABILITY = "missing_probability"
REASON_PROBABILITY_OUT_OF_RANGE = "probability_out_of_range"
REASON_UNRESOLVED_HYPOTHESIS = "hypothesis_reference_unresolved"
REASON_CRITERION_IMPOSSIBLE = "criterion_impossible"
REASON_OVER_LIMIT = "over_prediction_limit"
REASON_DUPLICATE = "duplicate_prediction"
# The outcomes table (sql/v65) stores only these threshold units.
REASON_UNSUPPORTED_THRESHOLD_UNIT = "unsupported_threshold_unit"
THRESHOLD_UNITS = ("", "%")
# A criterion unit that is a percentage in other words (or a fraction of one):
# storing it as none would read the same number as a plain count, so it is
# rejected as unsupported instead of normalized.
_PERCENT_LIKE_UNIT_RX = re.compile(
    r"%|per\s*cent|percentage|pct|porcent|\bp\.?\s*p\.?(?![a-z])|\bbps?\b|basis\s*points?|puntos?\s*(?:b[aá]sicos?|porcentuales?)",
    re.IGNORECASE,
)
# Diagnostic on an accepted prediction: its criterion's unit could not be
# stored, so the unit was kept in the metric text and the stored unit is none.
DIAGNOSTIC_UNIT_MOVED_TO_METRIC = "threshold_unit_moved_to_metric"
# Diagnostics only: added beside the rejection they explain, never on their own.
REASON_AMBIGUOUS_DUE_DATE = "ambiguous_due_date"
REASON_AMBIGUOUS_THRESHOLD = "ambiguous_threshold"

WARNING_NO_VALID = "no_valid_predictions"
WARNING_NO_PRIMARY = "no_primary_decision_prediction"
WARNING_WITHDRAWAL_PENDING = "withdrawal_pending"
# Key of the marker a failed withdrawal leaves on state.prediction_ledger.
PENDING_WITHDRAWAL = "pending_withdrawal"

WARNING_MESSAGES = {
    WARNING_NO_VALID: (
        "No verifiable prediction could be derived at report finalization; "
        "the decision has nothing to be checked against later."
    ),
    WARNING_NO_PRIMARY: (
        "No verifiable prediction is tied to the primary decision's success "
        "criteria; only secondary predictions were recorded."
    ),
    WARNING_WITHDRAWAL_PENDING: (
        "Predictions of a replaced or invalidated strategy could not be withdrawn; "
        "they stay pending until the next invalidation or report finalization retries."
    ),
}

_ISO_DATE_RX = re.compile(r"^\s*(\d{4})-(\d{2})-(\d{2})\s*$")
# "Day 30", "Día 30", "30d", "30 days", "6 weeks", "6 semanas", "3 months".
_RELATIVE_RX = re.compile(
    r"^\s*(?:"
    r"(?:day|d[ií]a)\s*(?P<day>\d{1,4})"
    r"|(?P<n>\d{1,4})\s*(?P<unit>d|days?|d[ií]as?|w|wks?|weeks?|semanas?|mo|months?|mes|meses)"
    r")\s*$",
    re.IGNORECASE,
)
_UNIT_DAYS = {"d": 1, "w": 7, "s": 7, "m": 30}
# A confirm value that is nothing but a comparison: ">70%", "<= 0.3", "≥ 12".
_COMPARISON_RX = re.compile(
    r"^\s*(?P<op>>=|<=|≥|≤|>|<|=)\s*(?P<num>[+-]?\d+(?:\.\d+)?)\s*(?P<unit>%)?\s*$"
)
_HYPOTHESIS_ID_RX = re.compile(r"\bH\d+\b")
# Diagnostics only, never read for a value: a date or horizon mentioned
# anywhere in a due-date text, and a comparison sign anywhere in a threshold
# text. Two or more of either explain why the whole field could not be read.
_DATE_MENTION_RX = re.compile(
    r"\b\d{4}-\d{2}-\d{2}\b"
    r"|\b(?:day|d[ií]a|week|semana|month|mes|quarter|q)\s*\d{1,4}\b"
    r"|\b\d{1,4}\s*(?:d|days?|d[ií]as?|w|wks?|weeks?|semanas?|mo|months?|mes|meses)\b",
    re.IGNORECASE,
)
_COMPARISON_MENTION_RX = re.compile(r"(?<![-=])(?:>=|<=|≥|≤|>|<)")
_CANONICAL_COMPARATOR = {">=": ">=", "<=": "<=", ">": ">", "<": "<", "=": "=", "≥": ">=", "≤": "<="}


# ══════════════════════════════════════════════════════════════════════════
# Derivation (pure)
# ══════════════════════════════════════════════════════════════════════════


@dataclass
class _Candidate:
    source: str
    source_ref: str
    metric: str
    comparator: str = ""
    threshold_value: Optional[float] = None
    threshold_unit: str = ""
    due_date: Optional[date] = None
    due_date_basis: str = ""
    probability: Optional[float] = None
    probability_source: str = ""
    hypothesis_id: str = ""
    criterion_id: str = ""
    hard_gate: bool = False
    evoi_rank: int = 1
    order: int = 0
    reasons: list[str] = field(default_factory=list)
    # Not reasons: what was normalized on the way in. Never rejects.
    diagnostics: list[str] = field(default_factory=list)
    # The metric as written, kept when normalization appends a unit to it:
    # the owner lookup matches monitor metrics against the text as written.
    metric_as_written: str = ""

    @property
    def primary_decision(self) -> bool:
        return self.source in PRIMARY_DECISION_SOURCES

    @property
    def phase(self) -> str:
        if self.probability_source == PROBABILITY_SOURCE_HYPOTHESIS:
            return PHASE_HYPOTHESIS
        if self.probability_source == PROBABILITY_SOURCE_CONFIDENCE:
            return PHASE_STRATEGY_CONFIDENCE
        return ""


def prediction_key(
    project_id: str,
    source: str,
    source_ref: str,
    metric: str,
    comparator: str,
    threshold_value: Any,
    threshold_unit: str = "",
) -> str:
    """Identity of a prediction across finalizations; the due date is not part of it.

    The unit belongs to the threshold: "> 40%" and "> 40" are different
    conditions, so they get different keys. A unitless threshold keeps the
    key it always had.
    """
    threshold = format(float(threshold_value), ".12g") if threshold_value is not None else ""
    threshold += threshold_unit or ""
    material = "|".join([project_id or "", source, source_ref, metric, comparator, threshold])
    return hashlib.sha1(material.encode("utf-8")).hexdigest()


def primary_decision_id(project_id: str) -> str:
    from decision_objects import stable_object_id

    return stable_object_id("decision", project_id, "primary")


def strategy_anchor(state: Any) -> Optional[datetime]:
    """When the current strategy was produced: the anchor for relative horizons.

    A model run records phase_run_completed_at["strategy"]. An accepted
    operator edit deliberately leaves that unset (it is not a model run), so
    the anchor then falls back to the latest operator edit of Strategy in the
    policy audit log. Both are fixed once written, so finalizing the report
    again keeps the same due dates.
    """
    value = (getattr(state, "phase_run_completed_at", None) or {}).get("strategy")
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    return _latest_operator_strategy_edit(state)


def _latest_operator_strategy_edit(state: Any) -> Optional[datetime]:
    latest: Optional[float] = None
    for event in getattr(state, "policy_audit_log", None) or []:
        if not isinstance(event, dict) or event.get("event_type") != "operator_state_edit":
            continue
        details = event.get("details") or {}
        ts = event.get("ts")
        if details.get("section") != "strategy" or not isinstance(ts, (int, float)):
            continue
        latest = ts if latest is None else max(latest, ts)
    # Same naive local clock as orchestrator's datetime.now().isoformat().
    return datetime.fromtimestamp(latest) if latest is not None else None


def parse_due_date(text: Any, anchor: Optional[datetime]) -> tuple[Optional[date], str]:
    """A due date from one whole field, or a rejection reason. Never guessed."""
    value = text.strip() if isinstance(text, str) else ""
    if not value:
        return None, REASON_MISSING_DUE_DATE
    iso = _ISO_DATE_RX.match(value)
    if iso:
        try:
            return date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3))), ""
        except ValueError:
            return None, REASON_UNREADABLE_DUE_DATE
    relative = _RELATIVE_RX.match(value)
    if not relative:
        return None, REASON_UNREADABLE_DUE_DATE
    if relative.group("day"):
        days = int(relative.group("day"))
    else:
        days = int(relative.group("n")) * _UNIT_DAYS[relative.group("unit")[0].lower()]
    if anchor is None:
        return None, REASON_NO_ANCHOR
    return anchor.date() + timedelta(days=days), ""


def _read_due(text: Any, anchor: Optional[datetime]) -> tuple[Optional[date], list[str]]:
    """parse_due_date, plus ambiguous_due_date beside an unreadable text naming several dates."""
    due, reason = parse_due_date(text, anchor)
    if not reason:
        return due, []
    reasons = [reason]
    if reason == REASON_UNREADABLE_DUE_DATE and isinstance(text, str) and len(_DATE_MENTION_RX.findall(text)) >= 2:
        reasons.append(REASON_AMBIGUOUS_DUE_DATE)
    return None, reasons


def _explain_missing_threshold(candidate: "_Candidate", text: str) -> None:
    """ambiguous_threshold beside a missing threshold whose text holds several comparisons."""
    if candidate.threshold_value is None and len(_COMPARISON_MENTION_RX.findall(text)) >= 2:
        candidate.reasons.append(REASON_AMBIGUOUS_THRESHOLD)


def _text(value: Any) -> str:
    if value is None:
        return ""
    if hasattr(value, "value") and not isinstance(value, (str, int, float)):
        value = value.value
    return value.strip() if isinstance(value, str) else str(value).strip()


def _get(container: Any, name: str, default: Any = None) -> Any:
    if isinstance(container, dict):
        return container.get(name, default)
    return getattr(container, name, default)


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _posterior(hypothesis: Any) -> Optional[float]:
    alpha, beta = _finite(_get(hypothesis, "alpha")), _finite(_get(hypothesis, "beta"))
    if alpha is None or beta is None or alpha <= 0 or beta <= 0:
        return None
    return alpha / (alpha + beta)


def _confidence_probability(strategy: Any) -> Optional[float]:
    return CONFIDENCE_LABEL_PROBABILITY.get(_text(_get(strategy, "confidence")).casefold())


def _owner_by_metric(state: Any) -> dict[str, str]:
    owners: dict[str, str] = {}
    schedule = _get(getattr(state, "monitor", None), "ooda_schedule")
    for cadence in ("daily", "weekly", "monthly"):
        for item in _get(schedule, cadence) or []:
            metric, owner = _text(_get(item, "metric")).casefold(), _text(_get(item, "owner"))
            if metric and owner:
                owners.setdefault(metric, owner)
    return owners


def _criterion_probability(
    candidate: _Candidate, statement: str, hypotheses: dict[str, Any], strategy: Any
) -> None:
    cited = sorted(set(_HYPOTHESIS_ID_RX.findall(statement)))
    if cited:
        hypothesis = hypotheses.get(cited[0]) if len(cited) == 1 else None
        posterior = _posterior(hypothesis) if hypothesis is not None else None
        if posterior is None:
            candidate.reasons.append(REASON_UNRESOLVED_HYPOTHESIS)
            return
        candidate.hypothesis_id = cited[0]
        candidate.probability = posterior
        candidate.probability_source = PROBABILITY_SOURCE_HYPOTHESIS
        return
    label_probability = _confidence_probability(strategy)
    if label_probability is not None:
        candidate.probability = label_probability
        candidate.probability_source = PROBABILITY_SOURCE_CONFIDENCE


def _stable_refs(prefix: str, ids: list[str]) -> list[str]:
    """``prefix[id=<id>]`` for an entry with a unique id, else ``prefix[<index>]``.

    Part of the prediction key: an id-based reference keeps the key when the
    list is reordered or an entry is inserted above another.
    """
    counts: dict[str, int] = {}
    for item in ids:
        if item:
            counts[item] = counts.get(item, 0) + 1
    return [
        f"{prefix}[id={item}]" if item and counts[item] == 1 else f"{prefix}[{index}]"
        for index, item in enumerate(ids)
    ]


def _criterion_candidates(state: Any, anchor: Optional[datetime]) -> list[_Candidate]:
    import decision_integrity as di

    strategy = getattr(state, "strategy", None)
    if strategy is None:
        return []
    hypotheses = {_text(_get(h, "id")): h for h in (getattr(state, "hypotheses", None) or []) if _text(_get(h, "id"))}
    statuses = {item.source: item.status for item in di.assess_measurable_criteria(state)}
    due, due_reasons = _read_due(_get(strategy, "review_date"), anchor)
    due_basis = f"strategy.review_date: {_text(_get(strategy, 'review_date'))}"
    candidates: list[_Candidate] = []

    criteria = list(_get(strategy, "measurable_criteria") or [])
    refs = _stable_refs("strategy.measurable_criteria", [_text(_get(c, "criterion_id")) for c in criteria])
    for index, criterion in enumerate(criteria):
        source_ref = refs[index]
        statement = _text(_get(criterion, "statement"))
        comparator, threshold, unit = _criterion_threshold(criterion)
        own_due = _get(criterion, "due")
        if isinstance(own_due, str) and own_due.strip():
            # The criterion's own date, or a rejection: never review_date instead.
            criterion_due, criterion_due_reasons = _read_due(own_due, anchor)
            criterion_due_basis = f"{source_ref}.due: {own_due.strip()}"
        else:
            criterion_due, criterion_due_reasons, criterion_due_basis = due, due_reasons, due_basis
        candidate = _Candidate(
            source=SOURCE_MEASURABLE_CRITERION,
            source_ref=source_ref,
            metric=statement[:500],
            comparator=comparator,
            threshold_value=threshold,
            threshold_unit=unit,
            due_date=criterion_due,
            due_date_basis=criterion_due_basis,
            criterion_id=_text(_get(criterion, "criterion_id")),
            hard_gate=bool(_get(criterion, "hard_gate")),
            order=index,
        )
        candidate.reasons.extend(criterion_due_reasons)
        _explain_missing_threshold(candidate, statement)
        _normalize_criterion_unit(candidate)
        if statuses.get(f"strategy.measurable_criteria[{index}]") == di.STATUS_IMPOSSIBLE:
            candidate.reasons.append(REASON_CRITERION_IMPOSSIBLE)
        _criterion_probability(candidate, statement, hypotheses, strategy)
        candidates.append(candidate)

    if criteria:
        # The prompt asks for one measurable criterion per counted success
        # metric; reading both would record the same expectation twice.
        return candidates

    for index, metric in enumerate(list(_get(strategy, "success_metrics") or [])):
        statement = _text(metric)
        if not statement:
            continue
        source_ref = f"strategy.success_metrics[{index}]"
        required, _population = di._parse_ratio(statement)
        candidate = _Candidate(
            source=SOURCE_SUCCESS_METRIC,
            source_ref=source_ref,
            metric=statement[:500],
            comparator=">=" if required is not None else "",
            threshold_value=float(required) if required is not None else None,
            due_date=due,
            due_date_basis=due_basis,
            order=index,
        )
        candidate.reasons.extend(due_reasons)
        _explain_missing_threshold(candidate, statement)
        if statuses.get(source_ref) == di.STATUS_IMPOSSIBLE:
            candidate.reasons.append(REASON_CRITERION_IMPOSSIBLE)
        _criterion_probability(candidate, statement, hypotheses, strategy)
        candidates.append(candidate)
    return candidates


def _criterion_threshold(criterion: Any) -> tuple[str, Optional[float], str]:
    """(comparator, threshold, unit): required_successes first, else the stated threshold.

    required_successes keeps the ``>=`` count reading it always had, so the
    prediction key of a count criterion does not change. The prompt asks for
    one form or the other, never both.
    """
    required = _finite(_get(criterion, "required_successes"))
    if required is not None:
        return ">=", required, ""
    comparator = _CANONICAL_COMPARATOR.get(_text(_get(criterion, "comparator")), "")
    threshold = _finite(_get(criterion, "threshold_value"))
    unit = _text(_get(criterion, "threshold_unit")) if threshold is not None else ""
    return comparator, threshold, unit


def _mentions_unit(metric: str, unit: str) -> bool:
    """Whether the metric text already names the unit: "300ms" names ms, "items" does not."""
    before = r"(?<![a-z])" if unit[0].isalpha() else ""
    after = r"(?![a-z])" if unit[-1].isalpha() else ""
    return re.search(before + re.escape(unit) + after, metric, re.IGNORECASE) is not None


def _normalize_criterion_unit(candidate: _Candidate) -> None:
    """Fit a criterion's unit to what the outcomes table stores ("" or "%").

    Any other unit (USD, $, ms, ...) is stored as none and kept in the metric
    text, which is what the operator reads when resolving; threshold_value is
    never touched. A unit that reads as a percentage is rejected instead: as
    none, its number would read as a plain count.
    """
    unit = candidate.threshold_unit
    if unit in THRESHOLD_UNITS:
        return
    if _PERCENT_LIKE_UNIT_RX.search(unit):
        candidate.reasons.append(REASON_UNSUPPORTED_THRESHOLD_UNIT)
        return
    # An empty metric stays empty, so missing_metric still rejects it: a
    # bare " (unit: USD)" would pass validation while naming nothing.
    if candidate.metric and not _mentions_unit(candidate.metric, unit):
        candidate.metric_as_written = candidate.metric
        suffix = f" (unit: {unit[:40]})"
        candidate.metric = candidate.metric[: 500 - len(suffix)] + suffix
    candidate.threshold_unit = ""
    candidate.diagnostics.append(f"{DIAGNOSTIC_UNIT_MOVED_TO_METRIC}: {unit}")


_EVOI_RANK = {"high": 0, "medium": 1, "low": 2}


def _hypothesis_candidates(state: Any, anchor: Optional[datetime]) -> list[_Candidate]:
    strategy = getattr(state, "strategy", None)
    if strategy is None:
        return []
    hypotheses = {_text(_get(h, "id")): h for h in (getattr(state, "hypotheses", None) or []) if _text(_get(h, "id"))}
    due, due_reasons = _read_due(_get(strategy, "review_date"), anchor)
    candidates: list[_Candidate] = []
    verdicts = list(_get(strategy, "preliminary_verdicts") or [])
    refs = _stable_refs("strategy.preliminary_verdicts", [_text(_get(v, "id")) for v in verdicts])
    for index, verdict in enumerate(verdicts):
        if _text(_get(verdict, "verdict")) != "NEEDS_MONITORING":
            continue
        hypothesis_id = _text(_get(verdict, "id"))
        hypothesis = hypotheses.get(hypothesis_id)
        candidate = _Candidate(
            source=SOURCE_HYPOTHESIS,
            source_ref=refs[index],
            metric=_text(_get(hypothesis, "signal"))[:500] if hypothesis is not None else "",
            due_date=due,
            due_date_basis=f"strategy.review_date: {_text(_get(strategy, 'review_date'))}",
            hypothesis_id=hypothesis_id,
            evoi_rank=_EVOI_RANK.get(_text(_get(hypothesis, "evoi")).casefold(), 1),
            order=index,
        )
        candidate.reasons.extend(due_reasons)
        if hypothesis is None:
            candidate.reasons.append(REASON_UNRESOLVED_HYPOTHESIS)
        else:
            confirm = _text(_get(hypothesis, "confirm"))
            comparison = _COMPARISON_RX.match(confirm)
            if comparison:
                candidate.comparator = {"≥": ">=", "≤": "<="}.get(comparison.group("op"), comparison.group("op"))
                candidate.threshold_value = float(comparison.group("num"))
                candidate.threshold_unit = comparison.group("unit") or ""
            _explain_missing_threshold(candidate, confirm)
            posterior = _posterior(hypothesis)
            if posterior is not None:
                candidate.probability = posterior
                candidate.probability_source = PROBABILITY_SOURCE_HYPOTHESIS
        candidates.append(candidate)
    return candidates


def _canary_candidates(state: Any, anchor: Optional[datetime]) -> list[_Candidate]:
    import decision_integrity as di

    monitor = getattr(state, "monitor", None)
    if monitor is None:
        return []
    strategy = getattr(state, "strategy", None)
    candidates: list[_Candidate] = []
    for index, canary in enumerate(list(_get(monitor, "canaries") or [])):
        direction = _text(_get(canary, "direction")).casefold()
        threshold: Optional[float] = None
        provenance_class, _reason = di.classify_control_provenance(canary, state)
        if provenance_class in di.AUTHORITATIVE_PROVENANCE:
            record = _get(canary, "threshold_provenance")
            threshold = _finite(_get(record, "threshold_value"))
            if threshold is None:
                threshold = _finite(_get(_get(record, "derivation"), "result"))
        window = _text(_get(canary, "window"))
        due, due_reasons = _read_due(window, anchor)
        basis = f"monitor.canaries[{index}].window: {window}"
        if due is None and strategy is not None:
            due, due_reasons = _read_due(_get(strategy, "review_date"), anchor)
            basis = f"strategy.review_date: {_text(_get(strategy, 'review_date'))}"
        candidate = _Candidate(
            source=SOURCE_CANARY,
            source_ref=f"monitor.canaries[{index}]",
            metric=_text(_get(canary, "signal"))[:500],
            comparator={"up": ">=", "down": "<="}.get(direction, ""),
            threshold_value=threshold,
            due_date=due,
            due_date_basis=basis,
            order=index,
        )
        candidate.reasons.extend(due_reasons)
        candidates.append(candidate)
    return candidates


def _validate(candidate: _Candidate, today: date) -> list[str]:
    reasons = list(candidate.reasons)
    if not candidate.metric:
        reasons.append(REASON_MISSING_METRIC)
    if candidate.threshold_value is None:
        reasons.append(REASON_MISSING_THRESHOLD)
    if candidate.comparator not in COMPARATORS:
        reasons.append(REASON_MISSING_COMPARATOR)
    if candidate.due_date is not None and candidate.due_date <= today:
        reasons.append(REASON_DUE_DATE_NOT_FUTURE)
    if candidate.probability is None:
        if REASON_UNRESOLVED_HYPOTHESIS not in reasons:
            reasons.append(REASON_MISSING_PROBABILITY)
    elif not (MIN_PROBABILITY <= candidate.probability <= MAX_PROBABILITY):
        reasons.append(REASON_PROBABILITY_OUT_OF_RANGE)
    return list(dict.fromkeys(reasons))


def _priority(candidate: _Candidate) -> tuple:
    source_rank = {
        SOURCE_MEASURABLE_CRITERION: 0,
        SOURCE_SUCCESS_METRIC: 0,
        SOURCE_HYPOTHESIS: 1,
        SOURCE_CANARY: 2,
    }[candidate.source]
    return (source_rank, 0 if candidate.hard_gate else 1, candidate.evoi_rank, candidate.order)


def _build_identity(state: Any) -> dict[str, str]:
    import version

    recorded = version.recorded_build_provenance(state)
    if recorded is None:
        return {"code_version": version.APP_VERSION, "git_sha": "", "git_sha_status": version.GIT_SHA_UNAVAILABLE}
    return {
        "code_version": recorded.code_version,
        "git_sha": recorded.git_sha,
        "git_sha_status": recorded.git_sha_status,
    }


def derive_predictions(state: Any, *, today: Optional[date] = None, now: Optional[datetime] = None) -> dict[str, Any]:
    """Derive and validate this finalization's predictions. Pure; returns the ledger."""
    now = now or datetime.now(timezone.utc)
    today = today or now.date()
    project_id = _text(getattr(state, "project_id", ""))
    anchor = strategy_anchor(state)
    decision_id = primary_decision_id(project_id)
    owners = _owner_by_metric(state)
    build = _build_identity(state)

    candidates = (
        _criterion_candidates(state, anchor)
        + _hypothesis_candidates(state, anchor)
        + _canary_candidates(state, anchor)
    )
    candidates.sort(key=_priority)

    predictions: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    retained_keys: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        key = prediction_key(
            project_id,
            candidate.source,
            candidate.source_ref,
            candidate.metric,
            candidate.comparator,
            candidate.threshold_value,
            candidate.threshold_unit,
        )
        reasons = _validate(candidate, today)
        if not reasons and key in seen:
            reasons = [REASON_DUPLICATE]
        if not reasons and len(predictions) >= MAX_PREDICTIONS_PER_FINALIZATION:
            reasons = [REASON_OVER_LIMIT]
        entry = {
            "prediction_key": key,
            "source": candidate.source,
            "source_ref": candidate.source_ref,
            "metric": candidate.metric,
            "comparator": candidate.comparator,
            "threshold_value": candidate.threshold_value,
            "threshold_unit": candidate.threshold_unit,
            "due_date": candidate.due_date.isoformat() if candidate.due_date else None,
            "due_date_basis": candidate.due_date_basis,
            "predicted_probability": candidate.probability,
            "probability_source": candidate.probability_source,
            "phase": candidate.phase,
            "hypothesis_id": candidate.hypothesis_id,
            "criterion_id": candidate.criterion_id,
            "decision_id": decision_id,
            "primary_decision": candidate.primary_decision,
            "owner": owners.get((candidate.metric_as_written or candidate.metric).casefold(), ""),
            "diagnostics": list(candidate.diagnostics),
        }
        if reasons:
            rejected.append({**entry, "reasons": reasons})
            # Time passing alone must not supersede a prediction recorded by an
            # earlier finalization: it is still the same expectation.
            if reasons == [REASON_DUE_DATE_NOT_FUTURE]:
                retained_keys.append(key)
            continue
        seen.add(key)
        predictions.append({**entry, "status": STATUS_PENDING})

    warnings: list[str] = []
    if not predictions:
        warnings.append(WARNING_NO_VALID)
    elif not any(item["primary_decision"] for item in predictions):
        warnings.append(WARNING_NO_PRIMARY)

    return {
        "schema_version": SCHEMA_VERSION,
        "derived_at": now.isoformat(),
        "strategy_completed_at": anchor.isoformat() if anchor else "",
        "decision_id": decision_id,
        "build": build,
        "predictions": predictions,
        "rejected": rejected,
        "retained_keys": retained_keys,
        "warnings": warnings,
        "persistence": {"status": "not_attempted"},
    }


def apply_prediction_ledger(state: Any, *, today: Optional[date] = None, now: Optional[datetime] = None) -> dict[str, Any]:
    """Record this finalization's derivation on the state. Deterministic; no I/O.

    Called by the orchestrator and the API wherever a report is finalized,
    beside decision_integrity.apply_decision_integrity.
    """
    ledger = derive_predictions(state, today=today, now=now)
    state.prediction_ledger = ledger
    try:
        from policy import log_policy_event

        log_policy_event(
            state,
            "prediction_ledger_derived",
            {
                "schema_version": SCHEMA_VERSION,
                "prediction_count": len(ledger["predictions"]),
                "rejected_count": len(ledger["rejected"]),
                "warnings": list(ledger["warnings"]),
            },
        )
    except Exception:  # pragma: no cover - audit logging is best effort
        pass
    return ledger


def delivery_review_warnings(state: Any) -> list[str]:
    """Operator warnings from the last derivation; never a blocking reason."""
    ledger = getattr(state, "prediction_ledger", None) or {}
    return [WARNING_MESSAGES[code] for code in ledger.get("warnings", []) if code in WARNING_MESSAGES]


# ══════════════════════════════════════════════════════════════════════════
# Persistence: outcomes rows (PostgreSQL), in-memory when no database
# ══════════════════════════════════════════════════════════════════════════


class PredictionNotFound(LookupError):
    pass


RESOLVABLE_STATUSES = (STATUS_PENDING, STATUS_EXPIRED)


class PredictionNotResolvable(RuntimeError):
    """The prediction is resolved already, or superseded by a later finalization."""

    def __init__(self, status: str):
        super().__init__(f"prediction is {status}; only a pending or expired prediction can be resolved")
        self.status = status


_memory_rows: dict[str, dict[str, dict[str, Any]]] = {}

_ROW_COLUMNS = (
    "id, project_id, hypothesis_id, phase, predicted_probability, realized, realized_value, "
    "resolution_date, notes, recorded_by, created_at, prediction_key, status, due_date, metric, "
    "threshold_value, threshold_unit, comparator, source, source_ref, owner, decision_id, criterion_id, "
    "primary_decision, probability_source, code_version, git_sha, git_sha_status, expired_at, superseded_at"
)

_REINSTATE_SQL = """
UPDATE outcomes SET status = 'pending', superseded_at = NULL
WHERE project_id = $1::uuid AND prediction_key = ANY($2::text[]) AND status = 'superseded'
RETURNING id, prediction_key
"""

_INSERT_SQL = """
INSERT INTO outcomes (
    project_id, hypothesis_id, phase, predicted_probability, realized, notes, recorded_by,
    prediction_key, status, due_date, metric, threshold_value, comparator, source, source_ref,
    owner, decision_id, criterion_id, primary_decision, probability_source,
    code_version, git_sha, git_sha_status, threshold_unit
) VALUES (
    $1::uuid, $2, $3, $4, NULL, $5, 'auto',
    $6, 'pending', $7, $8, $9, $10, $11, $12,
    $13, $14, $15, $16, $17,
    $18, $19, $20, $21
)
ON CONFLICT (project_id, prediction_key) WHERE prediction_key IS NOT NULL DO UPDATE
SET due_date = EXCLUDED.due_date,
    predicted_probability = EXCLUDED.predicted_probability,
    probability_source = EXCLUDED.probability_source,
    phase = EXCLUDED.phase,
    owner = EXCLUDED.owner,
    notes = EXCLUDED.notes,
    code_version = EXCLUDED.code_version,
    git_sha = EXCLUDED.git_sha,
    git_sha_status = EXCLUDED.git_sha_status
WHERE outcomes.status = 'pending'
  AND (outcomes.due_date, outcomes.predicted_probability, outcomes.probability_source,
       outcomes.phase, outcomes.owner)
      IS DISTINCT FROM
      (EXCLUDED.due_date, EXCLUDED.predicted_probability, EXCLUDED.probability_source,
       EXCLUDED.phase, EXCLUDED.owner)
RETURNING id, (xmax = 0) AS inserted
"""

# Hypotheses whose outcome was already recorded by hand: not predicted again,
# or one expectation would enter Brier twice.
_CURRENT_VALUES_SQL = """
SELECT prediction_key, predicted_probability, due_date FROM outcomes
WHERE project_id = $1::uuid AND prediction_key = ANY($2::text[])
FOR UPDATE
"""

_MANUALLY_RESOLVED_SQL = """
SELECT hypothesis_id FROM outcomes
WHERE project_id = $1::uuid AND prediction_key IS NULL AND status = 'resolved'
"""

_SUPERSEDE_SQL = """
UPDATE outcomes SET status = 'superseded', superseded_at = NOW()
WHERE project_id = $1::uuid
  AND prediction_key IS NOT NULL
  AND status = 'pending'
  AND NOT (prediction_key = ANY($2::text[]))
RETURNING id, prediction_key
"""

_RESOLVE_SQL = f"""
UPDATE outcomes
SET status = 'resolved', realized = $3, realized_value = $4, notes = $5,
    recorded_by = $6, resolution_date = NOW()
WHERE id = $1::uuid AND project_id = $2::uuid
  AND prediction_key IS NOT NULL AND status IN ('pending', 'expired')
RETURNING {_ROW_COLUMNS}
"""

_STATUS_SQL = """
SELECT status FROM outcomes
WHERE id = $1::uuid AND project_id = $2::uuid AND prediction_key IS NOT NULL
"""

_EXPIRE_SQL = """
UPDATE outcomes SET status = 'expired', expired_at = NOW()
WHERE prediction_key IS NOT NULL AND status = 'pending' AND due_date < $1
RETURNING id, project_id, prediction_key, due_date
"""


def _hypothesis_column(prediction: dict[str, Any]) -> str:
    # outcomes.hypothesis_id is VARCHAR(20) NOT NULL; the full criterion id is
    # kept in criterion_id.
    return (prediction.get("hypothesis_id") or prediction.get("criterion_id") or "")[:20]


def _jsonable(row: dict[str, Any], today: date) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in row.items():
        if isinstance(value, (datetime, date)):
            out[key] = value.isoformat()
        elif isinstance(value, uuid.UUID):
            out[key] = str(value)
        else:
            out[key] = value
    due = row.get("due_date")
    if isinstance(due, str):
        due = date.fromisoformat(due)
    out["overdue"] = row.get("status") == STATUS_PENDING and due is not None and due < today
    return out


@contextmanager
def _local_rows(project_id: str | None = None, *, write: bool = False):
    """Keep the same prediction lifecycle in transient and SQLite sessions."""
    import store

    if not store.light_home():
        yield _memory_rows
        return
    with store.light_db(write=write) as db:
        sql = "SELECT project_id, entries FROM prediction_ledgers"
        records = db.execute(sql) if project_id is None else db.execute(
            sql + " WHERE project_id=?", (project_id,)
        )
        projects = {key: json.loads(payload) for key, payload in records}
        for rows in projects.values():
            for row in rows.values():
                row["due_date"] = date.fromisoformat(row["due_date"])
                for name in ("created_at", "expired_at", "superseded_at", "resolution_date"):
                    if row.get(name):
                        row[name] = datetime.fromisoformat(row[name])
        yield projects
        if write:
            for key, rows in projects.items():
                entries = json.dumps(rows, default=_iso, allow_nan=False)
                db.execute(
                    "INSERT INTO prediction_ledgers VALUES (?, ?) "
                    "ON CONFLICT(project_id) DO UPDATE SET entries=excluded.entries", (key, entries),
                )


async def _pool():
    import store

    return await store._get_pool()


async def _append_event(project_id: str, event_type: str, payload: dict[str, Any]) -> None:
    try:
        import decision_events

        await decision_events.append(project_id, event_type, actor_type="system", phase="report", payload=payload)
    except Exception as exc:  # pragma: no cover - events are fail-soft by contract
        logger.debug(f"prediction ledger event {event_type} skipped ({exc})")


async def sync_predictions(state: Any, *, pool: Any = None) -> dict[str, Any]:
    """Persist the last derivation: insert new keys, supersede dropped pending ones.

    A key already pending is refreshed when its due date, probability or owner
    changed (an explicit new review date, a re-run strategy); the outcome is
    still unknown, so this is not hindsight. Idempotent: finalizing again with
    the same predictions writes nothing and emits no event. Resolved and expired
    rows are never touched. A hypothesis whose outcome was recorded by hand is
    not predicted again. Fail-soft: a database error is recorded on the ledger
    and logged, never raised.
    """
    ledger = getattr(state, "prediction_ledger", None) or {}
    project_id = _text(getattr(state, "project_id", ""))
    if not ledger or not project_id:
        return {"status": "skipped"}
    predictions = list(ledger.get("predictions") or [])
    keep_keys = [item["prediction_key"] for item in predictions] + list(ledger.get("retained_keys") or [])

    try:
        pool = pool if pool is not None else await _pool()
        if pool is None:
            from runtime.run_state import lock_active_workflow

            await lock_active_workflow(None, project_id)
            with _local_rows(project_id, write=True) as projects:
                result = _local_sync(project_id, predictions, keep_keys, ledger, projects)
        else:
            result = await _pg_sync(pool, project_id, predictions, keep_keys, ledger)
    except Exception as exc:
        logger.warning(f"prediction ledger persistence failed for {project_id}: {type(exc).__name__}")
        result = {"status": "failed", "error_type": type(exc).__name__}
        ledger["persistence"] = result
        return result

    by_key = {item["prediction_key"]: item for item in predictions}
    for key in result["created"]:
        await _append_event(project_id, "prediction.created", _event_payload(by_key[key]))
    for key in result["reinstated"]:
        await _append_event(project_id, "prediction.reinstated", _event_payload(by_key[key]))
    for key in result["updated"]:
        previous = result["previous"].get(key, {})
        current = by_key[key]
        await _append_event(
            project_id,
            "prediction.updated",
            {
                **_event_payload(current),
                "previous": {
                    "predicted_probability": previous.get("predicted_probability"),
                    "due_date": _iso(previous.get("due_date")),
                },
                "new": {
                    "predicted_probability": current["predicted_probability"],
                    "due_date": current["due_date"],
                },
            },
        )
    for key in result["superseded"]:
        await _append_event(project_id, "prediction.superseded", {"prediction_key": key})
    ledger["persistence"] = {
        "status": "persisted",
        "backend": result["backend"],
        "created": len(result["created"]),
        "reinstated": len(result["reinstated"]),
        "updated": len(result["updated"]),
        "superseded": len(result["superseded"]),
        "skipped_manually_resolved": list(result["skipped_manual"]),
    }
    return ledger["persistence"]


async def withdraw_if_strategy_invalidated(
    state: Any, invalidated: Any, *, reason: str, pool: Any = None
) -> dict[str, Any]:
    """Withdraw the ledger when an invalidation boundary cleared Strategy.

    Upstream reruns and workflow resumes invalidate Strategy without running
    it, so they cannot rely on the hook in Strategy's own execution.
    """
    if "strategy" not in (invalidated or ()):
        return {"status": "skipped"}
    return await withdraw_predictions(state, reason=reason, pool=pool)


async def withdraw_predictions(state: Any, *, reason: str, pool: Any = None) -> dict[str, Any]:
    """The strategy the predictions came from was replaced or invalidated.

    Every pending prediction of the project is superseded and the state's
    ledger is cleared, so neither the review list nor delivery readiness keeps
    showing expectations of a withdrawn plan. The next report finalization
    derives again; a key it derives again is reinstated. Resolved and expired
    rows are never touched. Acts only when a ledger was recorded; fail-soft.

    When the database write fails, the ledger keeps a withdrawal marker in
    place of the predictions, so the saved state still triggers the next
    withdrawal and the operator is warned. A later report finalization
    replaces the marker and its sync supersedes every key it no longer derives.
    """
    project_id = _text(getattr(state, "project_id", ""))
    if not getattr(state, "prediction_ledger", None) or not project_id:
        return {"status": "skipped"}
    from runtime.run_state import lock_active_workflow

    try:
        pool = pool if pool is not None else await _pool()
        if pool is None:
            await lock_active_workflow(None, project_id)
            superseded = []
            with _local_rows(project_id, write=True) as local_rows:
                for key, row in local_rows.get(project_id, {}).items():
                    if row["status"] == STATUS_PENDING:
                        row["status"] = STATUS_SUPERSEDED
                        row["superseded_at"] = datetime.now(timezone.utc)
                        superseded.append(key)
        else:
            async with _acquire(pool) as conn, conn.transaction():
                await lock_active_workflow(conn, project_id)
                superseded = [row["prediction_key"] for row in await conn.fetch(_SUPERSEDE_SQL, project_id, [])]
    except Exception as exc:
        logger.warning(f"withdrawing predictions failed for {project_id}: {type(exc).__name__}")
        result = {"status": "failed", "error_type": type(exc).__name__}
        state.prediction_ledger = {
            PENDING_WITHDRAWAL: {
                "reason": reason,
                "error_type": result["error_type"],
                "failed_at": datetime.now(timezone.utc).isoformat(),
            },
            "warnings": [WARNING_WITHDRAWAL_PENDING],
            "persistence": result,
        }
        return result
    state.prediction_ledger = {}
    for key in superseded:
        await _append_event(project_id, "prediction.superseded", {"prediction_key": key, "reason": reason})
    return {"status": "withdrawn", "superseded": len(superseded)}


def _iso(value: Any) -> Any:
    return value.isoformat() if isinstance(value, (date, datetime)) else value


def _event_payload(prediction: dict[str, Any]) -> dict[str, Any]:
    return {
        key: prediction.get(key)
        for key in (
            "prediction_key", "source", "source_ref", "metric", "comparator", "threshold_value",
            "threshold_unit", "due_date", "predicted_probability", "probability_source", "phase", "hypothesis_id",
            "criterion_id", "decision_id", "primary_decision", "owner",
        )
    }


def _local_sync(
    project_id: str, predictions: list[dict[str, Any]], keep_keys: list[str], ledger: dict[str, Any],
    projects: dict[str, dict[str, dict[str, Any]]],
) -> dict[str, Any]:
    rows = projects.setdefault(project_id, {})
    build = ledger.get("build") or {}
    created, reinstated, updated, superseded = [], [], [], []
    previous: dict[str, dict[str, Any]] = {}
    for prediction in predictions:
        key = prediction["prediction_key"]
        existing = rows.get(key)
        if existing is None:
            rows[key] = {
                "id": str(uuid.uuid4()),
                "project_id": project_id,
                "hypothesis_id": _hypothesis_column(prediction),
                "phase": prediction["phase"],
                "predicted_probability": prediction["predicted_probability"],
                "realized": None,
                "realized_value": None,
                "resolution_date": None,
                "notes": prediction.get("due_date_basis", ""),
                "recorded_by": "auto",
                "created_at": datetime.now(timezone.utc),
                "prediction_key": key,
                "status": STATUS_PENDING,
                "due_date": date.fromisoformat(prediction["due_date"]),
                "metric": prediction["metric"],
                "threshold_value": prediction["threshold_value"],
                "threshold_unit": prediction.get("threshold_unit", ""),
                "comparator": prediction["comparator"],
                "source": prediction["source"],
                "source_ref": prediction["source_ref"],
                "owner": prediction.get("owner", ""),
                "decision_id": prediction["decision_id"],
                "criterion_id": prediction.get("criterion_id", ""),
                "primary_decision": prediction["primary_decision"],
                "probability_source": prediction["probability_source"],
                "code_version": build.get("code_version", ""),
                "git_sha": build.get("git_sha", ""),
                "git_sha_status": build.get("git_sha_status", ""),
                "expired_at": None,
                "superseded_at": None,
            }
            created.append(key)
        else:
            if existing["status"] == STATUS_SUPERSEDED:
                existing["status"] = STATUS_PENDING
                existing["superseded_at"] = None
                reinstated.append(key)
            refreshed = {
                "due_date": date.fromisoformat(prediction["due_date"]),
                "predicted_probability": prediction["predicted_probability"],
                "probability_source": prediction["probability_source"],
                "phase": prediction["phase"],
                "owner": prediction.get("owner", ""),
            }
            if existing["status"] == STATUS_PENDING and any(existing[k] != v for k, v in refreshed.items()):
                previous[key] = {
                    "predicted_probability": existing["predicted_probability"],
                    "due_date": existing["due_date"],
                }
                existing.update(
                    refreshed,
                    notes=prediction.get("due_date_basis", ""),
                    code_version=build.get("code_version", ""),
                    git_sha=build.get("git_sha", ""),
                    git_sha_status=build.get("git_sha_status", ""),
                )
                if key not in reinstated:
                    updated.append(key)
    keep = set(keep_keys)
    for key, row in rows.items():
        if row["status"] == STATUS_PENDING and key not in keep:
            row["status"] = STATUS_SUPERSEDED
            row["superseded_at"] = datetime.now(timezone.utc)
            superseded.append(key)
    return {
        "backend": "memory" if projects is _memory_rows else "sqlite",
        "created": created, "reinstated": reinstated, "updated": updated,
        "superseded": superseded, "skipped_manual": [], "previous": previous,
    }


async def _pg_sync(
    pool: Any, project_id: str, predictions: list[dict[str, Any]], keep_keys: list[str], ledger: dict[str, Any]
) -> dict[str, Any]:
    build = ledger.get("build") or {}
    created, reinstated, updated, superseded, skipped_manual = [], [], [], [], []
    async with _acquire(pool) as conn:
        async with conn.transaction():
            from runtime.run_state import lock_active_workflow

            await lock_active_workflow(conn, project_id)
            manual = {row["hypothesis_id"] for row in await conn.fetch(_MANUALLY_RESOLVED_SQL, project_id)}
            to_write = []
            for prediction in predictions:
                if prediction.get("hypothesis_id") and prediction["hypothesis_id"] in manual:
                    skipped_manual.append(prediction["prediction_key"])
                else:
                    to_write.append(prediction)
            valid_keys = [item["prediction_key"] for item in to_write]
            previous = {
                row["prediction_key"]: {
                    "predicted_probability": row["predicted_probability"],
                    "due_date": row["due_date"],
                }
                for row in await conn.fetch(_CURRENT_VALUES_SQL, project_id, valid_keys)
            }
            for row in await conn.fetch(_REINSTATE_SQL, project_id, valid_keys):
                reinstated.append(row["prediction_key"])
            for prediction in to_write:
                row = await conn.fetchrow(
                    _INSERT_SQL,
                    project_id,
                    _hypothesis_column(prediction),
                    prediction["phase"],
                    prediction["predicted_probability"],
                    prediction.get("due_date_basis", ""),
                    prediction["prediction_key"],
                    date.fromisoformat(prediction["due_date"]),
                    prediction["metric"],
                    prediction["threshold_value"],
                    prediction["comparator"],
                    prediction["source"],
                    prediction["source_ref"],
                    prediction.get("owner", ""),
                    prediction["decision_id"],
                    prediction.get("criterion_id", ""),
                    prediction["primary_decision"],
                    prediction["probability_source"],
                    build.get("code_version", ""),
                    build.get("git_sha", ""),
                    build.get("git_sha_status", ""),
                    prediction.get("threshold_unit", ""),
                )
                if row is None:
                    continue
                if row["inserted"]:
                    created.append(prediction["prediction_key"])
                elif prediction["prediction_key"] not in reinstated:
                    updated.append(prediction["prediction_key"])
            # A skipped key is not kept: its pending row, if any, is superseded.
            kept = [key for key in keep_keys if key not in skipped_manual]
            for row in await conn.fetch(_SUPERSEDE_SQL, project_id, kept):
                superseded.append(row["prediction_key"])
    return {
        "backend": "postgres", "created": created, "reinstated": reinstated, "updated": updated,
        "superseded": superseded, "skipped_manual": skipped_manual,
        "previous": {key: previous[key] for key in updated if key in previous},
    }


class _acquire:
    """``pool.acquire()`` for a pool; the object itself for a connection."""

    def __init__(self, pool_or_conn: Any):
        self._target = pool_or_conn
        self._ctx = None

    async def __aenter__(self):
        if hasattr(self._target, "acquire"):
            self._ctx = self._target.acquire()
            return await self._ctx.__aenter__()
        return self._target

    async def __aexit__(self, *exc):
        if self._ctx is not None:
            return await self._ctx.__aexit__(*exc)
        return False


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(str(value))
    except (TypeError, ValueError):
        return False
    return True


async def resolve_prediction(
    project_id: str,
    prediction_id: str,
    *,
    realized: bool,
    realized_value: Optional[float] = None,
    notes: str = "",
    recorded_by: str = "",
    today: Optional[date] = None,
    pool: Any = None,
) -> dict[str, Any]:
    """Resolve a pending or expired prediction.

    Raises PredictionNotFound, or PredictionNotResolvable when it is resolved
    already or superseded. An expired prediction keeps its expired_at; its
    resolution_date is the time it is resolved.
    """
    today = today or date.today()
    pool = pool if pool is not None else await _pool()
    if pool is None:
        with _local_rows(project_id, write=True) as local_rows:
            row = next(
                (r for r in local_rows.get(project_id, {}).values() if r["id"] == str(prediction_id)),
                None,
            )
            if row is None:
                raise PredictionNotFound(prediction_id)
            if row["status"] not in RESOLVABLE_STATUSES:
                raise PredictionNotResolvable(row["status"])
            row.update(
                status=STATUS_RESOLVED,
                realized=bool(realized),
                realized_value=realized_value,
                notes=notes,
                recorded_by=recorded_by,
                resolution_date=datetime.now(timezone.utc),
            )
            resolved = dict(row)
    else:
        if not (_is_uuid(project_id) and _is_uuid(prediction_id)):
            raise PredictionNotFound(prediction_id)
        async with _acquire(pool) as conn:
            record = await conn.fetchrow(
                _RESOLVE_SQL, prediction_id, project_id, bool(realized), realized_value, notes, recorded_by
            )
            if record is None:
                status = await conn.fetchval(_STATUS_SQL, prediction_id, project_id)
                if status is None:
                    raise PredictionNotFound(prediction_id)
                raise PredictionNotResolvable(status)
        resolved = dict(record)
    await _append_event(
        project_id,
        "prediction.resolved",
        {
            "prediction_id": str(prediction_id),
            "prediction_key": resolved.get("prediction_key"),
            "realized": bool(realized),
            "realized_value": realized_value,
            "predicted_probability": resolved.get("predicted_probability"),
            "phase": resolved.get("phase"),
            "recorded_by": recorded_by,
        },
    )
    return _jsonable(resolved, today)


async def list_predictions(
    project_id: Optional[str] = None,
    *,
    status: str = "pending",
    today: Optional[date] = None,
    pool: Any = None,
) -> list[dict[str, Any]]:
    """Predictions for review. ``status``: pending | overdue | expired | resolved | superseded | all.

    ``overdue`` is a pending prediction whose due date has passed but which
    update_priors has not expired yet.
    """
    today = today or date.today()
    if status not in ("all", "overdue", *STATUSES):
        raise ValueError(f"unknown status filter {status!r}")
    pool = pool if pool is not None else await _pool()
    if pool is None:
        with _local_rows(project_id) as local_rows:
            projects = [project_id] if project_id else list(local_rows)
            rows = [dict(r) for p in projects for r in local_rows.get(p, {}).values()]
    else:
        if project_id is not None and not _is_uuid(project_id):
            return []
        clauses, args = ["prediction_key IS NOT NULL"], []
        if project_id is not None:
            args.append(project_id)
            clauses.append(f"project_id = ${len(args)}::uuid")
        if status == "overdue":
            args.append(today)
            clauses.append(f"status = 'pending' AND due_date < ${len(args)}")
        elif status != "all":
            args.append(status)
            clauses.append(f"status = ${len(args)}")
        async with _acquire(pool) as conn:
            records = await conn.fetch(
                f"SELECT {_ROW_COLUMNS} FROM outcomes WHERE {' AND '.join(clauses)} "
                "ORDER BY due_date ASC, created_at ASC LIMIT 500",
                *args,
            )
        rows = [dict(r) for r in records]
    out = [_jsonable(row, today) for row in rows]
    if pool is None:
        if status == "overdue":
            out = [row for row in out if row["overdue"]]
        elif status != "all":
            out = [row for row in out if row["status"] == status]
        out.sort(key=lambda row: (row.get("due_date") or "", str(row.get("created_at") or "")))
    return out


async def expire_overdue_predictions(
    *, today: Optional[date] = None, pool: Any = None, dry_run: bool = False
) -> list[dict[str, Any]]:
    """Mark pending predictions past their due date as expired. Used by update_priors."""
    today = today or date.today()
    pool = pool if pool is not None else await _pool()
    if pool is None:
        expired: list[dict[str, Any]] = []
        with _local_rows(write=not dry_run) as local_rows:
            for project_id, rows in local_rows.items():
                for row in rows.values():
                    if row["status"] == STATUS_PENDING and row["due_date"] < today:
                        if not dry_run:
                            row["status"] = STATUS_EXPIRED
                            row["expired_at"] = datetime.now(timezone.utc)
                        expired.append({"id": row["id"], "project_id": project_id, "prediction_key": row["prediction_key"]})
    elif dry_run:
        async with _acquire(pool) as conn:
            records = await conn.fetch(
                "SELECT id, project_id, prediction_key, due_date FROM outcomes "
                "WHERE prediction_key IS NOT NULL AND status = 'pending' AND due_date < $1",
                today,
            )
        expired = [{key: str(value) for key, value in dict(r).items()} for r in records]
    else:
        async with _acquire(pool) as conn:
            records = await conn.fetch(_EXPIRE_SQL, today)
        expired = [{key: str(value) for key, value in dict(r).items()} for r in records]
    if not dry_run:
        for item in expired:
            await _append_event(
                item["project_id"], "prediction.expired", {"prediction_key": item["prediction_key"]}
            )
    return expired


_DUE_SUMMARY_SQL = """
SELECT project_id::text AS project_id,
       count(*) FILTER (WHERE status = 'pending') AS overdue,
       count(*) FILTER (WHERE status = 'expired') AS expired,
       min(due_date) AS oldest_due_date
FROM outcomes
WHERE prediction_key IS NOT NULL
  AND (status = 'expired' OR (status = 'pending' AND due_date < $1))
GROUP BY project_id
"""


async def due_summary(*, today: Optional[date] = None, pool: Any = None) -> dict[str, Any]:
    """Counts of predictions past due and unresolved, per project.

    ``overdue``: pending and past due, not yet expired by the daily job.
    ``expired``: expired by the daily job and still unresolved (still resolvable).
    Projects with neither are left out.
    """
    today = today or date.today()
    pool = pool if pool is not None else await _pool()
    projects: list[dict[str, Any]] = []
    if pool is None:
        with _local_rows() as local_rows:
            for project_id, rows in local_rows.items():
                due = [
                    row for row in rows.values()
                    if row["status"] == STATUS_EXPIRED or (row["status"] == STATUS_PENDING and row["due_date"] < today)
                ]
                if due:
                    projects.append({
                        "project_id": project_id,
                        "overdue": sum(1 for row in due if row["status"] == STATUS_PENDING),
                        "expired": sum(1 for row in due if row["status"] == STATUS_EXPIRED),
                        "oldest_due_date": min(row["due_date"] for row in due),
                    })
    else:
        async with _acquire(pool) as conn:
            projects = [dict(r) for r in await conn.fetch(_DUE_SUMMARY_SQL, today)]
    for item in projects:
        item["overdue"] = int(item["overdue"])
        item["expired"] = int(item["expired"])
        item["due"] = item["overdue"] + item["expired"]
        item["oldest_due_date"] = _iso(item["oldest_due_date"])
    projects.sort(key=lambda item: (item["oldest_due_date"] or "", item["project_id"]))
    return {
        "today": today.isoformat(),
        "overdue": sum(item["overdue"] for item in projects),
        "expired": sum(item["expired"] for item in projects),
        "due": sum(item["due"] for item in projects),
        "projects": projects,
    }


def _reset_memory_for_tests() -> None:
    _memory_rows.clear()
