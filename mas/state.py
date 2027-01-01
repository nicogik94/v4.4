"""
v4 Multi-Agent System — State Models (Shared Blackboard)
All project data flows through this typed state. Each agent reads scoped slices and writes structured outputs.
"""
from __future__ import annotations
from pydantic import BaseModel, Field, PrivateAttr, field_validator, model_validator
from typing import Literal, Optional, Any, get_args, get_origin
from decision_economics import CostComparison
from datetime import datetime
from enum import Enum
import json
import math
import re

from clarifications import ClarificationAnswer, ClarificationCycle
from ingestion_contract import DEFAULT_INGESTION_SOURCE, LEGACY_CONTRACT_VERSION
from workflow_templates import (
    DEFAULT_PROJECT_TYPE,
    STRATEGIC_AUDIT_PHASE_SEQUENCE,
    get_workflow_phase_sequence,
    normalize_project_type,
)


DEFAULT_OUTPUT_LANGUAGE = "en"
OUTPUT_LANGUAGE_ES_MX = "es-MX"
ALLOWED_OUTPUT_LANGUAGES: tuple[str, ...] = (DEFAULT_OUTPUT_LANGUAGE, OUTPUT_LANGUAGE_ES_MX)
DEFAULT_REPORT_MODE = "standard"
REPORT_MODE_DECISION_MEMO_PILOT_PLAN = "decision_memo_pilot_plan"
ALLOWED_REPORT_MODES: tuple[str, ...] = (DEFAULT_REPORT_MODE, REPORT_MODE_DECISION_MEMO_PILOT_PLAN)


def normalize_output_language(value: Any) -> str:
    normalized = str(value).strip() if isinstance(value, str) else ""
    if normalized not in ALLOWED_OUTPUT_LANGUAGES:
        allowed = ", ".join(ALLOWED_OUTPUT_LANGUAGES)
        raise ValueError(f"output_language must be one of: {allowed}")
    return normalized


def normalize_report_mode(value: Any) -> str:
    normalized = str(value).strip() if isinstance(value, str) else ""
    if normalized not in ALLOWED_REPORT_MODES:
        allowed = ", ".join(ALLOWED_REPORT_MODES)
        raise ValueError(f"report_mode must be one of: {allowed}")
    return normalized


class PhaseStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    STALE = "stale"  # invalidated by upstream change


class Verdict(str, Enum):
    LIKELY_CONFIRMED = "LIKELY_CONFIRMED"
    LIKELY_REJECTED = "LIKELY_REJECTED"
    NEEDS_MONITORING = "NEEDS_MONITORING"
    CONFIRMED = "CONFIRMED"
    REJECTED = "REJECTED"


class Priority(str, Enum):
    CRITICAL = "CRITICAL"
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"


_ALLOWED_PRIORITY_LABELS = {item.value for item in Priority}
_LOW_PRIORITY_SEMANTIC_ALIASES = {
    "DEFERRED",
    "BLOCKED",
    "DEFER",
    "DO_NOT_START",
    "DO_NOT_DO",
    "PARKED",
}


def _priority_label_key(value: Any) -> str:
    return "_".join(str(value).strip().upper().replace("-", " ").split())


class DecisionObjectStatus(str, Enum):
    FRESH = "fresh"
    STALE = "stale"
    REBUILD_FAILED = "rebuild_failed"


class KnowledgeItemStatus(str, Enum):
    FRESH = "fresh"
    STALE = "stale"
    EXPIRED = "expired"
    QUARANTINED = "quarantined"


class KnowledgeSyncJobStatus(str, Enum):
    PENDING = "pending"
    COMPLETED = "completed"
    FAILED = "failed"


class FileParseStatus(str, Enum):
    PENDING = "pending"
    COMPLETED = "completed"
    FAILED = "failed"


class FileRole(str, Enum):
    CONTEXT = "context"
    DATA = "data"


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    GRANTED = "granted"
    REJECTED = "rejected"


class Provenance(BaseModel):
    source_type: str = "phase_output"
    source_ref: str = ""
    captured_at: str = ""
    captured_by: str = ""
    connector: str = ""
    external_uri: str = ""
    checksum: str = ""
    notes: str = ""


class Decision(BaseModel):
    decision_id: str = ""
    project_id: str = ""
    title: str = ""
    domain: str = ""
    summary: str = ""
    status: str = "active"
    scenario_key: str = "primary"
    hypothesis_ids: list[str] = Field(default_factory=list)
    risk_ids: list[str] = Field(default_factory=list)
    action_ids: list[str] = Field(default_factory=list)
    signal_ids: list[str] = Field(default_factory=list)
    approval_ids: list[str] = Field(default_factory=list)
    outcome_ids: list[str] = Field(default_factory=list)


class Evidence(BaseModel):
    evidence_id: str = ""
    title: str = ""
    summary: str = ""
    category: str = ""
    source_phase: str = ""
    linked_decision_ids: list[str] = Field(default_factory=list)
    linked_hypothesis_ids: list[str] = Field(default_factory=list)
    linked_risk_ids: list[str] = Field(default_factory=list)
    untrusted_source: bool = False
    provenance: Provenance = Field(default_factory=Provenance)


class Risk(BaseModel):
    risk_id: str = ""
    title: str = ""
    summary: str = ""
    severity: str = "medium"
    source_phase: str = ""
    status: str = "active"
    linked_decision_ids: list[str] = Field(default_factory=list)
    linked_hypothesis_ids: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)


class DecisionAction(BaseModel):
    action_id: str = ""
    title: str = ""
    priority: str = ""
    status: str = "proposed"
    summary: str = ""
    linked_decision_ids: list[str] = Field(default_factory=list)
    linked_hypothesis_ids: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    source_phase: str = "strategy"


class Signal(BaseModel):
    signal_id: str = ""
    name: str = ""
    description: str = ""
    kind: str = ""
    confidence: Optional[float] = None
    source_phase: str = ""
    cadence: str = ""
    linked_decision_ids: list[str] = Field(default_factory=list)
    linked_hypothesis_ids: list[str] = Field(default_factory=list)
    untrusted_source: bool = False
    provenance: Provenance = Field(default_factory=Provenance)


class ApprovalRecord(BaseModel):
    approval_id: str = ""
    approval_type: str = ""
    status: ApprovalStatus = ApprovalStatus.PENDING
    requested_at: Optional[str] = None
    resolved_at: Optional[str] = None
    requested_by: str = ""
    resolved_by: str = ""
    scope: str = ""
    reason: str = ""


class OutcomeLink(BaseModel):
    outcome_id: str = ""
    hypothesis_id: str = ""
    phase: str = ""
    predicted_probability: float = 0.0
    actual_outcome: Optional[bool] = None
    framework_used: str = ""
    recorded_at: str = ""
    notes: str = ""


class CalibrationSnapshot(BaseModel):
    snapshot_id: str = ""
    recorded_at: str = ""
    brier_score: Optional[float] = None
    sqi_overall: Optional[float] = None
    det_score_overall: Optional[float] = None
    dq_total: Optional[float] = None
    notes: str = ""


