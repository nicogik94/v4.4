"""Controlled retrieval eligibility for the knowledge layer.

This module computes backend-authoritative retrieval eligibility and a
structured projection for later reasoning preparation. It does not modify
orchestration semantics and does not expose raw prompt dumps.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime
import hashlib
import json

from pydantic import BaseModel, Field

from state import KnowledgeItemStatus, ProjectState

from .freshness import evaluate_source_status, refresh_knowledge_items
from .projection import ProjectedKnowledgeItem, project_knowledge_item
from .registry import get_freshness_policy, get_source_entry


PHASE_SEQUENCE = (
    "classify",
    "hypotheses",
    "gauntlet",
    "audit",
    "strategy",
    "sqi",
    "monitor",
    "report",
)
PROMPT_FACING_RETRIEVAL_PHASES = ("audit", "strategy", "report")


class DocumentCoverageError(ValueError):
    """Document context is incomplete; do not run a document audit on excerpts."""


TRUST_TIER_RANK = {
    "untrusted": 0,
    "external_unknown": 1,
    "low": 1,
    "partner": 2,
    "operator_curated": 3,
    "analyst_verified": 4,
    "official": 5,
}

DEFAULT_ALLOWED_SENSITIVITIES = ["public", "internal"]
DEFAULT_ALLOWED_SOURCE_KINDS = ["offline_fixture", "uploaded_file"]
DEFAULT_ALLOWED_CONNECTORS = ["offline_fixture", "pdf", "docx", "txt", "md", "csv", "xlsx"]
DEFAULT_ALLOWED_TEXT_FIELDS = ["title", "summary"]
DEFAULT_ALLOWED_STRUCTURED_KEYS = [
    "region",
    "country",
    "market",
    "topic",
    "category",
    "metric",
    "value",
    "unit",
    "status",
    "score",
    "confidence",
    "trend",
    "date",
    "window",
]


class PromptExposurePolicy(BaseModel):
    allowed_text_fields: list[str] = Field(default_factory=lambda: list(DEFAULT_ALLOWED_TEXT_FIELDS))
    allowed_structured_keys: list[str] = Field(default_factory=lambda: list(DEFAULT_ALLOWED_STRUCTURED_KEYS))
    max_items: int = 5
    max_title_chars: int = 180
    max_summary_chars: int = 420
    max_fact_value_chars: int = 120
    max_facts_per_item: int = 6
    max_document_items: int = 160
    max_document_context_chars: int = 160_000
    note: str = "Whitelisted projection only; no raw payload dumps."


class PhaseRetrievalPolicy(BaseModel):
    phase: str
    min_trust_tier: str = "operator_curated"
    allowed_sensitivities: list[str] = Field(default_factory=lambda: list(DEFAULT_ALLOWED_SENSITIVITIES))
    allowed_source_kinds: list[str] = Field(default_factory=lambda: list(DEFAULT_ALLOWED_SOURCE_KINDS))
    allowed_connector_types: list[str] = Field(default_factory=lambda: list(DEFAULT_ALLOWED_CONNECTORS))
    freshness_required: list[str] = Field(default_factory=lambda: [KnowledgeItemStatus.FRESH.value])
    prompt_exposure: PromptExposurePolicy = Field(default_factory=PromptExposurePolicy)
    note: str = "Eligibility is backend-derived and phase-specific."


class RetrievalBlockedItem(BaseModel):
    item_id: str
    source_id: str
    source_name: str = ""
    title: str = ""
    freshness_status: str = ""
    trust_tier: str = ""
    sensitivity: str = ""
    source_status: str = ""
    blocked_reasons: list[str] = Field(default_factory=list)


class RetrievalEligibleItem(BaseModel):
    item_id: str
    source_id: str
    source_name: str = ""
    title: str = ""
    freshness_status: str = ""
    trust_tier: str = ""
    sensitivity: str = ""
    source_status: str = ""
    projection: ProjectedKnowledgeItem


class PhaseRetrievalSummary(BaseModel):
    phase: str
    eligible_count: int = 0
    blocked_count: int = 0
    total_items: int = 0
    min_trust_tier: str = ""
    allowed_sensitivities: list[str] = Field(default_factory=list)
    message: str = ""


class ProjectKnowledgeRetrievalSummary(BaseModel):
    project_id: str
    eligibility_source: str = "backend_derived"
    total_items: int = 0
    total_eligible_count: int = 0
    total_blocked_count: int = 0
    phases: list[PhaseRetrievalSummary] = Field(default_factory=list)
    overview: str = ""


class PhaseKnowledgeRetrievalView(BaseModel):
    project_id: str
    phase: str
    eligibility_source: str = "backend_derived"
    policy: PhaseRetrievalPolicy
    eligible_items: list[RetrievalEligibleItem] = Field(default_factory=list)
    blocked_items: list[RetrievalBlockedItem] = Field(default_factory=list)
    document_coverage_errors: list[str] = Field(default_factory=list)
    overview: str = ""


class RetrievalUsedItemSummary(BaseModel):
    item_id: str = ""
    source_id: str = ""
    source_name: str = ""
    title: str = ""
    observed_at: str = ""
    trust_tier: str = ""
    sensitivity: str = ""
    fact_keys: list[str] = Field(default_factory=list)


class RetrievalPhaseImpactSummary(BaseModel):
    phase: str
    retrieval_used: bool = False
    eligible_count: int = 0
    blocked_count: int = 0
    used_item_count: int = 0
    used_items: list[RetrievalUsedItemSummary] = Field(default_factory=list)
    blocked_reason_summary: list[str] = Field(default_factory=list)
    overview: str = ""


PHASE_RETRIEVAL_POLICIES: dict[str, PhaseRetrievalPolicy] = {
    "classify": PhaseRetrievalPolicy(
        phase="classify",
        min_trust_tier="operator_curated",
        prompt_exposure=PromptExposurePolicy(max_items=4),
    ),
    "hypotheses": PhaseRetrievalPolicy(
        phase="hypotheses",
        min_trust_tier="operator_curated",
        prompt_exposure=PromptExposurePolicy(max_items=4),
    ),
    "gauntlet": PhaseRetrievalPolicy(
        phase="gauntlet",
        min_trust_tier="operator_curated",
        prompt_exposure=PromptExposurePolicy(max_items=5),
    ),
    "audit": PhaseRetrievalPolicy(
        phase="audit",
        min_trust_tier="operator_curated",
        prompt_exposure=PromptExposurePolicy(max_items=6),
    ),
    "strategy": PhaseRetrievalPolicy(
        phase="strategy",
        min_trust_tier="operator_curated",
        prompt_exposure=PromptExposurePolicy(max_items=6),
    ),
    "sqi": PhaseRetrievalPolicy(
        phase="sqi",
        min_trust_tier="operator_curated",
        prompt_exposure=PromptExposurePolicy(max_items=4),
    ),
    "monitor": PhaseRetrievalPolicy(
        phase="monitor",
        min_trust_tier="operator_curated",
        prompt_exposure=PromptExposurePolicy(max_items=8),
    ),
    "report": PhaseRetrievalPolicy(
        phase="report",
        min_trust_tier="operator_curated",
        prompt_exposure=PromptExposurePolicy(max_items=8),
    ),
}


def get_retrieval_policy(phase: str) -> PhaseRetrievalPolicy:
    normalized = (phase or "").strip().lower()
    if normalized not in PHASE_RETRIEVAL_POLICIES:
        raise KeyError(normalized)
    return PHASE_RETRIEVAL_POLICIES[normalized].model_copy(deep=True)


def build_project_retrieval_summary(
    state: ProjectState,
    *,
    now: datetime | None = None,
) -> ProjectKnowledgeRetrievalSummary:
    phase_summaries: list[PhaseRetrievalSummary] = []
    total_eligible = 0
    total_blocked = 0
    total_items = len((state.knowledge_layer.items if state.knowledge_layer else []) or [])
    for phase in PHASE_SEQUENCE:
        view = evaluate_phase_retrieval(state, phase, now=now)
        phase_summaries.append(
            PhaseRetrievalSummary(
                phase=phase,
                eligible_count=len(view.eligible_items),
                blocked_count=len(view.blocked_items),
                total_items=len(view.eligible_items) + len(view.blocked_items),
                min_trust_tier=view.policy.min_trust_tier,
                allowed_sensitivities=list(view.policy.allowed_sensitivities),
                message=view.overview,
            )
        )
        total_eligible += len(view.eligible_items)
        total_blocked += len(view.blocked_items)

    overview = (
        f"{total_eligible} eligible projection(s) and {total_blocked} blocked item-phase evaluations "
        f"across {len(phase_summaries)} phases. Eligibility is backend-derived, whitelist-based, and does not trigger reruns."
    )
    return ProjectKnowledgeRetrievalSummary(
        project_id=state.project_id,
        total_items=total_items,
        total_eligible_count=total_eligible,
        total_blocked_count=total_blocked,
        phases=phase_summaries,
        overview=overview,
    )


def evaluate_phase_retrieval(
    state: ProjectState,
    phase: str,
    *,
    now: datetime | None = None,
) -> PhaseKnowledgeRetrievalView:
    policy = get_retrieval_policy(phase)
    now = now or datetime.now()
    refresh_knowledge_items(state, now=now)

    ranked_eligible: list[tuple[tuple[str, str], RetrievalEligibleItem]] = []
    blocked: list[RetrievalBlockedItem] = []
    document_order: dict[str, tuple[str, str, int]] = {}
    document_lengths: dict[str, int] = {}
    document_indices: dict[str, list[int]] = {}
    coverage_errors: list[str] = []
    for item in (state.knowledge_layer.items if state.knowledge_layer else []) or []:
        source = get_source_entry(state, item.source_id)
        document_context = (
            policy.phase in PROMPT_FACING_RETRIEVAL_PHASES
            and source is not None
            and source.source_kind == "uploaded_file"
            and (item.structured_payload or {}).get("category") == "uploaded_document"
        )
        source_status = evaluate_source_status(state, item.source_id, now=now)
        blocked_reasons = _blocked_reasons(state, item, source_status, source, policy)
        if document_context:
            index = item.structured_payload.get("chunk_index")
            if type(index) is not int or index < 1 or not item.summary.strip():
                blocked_reasons.append("invalid_document_chunk")
            else:
                document_indices.setdefault(item.source_id, []).append(index)
        projection = None
        if not blocked_reasons and source is not None:
            projection = project_knowledge_item(
                item,
                source,
                allowed_text_fields=policy.prompt_exposure.allowed_text_fields,
                allowed_structured_keys=policy.prompt_exposure.allowed_structured_keys,
                max_title_chars=policy.prompt_exposure.max_title_chars,
                max_summary_chars=(
                    policy.prompt_exposure.max_document_context_chars
                    if document_context else policy.prompt_exposure.max_summary_chars
                ),
                max_fact_value_chars=policy.prompt_exposure.max_fact_value_chars,
                max_facts=policy.prompt_exposure.max_facts_per_item,
            )
            if projection is None:
                blocked_reasons.append("prompt_exposure_policy_filtered_all_fields")

        if blocked_reasons or projection is None:
            if document_context and source.enabled:
                coverage_errors.append(f"{source.name}: document context is blocked ({', '.join(blocked_reasons)}).")
            blocked.append(
                RetrievalBlockedItem(
                    item_id=item.item_id,
                    source_id=item.source_id,
                    source_name=source.name if source else "",
                    title=item.title,
                    freshness_status=_status_value(item.freshness_status),
                    trust_tier=item.trust_tier,
                    sensitivity=item.sensitivity,
                    source_status=source_status,
                    blocked_reasons=blocked_reasons or ["projection_unavailable"],
                )
            )
            continue

        if document_context:
            payload = item.structured_payload or {}
            document_lengths[item.item_id] = len(item.summary.strip())
            if projection.summary != item.summary.strip():
                coverage_errors.append(f"{source.name}: document text was clipped or excluded by the prompt policy.")
            if payload.get("extraction_version") != "complete-document-v1":
                coverage_errors.append(
                    f"{source.name}: the earlier extraction may omit tables or the document tail. "
                    f"Disable the old source ({source.source_id}) and re-upload the original document "
                    "before running analysis."
                )
            document_order[item.item_id] = (
                source.name.casefold(), source.last_checksum_sha256,
                int(payload.get("chunk_index") or 0),
            )
        ranked_eligible.append(
            (
                _retrieval_ordering_key(item, projection),
                RetrievalEligibleItem(
                    item_id=item.item_id,
                    source_id=item.source_id,
                    source_name=source.name if source else "",
                    title=item.title,
                    freshness_status=_status_value(item.freshness_status),
                    trust_tier=item.trust_tier,
                    sensitivity=item.sensitivity,
                    source_status=source_status,
                    projection=projection,
                ),
            )
        )

    # Include documents whose last remaining chunk disappeared from stored state.
    if policy.phase in PROMPT_FACING_RETRIEVAL_PHASES and state.knowledge_layer:
        for manifest in state.knowledge_layer.uploaded_files:
            if manifest.parser_kind not in {"pdf", "docx", "md", "txt"}:
                continue
            source = get_source_entry(state, manifest.source_id)
            if source is not None and not source.enabled:
                continue
            indices = document_indices.get(manifest.source_id, [])
            expected = manifest.parse_summary.chunk_count
            if not indices or len(indices) != expected or sorted(indices) != list(range(1, expected + 1)):
                coverage_errors.append(
                    f"{manifest.filename}: document chunks are missing or duplicated. "
                    f"Disable the old source ({manifest.source_id}) and re-upload the original document "
                    "before running analysis."
                )

    ranked_eligible.sort(key=lambda entry: entry[0], reverse=True)
    eligible = [record for _, record in ranked_eligible]
    blocked.sort(key=lambda record: (record.source_id, record.item_id))

    documents = sorted(
        (record for record in eligible if record.item_id in document_order),
        key=lambda record: document_order[record.item_id],
    )
    other_items = [record for record in eligible if record.item_id not in document_order]
    document_chars = sum(document_lengths[record.item_id] for record in documents)
    if (
        len(documents) > policy.prompt_exposure.max_document_items
        or document_chars > policy.prompt_exposure.max_document_context_chars
    ):
        coverage_errors.append(
            f"Complete document context needs {len(documents)} chunks / {document_chars:,} characters; "
            f"the limit is {policy.prompt_exposure.max_document_items} chunks / "
            f"{policy.prompt_exposure.max_document_context_chars:,} characters. "
            "Split this review into smaller projects; partial document analysis was not allowed."
        )
        documents = []
    limited_eligible = documents + other_items[: policy.prompt_exposure.max_items]
    coverage_errors = list(dict.fromkeys(coverage_errors))
    overview = (
        f"{len(limited_eligible)} eligible item(s), {len(blocked)} blocked item(s). "
        f"Only fresh, allowed, whitelisted projections are eligible for {policy.phase}."
    )
    if coverage_errors:
        overview += " Document analysis blocked: " + " ".join(coverage_errors)
    return PhaseKnowledgeRetrievalView(
        project_id=state.project_id,
        phase=policy.phase,
        policy=policy,
        eligible_items=limited_eligible,
        blocked_items=blocked,
        document_coverage_errors=coverage_errors,
        overview=overview,
    )


def build_phase_retrieval_impact(
    state: ProjectState,
    phase: str,
    *,
    now: datetime | None = None,
) -> RetrievalPhaseImpactSummary:
    normalized_phase = (phase or "").strip().lower()
    view = evaluate_phase_retrieval(state, normalized_phase, now=now)
    used_items = used_items_for_phase(state, normalized_phase)
    blocked_summary = _blocked_reason_summary(view.blocked_items)
    overview = (
        f"{normalized_phase.title()} retrieval {'used' if used_items else 'not used'}; "
        f"eligible now={len(view.eligible_items)}, blocked now={len(view.blocked_items)}."
    )
    if blocked_summary:
        overview += f" Top blocked reasons: {'; '.join(blocked_summary[:3])}."
    return RetrievalPhaseImpactSummary(
        phase=normalized_phase,
        retrieval_used=bool(used_items),
        eligible_count=len(view.eligible_items),
        blocked_count=len(view.blocked_items),
        used_item_count=len(used_items),
        used_items=used_items,
        blocked_reason_summary=blocked_summary,
        overview=overview,
    )


def build_prompt_facing_retrieval_impact(
    state: ProjectState,
    *,
    now: datetime | None = None,
) -> list[RetrievalPhaseImpactSummary]:
    return [
        build_phase_retrieval_impact(state, phase, now=now)
        for phase in PROMPT_FACING_RETRIEVAL_PHASES
    ]


def _blocked_reasons(
    state: ProjectState,
    item,
    source_status: str,
    source,
    policy: PhaseRetrievalPolicy,
) -> list[str]:
    reasons: list[str] = []
    if source is None:
        return ["source_missing"]
    if not source.enabled:
        reasons.append("source_disabled")
    if source.source_kind not in policy.allowed_source_kinds:
        reasons.append("source_kind_disallowed")
    if source.connector_type not in policy.allowed_connector_types:
        reasons.append("connector_type_disallowed")
    if source.access_mode not in {"manual", "manual_upload"}:
        reasons.append("access_mode_disallowed")
    if source_status != "current":
        reasons.append(f"source_status_{source_status}")

    item_status = _status_value(item.freshness_status)
    if item_status not in policy.freshness_required:
        reasons.append(f"freshness_{item_status}")
    allowed_sensitivities = {value.lower() for value in policy.allowed_sensitivities}
    if any((entry.sensitivity or "").lower() not in allowed_sensitivities for entry in (source, item)):
        reasons.append("sensitivity_disallowed")
    if _trust_rank(item.trust_tier) < _trust_rank(policy.min_trust_tier):
        reasons.append("trust_tier_below_minimum")

    freshness_policy = get_freshness_policy(state, source.freshness_policy_id)
    if freshness_policy.manual_review_required:
        reasons.append("manual_review_required")

    return reasons


def _retrieval_ordering_key(item, projection: ProjectedKnowledgeItem) -> tuple[str, str]:
    """Internal, project-independent ranking key for eligible retrieval items.

    Recency stays the primary key. The tie-break is the item's own content
    identity instead of ``item_id``: upload/file/source/item identifiers embed
    the project UUID plus time and random material, so two projects holding the
    same knowledge bytes ranked them differently and received different
    prompt-facing subsets once ``max_items`` truncated the list.

    This key is internal to ordering. It is not exposed in any schema.
    """
    return (projection.observed_at, _semantic_identity(item))


def _semantic_identity(item) -> str:
    """Return the stable content identity used to break recency ties.

    ``checksum_sha256`` is the existing semantic identity on every ingest path:
    document chunks hash ``upload_checksum:chunk_index:chunk_text``, table
    chunks hash ``upload_checksum:row_offset:rows``, and offline-fixture items
    hash their canonical payload. None of those derive from the project UUID,
    file id, source id, item id, or random material.

    ``checksum_sha256`` defaults to an empty string, so checksum-less items are
    valid state. They fall back to a digest of their own prompt-safe content,
    never to a project-local opaque identifier and never to a timestamp:
    ``observed_at`` is already the primary ordering component, and hashing it
    here would let equivalent content rank differently across instances.
    """
    checksum = str(getattr(item, "checksum_sha256", "") or "").strip().lower()
    if checksum:
        return checksum
    return _semantic_content_digest(item)


def _semantic_content_digest(item) -> str:
    canonical = json.dumps(
        {
            "title": str(getattr(item, "title", "") or ""),
            "summary": str(getattr(item, "summary", "") or ""),
            "structured_payload": getattr(item, "structured_payload", None) or {},
        },
        sort_keys=True,
        ensure_ascii=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _trust_rank(value: str) -> int:
    return TRUST_TIER_RANK.get((value or "").strip().lower(), 0)


def _status_value(value) -> str:
    return value.value if hasattr(value, "value") else str(value)


def used_items_for_phase(state: ProjectState, phase: str) -> list[RetrievalUsedItemSummary]:
    """Return actual phase usage, including legacy runs without attestations."""
    normalized_phase = (phase or "").strip().lower()
    # An empty rerun emits no usage event. An older event would overstate its inputs.
    knowledge = state.analysis_input_attestations.get(normalized_phase, {}).get("knowledge") or {}
    if knowledge.get("status") in {"empty", "unavailable"}:
        return []
    for event in reversed(state.policy_audit_log or []):
        event_type = event.get("event_type")
        if event_type not in {"knowledge_retrieval_used", "knowledge_retrieval_blocked"}:
            continue
        details = event.get("details", {}) or {}
        if str(details.get("phase") or event.get("phase") or "").strip().lower() != normalized_phase:
            continue
        if event_type == "knowledge_retrieval_blocked":
            return []
        items = details.get("used_items", []) or []
        used: list[RetrievalUsedItemSummary] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            used.append(
                RetrievalUsedItemSummary(
                    item_id=str(item.get("item_id") or ""),
                    source_id=str(item.get("source_id") or ""),
                    source_name=str(item.get("source_name") or ""),
                    title=str(item.get("title") or ""),
                    observed_at=str(item.get("observed_at") or ""),
                    trust_tier=str(item.get("trust_tier") or ""),
                    sensitivity=str(item.get("sensitivity") or ""),
                    fact_keys=[str(value) for value in (item.get("fact_keys") or []) if str(value).strip()],
                )
            )
        return used
    return []


def _blocked_reason_summary(blocked_items: list[RetrievalBlockedItem]) -> list[str]:
    counter: Counter[str] = Counter()
    for item in blocked_items:
        for reason in item.blocked_reasons or []:
            counter[_humanize_blocked_reason(reason)] += 1
    ranked = sorted(counter.items(), key=lambda item: (-item[1], item[0]))
    return [f"{reason} x{count}" for reason, count in ranked[:5]]


def _humanize_blocked_reason(reason: str) -> str:
    text = str(reason or "").strip().lower()
    if not text:
        return "unknown"
    if text.startswith("freshness_"):
        return "freshness " + text.replace("freshness_", "", 1)
    if text.startswith("source_status_"):
        return "source status " + text.replace("source_status_", "", 1)
    return text.replace("_", " ")