class DecisionObjects(BaseModel):
    schema_version: str = "1.0"
    rebuilt_at: str = ""
    source_state_hash: str = ""
    status: DecisionObjectStatus = DecisionObjectStatus.FRESH
    rebuild_error: str = ""
    primary_decision: Optional[Decision] = None
    evidences: list[Evidence] = Field(default_factory=list)
    risks: list[Risk] = Field(default_factory=list)
    actions: list[DecisionAction] = Field(default_factory=list)
    signals: list[Signal] = Field(default_factory=list)
    approvals: list[ApprovalRecord] = Field(default_factory=list)
    outcomes: list[OutcomeLink] = Field(default_factory=list)
    calibration_snapshots: list[CalibrationSnapshot] = Field(default_factory=list)


class SourceRegistryEntry(BaseModel):
    source_id: str = ""
    name: str = ""
    source_kind: str = "offline_fixture"
    connector_type: str = "offline_fixture"
    owner: str = ""
    domain_tags: list[str] = Field(default_factory=list)
    sensitivity: str = "internal"
    trust_tier: str = "operator_curated"
    enabled: bool = True
    access_mode: str = "manual"
    freshness_policy_id: str = "default_offline"
    secret_ref: str = ""
    notes: str = ""
    last_sync_at: str = ""
    last_success_at: str = ""
    last_error: str = ""
    last_checksum_sha256: str = ""


class KnowledgeItem(BaseModel):
    item_id: str = ""
    evidence_id: str = ""
    source_id: str = ""
    source_ref: str = ""
    locator: str = ""
    title: str = ""
    summary: str = ""
    structured_payload: dict[str, Any] = Field(default_factory=dict)
    observed_at: str = ""
    captured_at: str = ""
    effective_at: str = ""
    expires_at: str = ""
    checksum_sha256: str = ""
    provenance: Provenance = Field(default_factory=Provenance)
    freshness_status: KnowledgeItemStatus = KnowledgeItemStatus.FRESH
    trust_tier: str = "operator_curated"
    sensitivity: str = "internal"
    untrusted_source: bool = True
    eligible_for_retrieval: bool = False


class FreshnessPolicy(BaseModel):
    policy_id: str = "default_offline"
    name: str = "Offline fixture default"
    stale_after_hours: int = 72
    expire_after_hours: int = 168
    manual_review_required: bool = False
    allow_stale_read: bool = True
    notes: str = ""


class KnowledgeSyncJob(BaseModel):
    job_id: str = ""
    source_id: str = ""
    requested_at: str = ""
    completed_at: str = ""
    requested_by: str = ""
    status: KnowledgeSyncJobStatus = KnowledgeSyncJobStatus.PENDING
    mode: str = "manual"
    item_count: int = 0
    inserted_count: int = 0
    updated_count: int = 0
    removed_count: int = 0
    error: str = ""
    checksum_sha256: str = ""
    notes: str = ""


class KnowledgeSyncState(BaseModel):
    status: str = "idle"
    last_sync_at: str = ""
    last_success_at: str = ""
    last_error: str = ""
    last_job_id: str = ""
    jobs: list[KnowledgeSyncJob] = Field(default_factory=list)


class FileParseSummary(BaseModel):
    parser_kind: str = ""
    status: FileParseStatus = FileParseStatus.PENDING
    error: str = ""
    page_count: int = 0
    row_count: int = 0
    sheet_count: int = 0
    sheet_name: str = ""
    chunk_count: int = 0
    knowledge_item_count: int = 0
    evidence_count: int = 0
    signal_count: int = 0
    read_issues: dict[str, list[int | str]] = Field(default_factory=dict, exclude_if=lambda issues: not issues)


class UploadedFileManifest(BaseModel):
    file_id: str = ""
    source_id: str = ""
    filename: str = ""
    media_type: str = ""
    size_bytes: int = 0
    checksum_sha256: str = ""
    uploaded_at: str = ""
    uploaded_by: str = ""
    parser_kind: str = ""
    storage_ref: str = ""
    role: FileRole = FileRole.CONTEXT
    import_mode: str = "knowledge"
    parse_summary: FileParseSummary = Field(default_factory=FileParseSummary)


class KnowledgeLayerState(BaseModel):
    schema_version: str = "0.1"
    sources: list[SourceRegistryEntry] = Field(default_factory=list)
    items: list[KnowledgeItem] = Field(default_factory=list)
    freshness_policies: list[FreshnessPolicy] = Field(default_factory=list)
    sync_state: KnowledgeSyncState = Field(default_factory=KnowledgeSyncState)
    uploaded_files: list[UploadedFileManifest] = Field(default_factory=list)


# ═══ Phase 0: Classify ═══

class OODALoop(BaseModel):
    observe: str = ""
    orient: str = ""
    decide: str = ""
    act: str = ""
    freq: str = "Weekly"

    @field_validator("observe", "orient", "decide", "act", "freq", mode="before")
    @classmethod
    def _coerce_textish_fields(cls, value):
        """Accept bullet lists from the LLM and flatten them into readable text."""
        if value is None:
            return ""
        if isinstance(value, list):
            return "; ".join(str(item).strip() for item in value if str(item).strip())
        return value


class ClassifyOutput(BaseModel):
    domain: str = ""
    justification: str = ""
    bf: float = 0.0
    variety_env: str = ""
    variety_sys: str = ""
    variety_gaps: Any = ""
    variety_decision: str = ""
    ooda: OODALoop = Field(default_factory=OODALoop)
    rpd_pattern: str = ""
    sensemaking_anchors: Any = ""
    expectancy_violations: Any = ""
    reference_class: str = ""
    dq: list[float] = Field(default_factory=lambda: [0, 0, 0, 0])
    maturity_assessment: str = ""
    spiral_depth: str = ""


# ═══ Phase 1: Hypotheses ═══

class Hypothesis(BaseModel):
    id: str
    text: str
    justification: str = ""
    signal: str = ""
    alpha: float = 1.0
    beta: float = 1.0
    confirm: str = ""
    reject: str = ""
    evoi: str = "medium"
    portfolio_cluster: str = ""
    status: str = "OPEN"
    evidence_ids: list[str] = Field(default_factory=list)


class GauntletResult(BaseModel):
    id: str
    risk_rank: int = 0
    frameworks: list[dict] = Field(default_factory=list)
    crux: str = ""
    top_fmea: dict = Field(default_factory=dict)
    fta_cut_set: str = ""


class GauntletOutput(BaseModel):
    results: list[GauntletResult] = Field(default_factory=list)
    portfolio_correlation: float = 0.0
    mece_gaps: str = ""
    thompson_priority: str = ""
    evoi_ranking: str = ""


# ═══ Phase 2: Audit ═══

class FMEAItem(BaseModel):
    component: str
    failure_mode: str = ""
    effect: str = ""
    s: int = 1
    o: int = 1
    d: int = 1
    rpn: int = 0
    action: str = ""
    evidence: str = ""


class HAZOPItem(BaseModel):
    node: str
    guide_word: str = ""
    deviation: str = ""
    consequence: str = ""
    evidence: str = ""


class STPAItem(BaseModel):
    control_action: str
    uca_type: str = ""
    hazard: str = ""
    constraint: str = ""


class AuditOutput(BaseModel):
    data_based: bool = False
    fmea: list[FMEAItem] = Field(default_factory=list)
    hazop: list[HAZOPItem] = Field(default_factory=list)
    stpa: list[STPAItem] = Field(default_factory=list)
    fta: dict = Field(default_factory=dict)
    swiss_cheese: dict = Field(default_factory=dict)
    top_findings: list[str] = Field(default_factory=list)
    h_norm_estimate: str = ""
    observation_needs: list[str] = Field(default_factory=list)


# ═══ Phase 3: Strategy ═══

class PreliminaryVerdict(BaseModel):
    id: str
    verdict: Verdict = Verdict.NEEDS_MONITORING
    evidence: str = ""
    monitoring_plan: str = ""


class StrategyAction(BaseModel):
    priority: Priority = Priority.MEDIUM
    action: str = ""
    justification: str = ""
    evidence_chain: str = ""
    expected_impact: str = ""
    effort: str = ""
    timeline: str = ""
    risk_if_ignored: str = ""
    framework_source: str = ""

    @field_validator("priority", mode="before")
    @classmethod
    def normalize_priority_aliases(cls, value):
        key = _priority_label_key(value)
        if key in _LOW_PRIORITY_SEMANTIC_ALIASES:
            return Priority.LOW
        if key in _ALLOWED_PRIORITY_LABELS:
            return key
        return value


# Lenient readers for the optional, model-generated decision-integrity fields.
# One malformed value in an optional field must not fail the whole Strategy or
# Monitor phase (that costs a repair call or the phase). A value that cannot be
# read becomes absent, which mas/decision_integrity.py already treats as
# unverified: an unstated count is not_machine_checkable, missing provenance is
# unsupported. Nothing is coerced into a value the model did not write.
_LENIENT_TRUE = frozenset({"true", "yes", "1", "on", "si", "sí"})
_LENIENT_FALSE = frozenset({"false", "no", "0", "off", ""})
# A measurable criterion's comparator, as the ledger records it.
_CRITERION_COMPARATORS = {">=": ">=", "<=": "<=", ">": ">", "<": "<", "=": "=", "≥": ">=", "≤": "<="}
_PLAIN_NUMBER_RX = re.compile(r"^[+-]?(?:\d+(?:\.\d+)?|\.\d+)$")
_MAX_THRESHOLD_UNIT_CHARS = 32


def _lenient_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ""


def _lenient_optional_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _lenient_optional_int(value: Any) -> Optional[int]:
    number = _lenient_optional_float(value)
    if number is None or not number.is_integer():
        return None
    return int(number)


class MeasurableCriterion(BaseModel):
    """A success condition expressed in numbers a machine can check.

    Additive and optional. Any count left ``None`` simply makes the criterion
    ``not_machine_checkable`` in mas/decision_integrity.py — never guessed at.

    ``comparator``, ``threshold_value`` and ``threshold_unit`` state a
    threshold that is not a count (``< 4.31``, ``<= 1 %``);
    mas/prediction_ledger.py reads them only when ``required_successes`` is
    unset, and records only a unit of ``%`` or none. A malformed
    comparator or value is read as ``None``, and a malformed unit voids the
    value, so a threshold is never half-read. ``due`` is when this criterion
    can be checked; it is kept as written, and the ledger accepts only an
    ISO date or one relative horizon from it (a criterion whose own due date
    cannot be read is rejected, never moved to ``strategy.review_date``).
    """

    criterion_id: str = ""
    statement: str = ""
    required_successes: Optional[int] = None
    population: Optional[int] = None
    eligible_observations: Optional[int] = None
    observations_by_deadline: Optional[int] = None
    hard_gate: bool = False
    comparator: Optional[str] = None
    threshold_value: Optional[float] = None
    threshold_unit: str = ""
    due: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def _void_threshold_with_unreadable_unit(cls, data: Any) -> Any:
        # Dropping an unreadable unit would turn "4.31 <unit>" into a bare 4.31,
        # a different condition; the value goes with it instead.
        if isinstance(data, dict) and "threshold_unit" in data:
            unit = data.get("threshold_unit")
            if unit is not None and (
                not isinstance(unit, str) or len(unit.strip()) > _MAX_THRESHOLD_UNIT_CHARS
            ):
                data = {**data, "threshold_value": None, "threshold_unit": ""}
        return data

    @field_validator("criterion_id", "statement", mode="before")
    @classmethod
    def _read_text(cls, value: Any) -> str:
        return _lenient_text(value)

    @field_validator("comparator", mode="before")
    @classmethod
    def _read_comparator(cls, value: Any) -> Optional[str]:
        if not isinstance(value, str):
            return None
        return _CRITERION_COMPARATORS.get(value.strip())

    @field_validator("threshold_value", mode="before")
    @classmethod
    def _read_threshold_value(cls, value: Any) -> Optional[float]:
        # A plain number only: "$4.31" or "4.x" is not read as 4.31 or 4.
        if isinstance(value, str):
            value = value.strip()
            if not _PLAIN_NUMBER_RX.match(value):
                return None
        return _lenient_optional_float(value)

    @field_validator("threshold_unit", mode="before")
    @classmethod
    def _read_threshold_unit(cls, value: Any) -> str:
        return value.strip() if isinstance(value, str) else ""

    @field_validator("due", mode="before")
    @classmethod
    def _read_due(cls, value: Any) -> Optional[str]:
        # Absent or blank means "no own due date" (strategy.review_date
        # applies). Anything else is kept so an unreadable value is rejected
        # by the ledger rather than silently replaced by review_date.
        if value is None:
            return None
        if isinstance(value, str):
            return value.strip() or None
        try:
            text = json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(value)
        return text[:200]

    @field_validator(
        "required_successes", "population", "eligible_observations", "observations_by_deadline", mode="before"
    )
    @classmethod
    def _read_count(cls, value: Any) -> Optional[int]:
        # A count cannot be negative; one that is was not read correctly, and a
        # misread count must not produce an "impossible" verdict.
        number = _lenient_optional_int(value)
        return None if number is None or number < 0 else number

    @field_validator("hard_gate", mode="before")
    @classmethod
    def _read_hard_gate(cls, value: Any) -> bool:
        # An unreadable gate status fails closed: treated as a gate, an
        # uncheckable criterion then needs operator review instead of passing.
        if value is None:
            return False
        if isinstance(value, (bool, int, float)):
            return value != 0
        if isinstance(value, str):
            text = value.strip().casefold()
            if text in _LENIENT_TRUE:
                return True
            if text in _LENIENT_FALSE:
                return False
        return True


class StrategyOutput(BaseModel):
    preliminary_verdicts: list[PreliminaryVerdict] = Field(default_factory=list)
    executive_strategy: str = ""
    strategies: list[StrategyAction] = Field(default_factory=list)
    implementation_sequence: str = ""
    success_metrics: list[str] = Field(default_factory=list)
    monitoring_plan: str = ""
    review_date: str = ""
    confidence: str = ""
    reentry_check: str = ""
    # Optional structured form of the success conditions. Deliberately absent
    # from STRATEGY_REQUIRED_TOP_LEVEL_KEYS so persisted and legacy Strategy
    # payloads stay valid.
    measurable_criteria: list[MeasurableCriterion] = Field(default_factory=list)

    @field_validator("measurable_criteria", mode="before")
    @classmethod
    def _read_measurable_criteria(cls, value: Any) -> list:
        # Optional and model-generated: an unreadable container or entry is
        # dropped instead of failing the Strategy phase. A bare string is a
        # criterion statement with no declared counts.
        if isinstance(value, (dict, MeasurableCriterion)):
            value = [value]
        if not isinstance(value, list):
            return []
        entries: list = []
        for item in value:
            if isinstance(item, (dict, MeasurableCriterion)):
                entries.append(item)
            elif isinstance(item, str) and item.strip():
                entries.append({"statement": item})
        return entries


STRATEGY_REQUIRED_TOP_LEVEL_KEYS = (
    "preliminary_verdicts",
    "executive_strategy",
    "strategies",
    "implementation_sequence",
    "success_metrics",
    "monitoring_plan",
    "review_date",
    "confidence",
    "reentry_check",
)


def normalize_strategy_payload(payload):
    """Normalize known flexible Strategy fields after raw key presence is checked."""
    if not isinstance(payload, dict):
        return payload
    normalized = dict(payload)
    reentry_check = normalized.get("reentry_check")
    if reentry_check is None:
        normalized["reentry_check"] = ""
    elif isinstance(reentry_check, str):
        normalized["reentry_check"] = reentry_check
    elif isinstance(reentry_check, (dict, list)):
        import json

        normalized["reentry_check"] = json.dumps(
            reentry_check,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            default=str,
        )
    return normalized


def validate_strategy_payload(payload) -> StrategyOutput:
    """Enforce explicit Strategy key presence before typed/default validation."""
    if not isinstance(payload, dict):
        raise ValueError("Strategy output must be a JSON object")
    missing = [
        key for key in STRATEGY_REQUIRED_TOP_LEVEL_KEYS if key not in payload
    ]
    if missing:
        raise ValueError(
            "Strategy output missing contractual top-level keys: "
            + ", ".join(missing)
        )
    return StrategyOutput(**normalize_strategy_payload(payload))


# ═══ Phase 4: Monitor ═══

class MonitorScheduleItem(BaseModel):
    metric: str = ""
    owner: str = ""
    source: str = ""


class MonitorOODASchedule(BaseModel):
    daily: list[MonitorScheduleItem] = Field(default_factory=list)
    weekly: list[MonitorScheduleItem] = Field(default_factory=list)
    monthly: list[MonitorScheduleItem] = Field(default_factory=list)


class ThresholdDerivation(BaseModel):
    """Inputs and operation sufficient to recompute a derived threshold."""

    inputs: list[float] = Field(default_factory=list)
    operation: str = ""  # sum | product | difference | quotient | mean
    result: Optional[float] = None

    @field_validator("inputs", mode="before")
    @classmethod
    def _read_inputs(cls, value: Any) -> list[float]:
        # Dropping one unreadable input would recompute a different derivation
        # than the one declared, so any unreadable input voids them all.
        if not isinstance(value, list):
            return []
        numbers = [_lenient_optional_float(item) for item in value]
        return [] if any(number is None for number in numbers) else numbers

    @field_validator("operation", mode="before")
    @classmethod
    def _read_operation(cls, value: Any) -> str:
        return _lenient_text(value)

    @field_validator("result", mode="before")
    @classmethod
    def _read_result(cls, value: Any) -> Optional[float]:
        return _lenient_optional_float(value)


class ThresholdProvenance(BaseModel):
    """Where a hard control threshold came from.

    Additive and optional: a control that declares nothing is treated as
    unsupported. See mas/decision_integrity.py — the class is only honoured when
    the accompanying data verifies (an operator reference is present, the
    evidence id resolves against state, or the derivation recomputes).
    """

    provenance_class: str = ""  # operator_stated | source_evidence_backed | reproducible_derived
    operator_reference: str = ""
    evidence_id: str = ""
    # A citation proves identity, not support. To act as an authoritative
    # control a source-backed threshold must also name the numeric value it
    # claims and the structured evidence field that carries it, so the linkage
    # can be verified by equality rather than assumed.
    threshold_value: Optional[float] = None
    evidence_value_key: str = ""
    derivation: Optional[ThresholdDerivation] = None

    @field_validator(
        "provenance_class", "operator_reference", "evidence_id", "evidence_value_key", mode="before"
    )
    @classmethod
    def _read_text(cls, value: Any) -> str:
        return _lenient_text(value)

    @field_validator("threshold_value", mode="before")
    @classmethod
    def _read_threshold_value(cls, value: Any) -> Optional[float]:
        return _lenient_optional_float(value)

    @field_validator("derivation", mode="before")
    @classmethod
    def _read_derivation(cls, value: Any) -> Any:
        return value if isinstance(value, (dict, ThresholdDerivation)) else None


def _read_threshold_provenance(value: Any) -> Any:
    """An unreadable provenance record is no record: the control is unsupported."""
    return value if isinstance(value, (dict, ThresholdProvenance)) else None


class MonitorCircuitBreaker(BaseModel):
    strategy_ref: str = ""
    trip: str = ""
    reset: str = ""
    threshold_provenance: Optional[ThresholdProvenance] = None

    @field_validator("threshold_provenance", mode="before")
    @classmethod
    def _read_provenance(cls, value: Any) -> Any:
        return _read_threshold_provenance(value)


class MonitorCanary(BaseModel):
    signal: str = ""
    direction: str = ""
    window: str = ""
    meaning: str = ""
    threshold_provenance: Optional[ThresholdProvenance] = None

    @field_validator("threshold_provenance", mode="before")
    @classmethod
    def _read_provenance(cls, value: Any) -> Any:
        return _read_threshold_provenance(value)


class MonitorChaosDrill(BaseModel):
    what: str = ""
    when: str = ""
    measure: str = ""


class MonitorOutput(BaseModel):
    ooda_schedule: MonitorOODASchedule = Field(default_factory=MonitorOODASchedule)
    circuit_breakers: list[MonitorCircuitBreaker] = Field(default_factory=list)
    canaries: list[MonitorCanary] = Field(default_factory=list)
    chaos_drills: list[MonitorChaosDrill] = Field(default_factory=list)
    hro_principles_active: list[str] = Field(default_factory=list)
    reentry_watch: list[str] = Field(default_factory=list)
    commitment_score: float = 0.0
    commitment_rationale: str = ""


# ═══ SQI ═══

class SQIDimension(BaseModel):
    name: str
    score: float = 0.0
    # Empty when the model gave no letter grade. A default of "F" made every
    # ungraded dimension read as failing in mas/decision_integrity.py, and the
    # state store saves defaults, so a missing grade must not look like one.
    grade: str = ""
    finding: str = ""


class RumeltTest(BaseModel):
    consistency: dict = Field(default_factory=lambda: {"pass": False, "note": ""})
    consonance: dict = Field(default_factory=lambda: {"pass": False, "note": ""})
    advantage: dict = Field(default_factory=lambda: {"pass": False, "note": ""})
    feasibility: dict = Field(default_factory=lambda: {"pass": False, "note": ""})


class SQIOutput(BaseModel):
    sqi_overall: float = 0.0
    dimensions: list[SQIDimension] = Field(default_factory=list)
    rumelt_test: RumeltTest = Field(default_factory=RumeltTest)
    opposite_test: list[dict] = Field(default_factory=list)
    wwhtbt: list[dict] = Field(default_factory=list)
    conflicts: list[dict] = Field(default_factory=list)
    weakest_link: str = ""
    improvement_actions: list[str] = Field(default_factory=list)


# ═══ Technology Readiness & Transfer Audit ═══


def _is_list_of_strings_annotation(annotation: Any) -> bool:
    return get_origin(annotation) is list and get_args(annotation) == (str,)


def _is_list_of_dicts_annotation(annotation: Any) -> bool:
    return get_origin(annotation) is list and get_args(annotation) == (dict,)


def _list_model_annotation(annotation: Any):
    if get_origin(annotation) is not list:
        return None
    args = get_args(annotation)
    if not args:
        return None
    candidate = args[0]
    try:
        return candidate if isinstance(candidate, type) and issubclass(candidate, BaseModel) else None
    except TypeError:
        return None


def _technology_readiness_item_to_string(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float, bool)):
        return str(value)
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    if isinstance(value, dict):
        clean = {str(key): item for key, item in value.items() if item not in (None, "", [], {})}
        if not clean:
            return ""
        primary = _first_technology_readiness_value(
            clean,
            ("technology_name", "phase_name", "name", "title", "role", "owner", "category", "evidence_id", "id"),
        )
        secondary = _first_technology_readiness_value(
            clean,
            ("note", "summary", "description", "question", "action", "objective", "gap", "recommendation", "status"),
        )
        if primary and secondary and primary != secondary:
            return f"{primary} - {secondary}"
        return "; ".join(
            f"{str(key).replace('_', ' ')}: {_technology_readiness_item_to_string(item)}"
            for key, item in clean.items()
            if _technology_readiness_item_to_string(item)
        )
    if isinstance(value, (list, tuple, set)):
        return "; ".join(
            item
            for item in (_technology_readiness_item_to_string(entry) for entry in value)
            if item
        )
    return str(value).strip()


def _first_technology_readiness_value(data: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        if key in data:
            value = _technology_readiness_item_to_string(data[key])
            if value:
                return value
    return ""


def _technology_readiness_list_items(value: Any) -> list[Any]:
    if value is None or value == "":
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, set):
        return list(value)
    return [value]


def _technology_readiness_string_list(value: Any) -> list[str]:
    return [
        text
        for text in (_technology_readiness_item_to_string(item) for item in _technology_readiness_list_items(value))
        if text
    ]


def _technology_readiness_dict_list(value: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for item in _technology_readiness_list_items(value):
        if hasattr(item, "model_dump"):
            item = item.model_dump(mode="json")
        if isinstance(item, dict):
            items.append(dict(item))
        else:
            text = _technology_readiness_item_to_string(item)
            if text:
                items.append({"value": text})
    return items


def _technology_readiness_model_list(value: Any, model_class: type[BaseModel]) -> list[Any]:
    items: list[Any] = []
    for item in _technology_readiness_list_items(value):
        if hasattr(item, "model_dump"):
            item = item.model_dump(mode="json")
        if isinstance(item, dict):
            items.append(dict(item))
        else:
            text = _technology_readiness_item_to_string(item)
            if text:
                items.append(_technology_readiness_scalar_model_payload(text, model_class))
    return items


def _technology_readiness_scalar_model_payload(value: str, model_class: type[BaseModel]) -> dict[str, Any]:
    for field_name in ("phase_name", "name", "title", "claim", "objective"):
        if field_name in model_class.model_fields:
            return {field_name: value}
    for field_name, field_info in model_class.model_fields.items():
        if field_info.annotation is str:
            return {field_name: value}
    return {"value": value}


class TechnologyReadinessOutputBase(BaseModel):
    @model_validator(mode="before")
    @classmethod
    def normalize_flexible_technology_readiness_fields(cls, data):
        if not isinstance(data, dict):
            return data
        normalized = dict(data)
        for field_name, field_info in cls.model_fields.items():
            if field_name not in normalized:
                continue
            annotation = field_info.annotation
            if _is_list_of_strings_annotation(annotation):
                normalized[field_name] = _technology_readiness_string_list(normalized[field_name])
            elif _is_list_of_dicts_annotation(annotation):
                normalized[field_name] = _technology_readiness_dict_list(normalized[field_name])
            else:
                model_class = _list_model_annotation(annotation)
                if model_class is not None:
                    normalized[field_name] = _technology_readiness_model_list(normalized[field_name], model_class)
        return normalized


class TechnologyReadinessScopeOutput(TechnologyReadinessOutputBase):
    technology_name: str = ""
    assessment_boundary: str = ""
    target_environment: str = ""
    intended_next_milestone: str = ""
    stakeholders: list[str] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    validation_questions: list[str] = Field(default_factory=list)
    evidence_gaps: list[str] = Field(default_factory=list)
    confidence: str = ""


class TechnologyReadinessScientificInventoryOutput(TechnologyReadinessOutputBase):
    scientific_basis: list[str] = Field(default_factory=list)
    critical_components: list[str] = Field(default_factory=list)
    current_experiments: list[str] = Field(default_factory=list)
    known_limitations: list[str] = Field(default_factory=list)
    evidence_items: list[dict] = Field(default_factory=list)
    missing_evidence: list[str] = Field(default_factory=list)
    confidence: str = ""


class TechnologyReadinessTRLDiagnosisOutput(TechnologyReadinessOutputBase):
    current_trl: int = 0
    target_trl: int = 0
    confidence: str = ""
    current_phase_name: str = ""
    evidence_supporting_current_trl: list[str] = Field(default_factory=list)
    why_not_higher: str = ""
    evidence_gaps: list[str] = Field(default_factory=list)
    legal_or_certification_disclaimer: str = ""


class ResearchIndustryCriterionScore(TechnologyReadinessOutputBase):
    score: float = 0.0
    evidence: str = ""
    gap: str = ""
    recommendation: str = ""


class TechnologyReadinessResearchIndustryAlignmentOutput(TechnologyReadinessOutputBase):
    criteria_scores: dict[str, ResearchIndustryCriterionScore] = Field(default_factory=dict)
    overall_alignment_score: float = 0.0
    top_alignment_strengths: list[str] = Field(default_factory=list)
    top_alignment_gaps: list[str] = Field(default_factory=list)
    prioritized_industrial_applications: list[str] = Field(default_factory=list)
    confidence: str = ""


class IPProtectionAxisAssessment(TechnologyReadinessOutputBase):
    preliminary_assessment: str = ""
    evidence: list[str] = Field(default_factory=list)
    gap: str = ""
    disclosure_risk: str = ""
    recommended_review: str = ""


class TechnologyReadinessIPProtectionAxisOutput(TechnologyReadinessOutputBase):
    material_composition: IPProtectionAxisAssessment = Field(default_factory=IPProtectionAxisAssessment)
    synthesis_method: IPProtectionAxisAssessment = Field(default_factory=IPProtectionAxisAssessment)
    specific_use: IPProtectionAxisAssessment = Field(default_factory=IPProtectionAxisAssessment)
    device_or_system: IPProtectionAxisAssessment = Field(default_factory=IPProtectionAxisAssessment)
    critical_parameters: IPProtectionAxisAssessment = Field(default_factory=IPProtectionAxisAssessment)
    know_how: IPProtectionAxisAssessment = Field(default_factory=IPProtectionAxisAssessment)
    ip_risk_notes: list[str] = Field(default_factory=list)
    specialist_review_required: bool = True
    confidence: str = ""


class TechnologyReadinessNextLevelRecommendationsOutput(TechnologyReadinessOutputBase):
    current_trl: int = 0
    next_target_trl: int = 0
    current_phase_name: str = ""
    next_phase_name: str = ""
    main_gap_to_next_level: str = ""
    recommended_actions: list[dict] = Field(default_factory=list)
    required_tests: list[str] = Field(default_factory=list)
    required_evidence: list[str] = Field(default_factory=list)
    expected_deliverables: list[str] = Field(default_factory=list)
    risks_to_reduce: list[str] = Field(default_factory=list)
    suggested_owners: list[str] = Field(default_factory=list)
    estimated_time_range: str = ""
    advancement_criteria: list[str] = Field(default_factory=list)
    confidence: str = ""


class TechnologyReadinessTechnicalValidationPlanOutput(TechnologyReadinessOutputBase):
    validation_tests: list[dict] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    measurement_plan: list[str] = Field(default_factory=list)
    failure_modes: list[str] = Field(default_factory=list)
    evidence_to_collect: list[str] = Field(default_factory=list)
    confidence: str = ""


class TechnologyReadinessIndustrialTransferPlanOutput(TechnologyReadinessOutputBase):
    ideal_industrial_partner: str = ""
    partner_validation_needed: list[str] = Field(default_factory=list)
    minimum_transfer_package: list[str] = Field(default_factory=list)
    transfer_model_options: list[str] = Field(default_factory=list)
    negotiation_risks: list[str] = Field(default_factory=list)
    evidence_required_before_transfer: list[str] = Field(default_factory=list)
    confidence: str = ""


class RoadmapPhase(TechnologyReadinessOutputBase):
    trl: str = ""
    phase_name: str = ""
    time_range: str = ""
    objective: str = ""
    evidence_needed: list[str] = Field(default_factory=list)
    decision_gate: str = ""


class TechnologyReadinessReadinessRoadmapOutput(TechnologyReadinessOutputBase):
    roadmap_phases: list[RoadmapPhase] = Field(default_factory=list)
    timeline: list[dict] = Field(default_factory=list)
    decision_gates: list[dict] = Field(default_factory=list)
    resources_needed: list[str] = Field(default_factory=list)
    go_no_go_criteria: list[str] = Field(default_factory=list)
    confidence: str = ""


class TechnologyReadinessExecutiveSummaryOutput(TechnologyReadinessOutputBase):
    current_trl: int = 0
    target_trl: int = 0
    readiness_verdict_code: str = "not_assessable"
    readiness_verdict: str = ""
    top_blockers: list[str] = Field(default_factory=list)
    recommended_next_step: str = ""
    operator_summary: str = ""
    confidence: str = ""


TECHNOLOGY_READINESS_OUTPUT_MODELS = {
    "scope": TechnologyReadinessScopeOutput,
    "scientific_inventory": TechnologyReadinessScientificInventoryOutput,
    "trl_diagnosis": TechnologyReadinessTRLDiagnosisOutput,
    "research_industry_alignment": TechnologyReadinessResearchIndustryAlignmentOutput,
    "ip_protection_axis": TechnologyReadinessIPProtectionAxisOutput,
    "next_level_recommendations": TechnologyReadinessNextLevelRecommendationsOutput,
    "technical_validation_plan": TechnologyReadinessTechnicalValidationPlanOutput,
    "industrial_transfer_plan": TechnologyReadinessIndustrialTransferPlanOutput,
    "readiness_roadmap": TechnologyReadinessReadinessRoadmapOutput,
    "executive_summary": TechnologyReadinessExecutiveSummaryOutput,
}


def validate_technology_readiness_output(phase: str, payload: dict):
    model = TECHNOLOGY_READINESS_OUTPUT_MODELS.get(phase)
    if model is None:
        raise ValueError(f"Unsupported technology readiness phase: {phase}")
    return model(**payload)

# ═══ Deterministic Scoring ═══

class DetScores(BaseModel):
    overall: float = 0.0
    specificity: float = 0.0
    mece: float = 0.0
    evidence_linkage: float = 0.0
    consistency: float = 0.0
    actionability: float = 0.0
    contradictions: list[str] = Field(default_factory=list)


# ═══ Phase 5: Report ═══

def recorded_dq_total(state: "ProjectState") -> Optional[float]:
    """Total decision-quality score for a project, or None when none is recorded.

    Single source of truth for "what is this project's DQ", so the dashboard and
    the machine-readable dossier cannot disagree about the same score.

    DQ is recorded by the classify phase: ``_store_phase_output`` writes the four
    values onto ``state.classify.dq`` and the classify gate scores them with
    ``sum(state.classify.dq)``. The separate six-field ``state.dq`` model is
    never populated by any workflow code and is consulted only as a fallback for
    a persisted state that already carries values.

    Both sources default to all-zero, so an all-zero breakdown means "never
    scored" rather than "scored zero"; reporting 0.0 would present an unscored
    project as one that measured zero.

    Known limit of the current storage contract: an unrecorded score and a
    genuine exact-zero score are both all-zero and therefore indistinguishable
    here. Separating them needs an explicit recorded/not-recorded representation
    for DQ, which is a scoring redesign and deliberately out of scope.
    """
    classify = getattr(state, "classify", None)
    classify_scores = list(getattr(classify, "dq", []) or []) if classify else []
    if classify_scores:
        total = float(sum(classify_scores))
        if total > 0:
            return total

    legacy = getattr(state, "dq", None)
    if legacy is not None:
        legacy_total = float(sum(legacy.model_dump().values()))
        if legacy_total > 0:
            return legacy_total

    return None


class DQScores(BaseModel):
    frame: float = 0.0
    alt: float = 0.0
    info: float = 0.0
    val: float = 0.0
    reas: float = 0.0
    commit: float = 0.0


# ═══ Meta-Learning ═══

class Prediction(BaseModel):
    hypothesis_id: str
    predicted_probability: float
    actual_outcome: Optional[bool] = None
    phase: str = ""
    framework_used: str = ""
    timestamp: datetime = Field(default_factory=datetime.now)


class PhaseFailureDiagnostic(BaseModel):
    phase: str = ""
    category: str = ""
    message: str = ""
    captured_at: str = ""


STRATEGY_DERIVED_PHASES = ("sqi", "monitor", "report")
PERSISTED_STRATEGY_CONTRACT_FAILURE_CATEGORY = "persisted_strategy_contract"
PERSISTED_STRATEGY_CONTRACT_FAILURE_MESSAGE = (
    "Persisted completed Strategy failed the explicit nine-key contract and "
    "was invalidated during state reconstruction."
)


def invalidate_strategy_dependency_cone(
    state,
    *,
    strategy_status: PhaseStatus | None = None,
    strategy_failure: PhaseFailureDiagnostic | None = None,
) -> list[str]:
    """Clear Strategy authority and its complete derived lifecycle cone."""
    invalidated: list[str] = []
    for phase in STRATEGY_DERIVED_PHASES:
        value = getattr(state, phase, None)
        had_output = bool(value) if phase == "report" else value is not None
        had_lifecycle = (
            state.phase_status.get(phase, PhaseStatus.PENDING) != PhaseStatus.PENDING
            or phase in state.phase_confidence
            or phase in state.phase_summaries
            or phase in state.phase_run_completed_at
            or phase in state.phase_failure_details
        )
        setattr(state, phase, None)
        if phase == "report":
            state.report_output_language = None
            state.report_output_mode = None
        if had_output or had_lifecycle:
            state.phase_status[phase] = PhaseStatus.STALE
            invalidated.append(phase)
        state.phase_confidence.pop(phase, None)
        state.phase_summaries.pop(phase, None)
        state.phase_run_completed_at.pop(phase, None)
        state.phase_failure_details.pop(phase, None)

    state.strategy = None
    state.strategy_raw = None
    state.det_scores = None
    state.phase_confidence.pop("strategy", None)
    state.phase_summaries.pop("strategy", None)
    state.phase_run_completed_at.pop("strategy", None)
    state.phase_failure_details.pop("strategy", None)
    if strategy_status is not None:
        state.phase_status["strategy"] = strategy_status
    if strategy_failure is not None:
        state.phase_failure_details["strategy"] = strategy_failure
    return invalidated


# ═══ MASTER PROJECT STATE ═══

class RequiredCondition(BaseModel, extra="forbid", str_strip_whitespace=True):
    """Operator assertions. Missing status never counts as verification."""
    name: str = Field(min_length=1, max_length=140, pattern=r"^[^\x00-\x1f\x7f]+$")
    status: Literal["met", "failed", "unknown"] = "unknown"
    evidence: str = Field(default="", max_length=220, pattern=r"^[^\x00-\x1f\x7f]*$")


class DecisionOption(BaseModel, extra="forbid", str_strip_whitespace=True):
    name: str = Field(min_length=1, max_length=60, pattern=r"^[^\x00-\x1f\x7f#*<>\[\]]+$")
    requirements: list[RequiredCondition] = Field(default_factory=list, max_length=10)


class DecisionComparison(BaseModel, extra="forbid", str_strip_whitespace=True):
    options: list[DecisionOption] = Field(min_length=2, max_length=8)
    owner: str = Field(default="", max_length=80, pattern=r"^[^\x00-\x1f\x7f]*$")
    economics: CostComparison | None = None

    @model_validator(mode="after")
    def distinct_names(self):
        if self.economics is not None and len(self.options) != 2:
            raise ValueError("Economic comparison requires exactly two offers")
        names = {" ".join(o.name.casefold().split()).rstrip(".") for o in self.options}
        if "" in names or len(names) != len(self.options):
            raise ValueError("Comparison options need distinct names")
        return self


class WebSource(BaseModel, extra="forbid"):
    """Attributed public citation, not a project upload or independently validated fact."""
    url: str = Field(min_length=1, max_length=2048)
    title: str = Field(max_length=240)
    accessed_on: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    excerpt: str = Field(default="", max_length=150)

    @field_validator("url")
    @classmethod
    def public_link(cls, value):
        from urllib.parse import urlsplit

        link = urlsplit(value)
        if (link.scheme not in {"http", "https"} or not link.hostname or link.username is not None
                or link.password is not None or link.port not in {None, 80, 443}
                or re.search(r"[\s<>\\\x00-\x1f\x7f]", value)):
            raise ValueError("Unsupported public citation")
        return value


class WebReview(BaseModel, extra="forbid"):
    status: Literal["started", "cited", "no_citations", "unavailable", "incomplete"] = "started"
    limit: int = Field(ge=1, le=10, strict=True)
    used: int | None = Field(default=None, ge=0, le=10, strict=True)
    cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    sources: list[WebSource] = Field(default_factory=list, max_length=100)


class ProjectState(BaseModel):
    """The shared blackboard. All agents read from and write to this."""
    # Identity
    project_id: str = ""
    project_name: str = ""
    project_type: str = DEFAULT_PROJECT_TYPE
    created_at: datetime = Field(default_factory=datetime.now)
    # W8.1 compatibility bindings. PostgreSQL currentness remains authoritative;
    # these fields attribute the mutable working copy without replacing history.
    effective_input_snapshot_id: str = ""
    analysis_generation_id: str = ""
    # Exact governed input projections consumed by prompt-facing phases. These
    # are authority references/fingerprints, never copied evidence content.
    analysis_input_attestations: dict[str, dict[str, Any]] = Field(default_factory=dict)

    # Input
    brief: str = ""
    data: str = ""
    comparison: Optional[DecisionComparison] = None
    # Explicit public designation is not, by itself, permission to search.
    confidential: bool = Field(default=True, strict=True)
    web_review: WebReview | None = None
    ingestion_contract_version: str = LEGACY_CONTRACT_VERSION
    ingestion_source: str = DEFAULT_INGESTION_SOURCE
    ingestion_external_case_id: str = ""
    ingestion_metadata: dict[str, Any] = Field(default_factory=dict)
    output_language: str = DEFAULT_OUTPUT_LANGUAGE
    report_mode: str = DEFAULT_REPORT_MODE
    imported_evidence: list[Evidence] = Field(default_factory=list)
    imported_signals: list[Signal] = Field(default_factory=list)
    knowledge_layer: Optional[KnowledgeLayerState] = None
    clarification_cycles: list[ClarificationCycle] = Field(default_factory=list)
    clarification_answers: list[ClarificationAnswer] = Field(default_factory=list)

    # Phase tracking
    current_phase: str = "classify"
    phase_status: dict[str, PhaseStatus] = Field(default_factory=lambda: {
        p: PhaseStatus.PENDING for p in STRATEGIC_AUDIT_PHASE_SEQUENCE
    })
    phase_confidence: dict[str, float | None] = Field(default_factory=dict)
    phase_run_completed_at: dict[str, str] = Field(default_factory=dict)
    phase_failure_details: dict[str, PhaseFailureDiagnostic] = Field(default_factory=dict)
    re_entry_count: dict[str, int] = Field(default_factory=lambda: {
        p: 0 for p in ["classify", "hypotheses", "audit", "strategy", "monitor", "report"]
    })

    # Phase outputs
    classify: Optional[ClassifyOutput] = None
    hypotheses: Optional[list[Hypothesis]] = None
    gauntlet: Optional[GauntletOutput] = None
    sealed: bool = False
    seal_date: Optional[str] = None
    audit: Optional[AuditOutput] = None
    audit_raw: Optional[str] = None
    strategy: Optional[StrategyOutput] = None
    strategy_raw: Optional[str] = None
    monitor: Optional[MonitorOutput] = None
    sqi: Optional[SQIOutput] = None
    det_scores: Optional[DetScores] = None
    scope: Optional[TechnologyReadinessScopeOutput] = None
    scientific_inventory: Optional[TechnologyReadinessScientificInventoryOutput] = None
    trl_diagnosis: Optional[TechnologyReadinessTRLDiagnosisOutput] = None
    research_industry_alignment: Optional[TechnologyReadinessResearchIndustryAlignmentOutput] = None
    ip_protection_axis: Optional[TechnologyReadinessIPProtectionAxisOutput] = None
    next_level_recommendations: Optional[TechnologyReadinessNextLevelRecommendationsOutput] = None
    technical_validation_plan: Optional[TechnologyReadinessTechnicalValidationPlanOutput] = None
    industrial_transfer_plan: Optional[TechnologyReadinessIndustrialTransferPlanOutput] = None
    readiness_roadmap: Optional[TechnologyReadinessReadinessRoadmapOutput] = None
    executive_summary: Optional[TechnologyReadinessExecutiveSummaryOutput] = None

    # Phase 4: Monitor
    observations: dict[str, str] = Field(default_factory=dict)
    timer_logs: list[dict] = Field(default_factory=list)

    # Phase 5: Report
    report: Optional[str] = None
    report_output_language: Optional[str] = None
    report_output_mode: Optional[str] = None
    dq: DQScores = Field(default_factory=DQScores)

    # Meta-learning
    predictions: list[Prediction] = Field(default_factory=list)
    brier_score: Optional[float] = None

    # Re-entry tracking
    reentry_triggers_fired: list[dict] = Field(default_factory=list)

    # Summaries (compressed versions for downstream context)
    phase_summaries: dict[str, str] = Field(default_factory=dict)
    decision_objects: Optional[DecisionObjects] = None

    # ═══ v4.4 PILOT INTEGRITY ═══
    # The exact build that produced this run's evidence (mas/version.py).
    # Stamped once at first phase execution and preserved through export and
    # archive generation; never rewritten by a later environment. It is stored
    # because, unlike every other integrity value, it cannot be derived from
    # the rest of the state after the fact.
    build_provenance: dict[str, Any] = Field(default_factory=dict)
    # Decision ledger (mas/prediction_ledger.py): the verifiable predictions
    # derived at the last report finalization, the candidates rejected with
    # their reasons, operator warnings and persistence status. Deterministic
    # record for the operator; never read by a prompt builder.
    prediction_ledger: dict[str, Any] = Field(default_factory=dict)

    # ═══ v4.3 POLICY LAYER (deterministic enforcement) ═══
    # See mas/policy.py for the enforcement logic. These fields are
    # populated and read by the policy gate; the orchestrator does not
    # touch them directly except via policy.policy_gate().

    # EU AI Act risk classification per project. See compliance/eu-ai-act-classification.md
    # for the operator decision tree. Default is minimal_risk; the operator
    # MUST override at intake if the use case is in Annex III.
    risk_classification: str = "minimal_risk"  # minimal_risk | limited_risk | high_risk | prohibited
    risk_classification_rationale: str = ""
    risk_classification_set_by: str = ""

    # Budget caps and consumption tracking. Stored as dicts for Pydantic
    # compatibility; converted to policy.BudgetCaps / BudgetConsumed inside
    # policy.py functions.
    budget_caps: dict = Field(default_factory=lambda: {
        "max_total_tokens": 2_000_000,
        "max_total_cost_usd": 25.00,
        "max_wall_clock_seconds": 3600,
        "max_llm_calls": 100,
        "max_phase_reentries": 3,
        "max_consecutive_failures": 3,
    })
    budget_consumed: dict = Field(default_factory=lambda: {
        "total_tokens": 0,
        "total_cost_usd": 0.0,
        "wall_clock_started_at": None,
        "llm_call_count": 0,
        "phase_reentry_counts": {},
        "consecutive_failures": 0,
    })

    # Kill switch state. Operator-triggered via POST /projects/{id}/kill.
    # The orchestrator checks this before each phase and each LLM call.
    kill_switch_active: bool = False
    kill_switch_reason: str = ""
    kill_switch_triggered_by: str = ""
    kill_switch_triggered_at: Optional[float] = None

    # HITL approvals granted per action name. Operator grants via API.
    approvals_granted: dict[str, dict] = Field(default_factory=dict)

    # Per-phase circuit breaker state. CLOSED | DEGRADED | OPEN.
    phase_breakers: dict[str, dict] = Field(default_factory=dict)

    # Intake sanitization findings. Populated by security.sanitize_brief()
    # at first phase entry. Persisted for audit and compliance review.
    intake_sanitization_findings: Optional[dict] = None

    # Policy audit log — append-only. Every policy event lands here.
    # The operator and any compliance reviewer reads this to verify
    # the deterministic enforcement layer worked correctly.
    policy_audit_log: list[dict] = Field(default_factory=list)

    # Append-only prefix already observed by this working copy. Never serialized
    # into snapshots, reports or analysis fingerprints. None for offline inputs.
    _stored_policy_events: int | None = PrivateAttr(default=None)
    # Staged only until an atomic light-mode snapshot commit. Never prompt data.
    _pending_uploads: dict[str, bytes] = PrivateAttr(default_factory=dict)
    # Only full snapshot saves advance this revision. Operator-only changes
    # can still be reconciled into a working copy of the same revision.
    _edit_revision: int = PrivateAttr(default=0)
    _web_limit: int = PrivateAttr(default=0)
    # Sticky on a detached copy, including changes observed between attempts.
    _analysis_input_changed: bool = PrivateAttr(default=False)
    # Usage accrued since this worker's last durable checkpoint. Never
    # difference the project totals, which include concurrent settlements.
    _phase_usage: dict | None = PrivateAttr(default=None)
    # Local suffix only. An operator can reset failures during an attempt.
    _pending_failure_times: list[float] = PrivateAttr(default_factory=list)
    # Storage-only receipt, never part of the public state or generation hash.
    _pending_acceptance: dict | None = PrivateAttr(default=None)
    # Only the storage layer may attest that a stale report was previously
    # accepted for the same substantive inputs.
    _accepted_history: bool = PrivateAttr(default=False)

    @model_validator(mode="before")
    @classmethod
    def _validate_raw_completed_strategy_contract(cls, value):
        """Preserve raw key-presence evidence before Strategy defaults apply."""
        if not isinstance(value, dict):
            return value
        project_type = normalize_project_type(
            value.get("project_type", DEFAULT_PROJECT_TYPE)
        )
        if "strategy" not in get_workflow_phase_sequence(project_type):
            return value
        phase_status = value.get("phase_status")
        if not isinstance(phase_status, dict):
            return value
        if _coerce_phase_status(phase_status.get("strategy")) != PhaseStatus.COMPLETED:
            return value
        try:
            validate_strategy_payload(value.get("strategy"))
        except Exception:
            normalized = dict(value)
            normalized["strategy"] = None
            failures = dict(value.get("phase_failure_details") or {})
            failures["strategy"] = {
                "phase": "strategy",
                "category": PERSISTED_STRATEGY_CONTRACT_FAILURE_CATEGORY,
                "message": PERSISTED_STRATEGY_CONTRACT_FAILURE_MESSAGE,
            }
            normalized["phase_failure_details"] = failures
            return normalized
        return value

    @model_validator(mode="after")
    def _invalidate_failed_raw_completed_strategy(self):
        failure = self.phase_failure_details.get("strategy")
        if (
            failure is not None
            and failure.category == PERSISTED_STRATEGY_CONTRACT_FAILURE_CATEGORY
        ):
            invalidate_strategy_dependency_cone(
                self,
                strategy_status=PhaseStatus.FAILED,
                strategy_failure=failure,
            )
        return self

    @field_validator("project_type", mode="before")
    @classmethod
    def _coerce_project_type(cls, value):
        return normalize_project_type(value)

    @field_validator("output_language", mode="before")
    @classmethod
    def _coerce_output_language(cls, value):
        return normalize_output_language(DEFAULT_OUTPUT_LANGUAGE if value is None else value)

    @field_validator("report_mode", mode="before")
    @classmethod
    def _coerce_report_mode(cls, value):
        return normalize_report_mode(DEFAULT_REPORT_MODE if value is None else value)

    @field_validator("report_output_language", mode="before")
    @classmethod
    def _coerce_report_output_language(cls, value):
        if value in (None, ""):
            return None
        return normalize_output_language(value)

    @field_validator("report_output_mode", mode="before")
    @classmethod
    def _coerce_report_output_mode(cls, value):
        if value in (None, ""):
            return None
        return normalize_report_mode(value)

    def model_post_init(self, __context) -> None:
        sequence = get_workflow_phase_sequence(self.project_type)
        self.phase_status = {
            phase: _coerce_phase_status(self.phase_status.get(phase, PhaseStatus.PENDING))
            for phase in sequence
        }
        if self.current_phase not in sequence:
            self.current_phase = sequence[0]
        for phase in sequence:
            self.re_entry_count.setdefault(phase, 0)


def _coerce_phase_status(value) -> PhaseStatus:
    if isinstance(value, PhaseStatus):
        return value
    try:
        return PhaseStatus(value)
    except Exception:
        return PhaseStatus.PENDING
