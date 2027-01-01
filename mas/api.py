"""
v4 Multi-Agent System — REST API (v4.4)
Endpoints: create project, run workflow, get status, run single phase, get phase output.

store.py provides PostgreSQL, lightweight SQLite and transient test backends.
"""
import asyncio
import hashlib
import math
import json
import re
import secrets
import time
import uuid
import logging
from datetime import datetime
from pathlib import Path
from contextlib import asynccontextmanager
from functools import wraps
from typing import Any

from fastapi import BackgroundTasks, Body, Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field, ValidationError, model_validator

from cdp.citation_resolvability import (
    CitationResolution,
    LoadBearingReviewFinding,
    build_defense_pass_result,
)
from cdp.review_caveats import (
    ANTI_OVERCLAIMING_LABELS,
    CDP_REVIEW_CAVEATS,
    RESOLVER_STATUS_DESCRIPTIONS,
    RESOLVER_STATUSES,
)
from clarifications import (
    ClarificationAnswer,
    ClarificationCycle,
    ClarificationStatus,
    build_clarification_summary,
    generate_clarification_cycle,
    latest_clarification_cycle,
    mark_clarification_unavailable,
    open_clarification_questions,
    record_clarification_answer,
    same_gap_set,
    supersede_open_questions,
)
from connectors import CONNECTOR_REGISTRY
from delivery_readiness import DeliveryReviewReadiness, build_delivery_review_readiness
from explainability import (
    ExplainabilityReport,
    PhaseTraceSummary,
    ProjectTrace,
    build_explainability_report,
    build_phase_trace,
    build_project_trace,
)
from knowledge import (
    UploadStorageError,
    delete_project_uploads,
    PhaseKnowledgeRetrievalView,
    ProjectKnowledgeRetrievalSummary,
    build_project_retrieval_summary,
    describe_uploaded_file,
    delete_uploaded_file,
    ensure_knowledge_layer,
    evaluate_phase_retrieval,
    get_uploaded_file_manifest,
    ingest_uploaded_file,
    list_uploaded_files,
    list_jobs as list_knowledge_jobs,
    list_sources as list_knowledge_sources,
    sync_multiple_sources,
    sync_offline_source,
    upsert_source_entry,
)
from knowledge.evidence_snapshot.capture import DeletionBlockedError
from knowledge.file_parsers import UploadParseError
from knowledge.freshness import build_knowledge_health
from overview import OperatorOverviewSummary, build_operator_overview
from scenarios import (
    ProjectScenarioShadowView,
    ScenarioPhaseShadowView,
    build_phase_shadow_view,
    build_project_shadow_view,
)
from state import (
    ProjectState, PhaseStatus, DecisionComparison,
    ClassifyOutput, Hypothesis, GauntletOutput,
    AuditOutput, MonitorOutput, SQIOutput,
    normalize_output_language, normalize_report_mode,
    validate_strategy_payload,
    validate_technology_readiness_output,
    KnowledgeLayerState, SourceRegistryEntry,
)
from decision_objects import ensure_decision_objects
from extensions.connectors import (
    CSVColumnMapping as CSVColumnMappingSpec,
    ConnectorImportRequest,
)
from ingestion_contract import IngestionContractError, normalize_project_ingestion
from ingestion import merge_imported_records
from orchestrator import (
    invalidate_strategy_replacement,
    is_workflow_complete,
    run_phase_node,
    run_workflow_sequence,
)
from provider_telemetry import ENTRY_POINT_API_MANUAL_PHASE, ENTRY_POINT_API_WORKFLOW_RUN, telemetry_scope
from runtime import run_state as workflow_run_state
from runtime import work_queue as workflow_queue
from runtime.preflight import build_runtime_preflight
from tools.scoring import (
    check_gate, record_gate_confidence, compute_det_scores, invalidate_downstream, summarize_phase_output,
)
from workspace import QueueItem, WorkspaceSummary, build_queue_item, build_workspace_summary
from config import APP_VERSION, OPERATOR_AUTH_HEADER, get_operator_auth_config
import decision_integrity
from decision_quality import dq_export_projection
from decision_brief import build_decision_brief, decision_report
import ledger_scheduler
import prediction_ledger
import report_freshness
from version import get_git_sha
import store
import state_coherence
from workflow_templates import (
    TECHNOLOGY_READINESS_PHASE_SEQUENCE,
    all_editable_phases,
    get_workflow_phase_sequence,
    list_workflow_templates,
)
import observability
from automation_roi_api import router as automation_roi_router

logger = logging.getLogger("v4-api")

running: set[str] = set()
auto_refresh_jobs: set[str] = set()
REQUEST_ID_HEADER = "X-Request-ID"
_SAFE_REQUEST_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("🚀 v4 Multi-Agent Workflow API starting")
    if observability.enabled():
        logger.info("📊 Langfuse tracing: ON")
    async with store.light_session():
        await store._get_pool()  # warm pool
        # Daily decision-ledger run (expire overdue predictions, refresh priors).
        # None unless MAS_LEDGER_DAILY_JOB_ENABLED and DATABASE_URL are set.
        ledger_task = ledger_scheduler.start()
        yield
        # Wait for the task to end, and release its advisory lock, before the
        # pool it uses is closed.
        await ledger_scheduler.stop(ledger_task)
        await store.close()
        observability.flush()
        logger.info("🛑 Shutting down")


app = FastAPI(
    title="v4 Universal Project Workflow",
    description="Multi-agent decision engine with 30 frameworks",
    version=APP_VERSION,
    lifespan=lifespan,
)

# Light mode is one private, same-origin browser session. Other deployments
# retain their dashboard support, including opening the dashboard as a file.
if not store.light_home():
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )


def _light_server(request: Request):
    server = getattr(request.app.state, "light", None)
    if not store.light_home() or server is None:
        raise HTTPException(404)
    return server


def _local_request(request: Request) -> bool:
    server = getattr(request.app.state, "light", None)
    if server is None or request.scope.get("scheme") != "http":
        return False
    origin = server.origin
    if not re.fullmatch(r"http://127\.0\.0\.1:\d{1,5}", origin):
        return False
    if request.headers.getlist("host") != [origin.removeprefix("http://")]:
        return False
    if any(site not in {"none", "same-origin"} for site in request.headers.getlist("sec-fetch-site")):
        return False
    origins = request.headers.getlist("origin")
    return origins == [origin] or (not origins and request.method in {"GET", "HEAD"})


def _protect_light(response: Response, request: Request):
    for name in tuple(response.headers):
        if name.lower().startswith("access-control-"):
            del response.headers[name]
    if "origin" in request.headers:
        response.headers["Access-Control-Allow-Origin"] = request.app.state.light.origin
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
        "frame-src 'none'; base-uri 'none'; form-action 'self'; object-src 'none'; "
        "img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
        + ("script-src 'self' 'unsafe-inline'" if request.url.path == "/advanced" else "script-src 'self'")
    )


def _light_asset(request, filename):
    _light_server(request)
    return FileResponse(Path(__file__).resolve().parents[1] / "dashboards" / filename)


@app.get("/", include_in_schema=False)
async def light_screen(request: Request):
    return _light_asset(request, "light.html")


@app.get("/advanced", include_in_schema=False)
async def advanced_screen(request: Request):
    return _light_asset(request, "index.html")


@app.get("/light.js", include_in_schema=False)
async def light_script(request: Request):
    return _light_asset(request, "light.js")


@app.get("/light.css", include_in_schema=False)
async def light_style(request: Request):
    return _light_asset(request, "light.css")


@app.get("/light/status", include_in_schema=False)
async def light_status(request: Request):
    import llm_client

    server = _light_server(request)
    return {"configured": bool(llm_client.ANTHROPIC_API_KEY), "alternate": server.alternate}


@app.post("/light/key", include_in_schema=False)
async def light_key(request: Request):
    import llm_client

    server = _light_server(request)
    # Never bind a credential to a validation model or return the input on error.
    if request.headers.get("content-type", "").split(";")[0] != "text/plain":
        raise HTTPException(415)
    value = bytearray()
    async for chunk in request.stream():
        if len(value) + len(chunk) > 512:
            raise HTTPException(413, "Revisa la longitud de la clave y vuelve a pegarla.")
        value.extend(chunk)
    if not re.fullmatch(rb"[!-~]{12,512}", value):
        raise HTTPException(400, "Pega la clave completa de Anthropic sin espacios.")
    key = value.decode("ascii")
    if running:
        raise HTTPException(409, "Espera a que termine el análisis para cambiar la clave.")
    try:
        server.vault.write(key)
    except OSError:
        raise HTTPException(503, "Comprueba el acceso al Administrador de credenciales de Windows.") from None
    server.reviews = {}
    llm_client.ANTHROPIC_API_KEY = key
    llm_client.reset_provider_clients()
    return {"configured": True}


@app.post("/light/close", include_in_schema=False)
async def light_close(request: Request):
    server = _light_server(request)
    if running or (await workflow_run_state.get_run_state_posture())["active_run_count"]:
        raise HTTPException(409, "Hay un análisis en curso. Espera a que termine antes de cerrar V4.")
    server.should_exit = True
    return {"closing": True}


_SENSITIVE_DECISION = re.compile(
    r"\b(?:emple\w+|contrataci[oó]n|contratar|candidat\w+|despid\w*|reclut\w*|personal|"
    r"laboral\w*|salari\w+|trabajador\w*|curr[ií]cul\w*|ascens\w*|cr[eé]dit\w*|pr[eé]stamo\w*|"
    r"hipotec\w+|solvencia|financiamiento|seguro\w*|asegur\w+|p[oó]liza\w*|educa\w+|"
    r"escolar\w*|escuela\w*|alumn\w*|estudiant\w*|beca\w*|universi\w*|admisi[oó]n|"
    r"docent\w*|calificacion\w*|employment|hiring|job|loan\w*|insurance|student\w*|school\w*)\b",
    re.IGNORECASE,
)


def _light_problem(state: ProjectState, phase: str, last_run) -> str:
    if last_run and last_run["error_summary"] == "Interrupted by shutdown":
        return ("El equipo se apagó o V4 se cerró durante el análisis. Conservamos lo terminado. "
                "Revisa el presupuesto y reanuda desde donde se interrumpió.")
    detail = state.phase_failure_details.get(phase)
    category = detail.category if detail else ""
    for event in reversed(state.policy_audit_log):
        info = event.get("details", {})
        if info.get("phase") != phase:
            continue
        if event.get("event_type") == "policy_gate_blocked":
            category = info.get("category", category)
            break
        if event.get("event_type") == "llm_route":
            for key in ("failed_error_type", "error_type"):
                if info.get(key) in {"auth_error", "quota_exceeded", "timeout", "connection_error",
                                     "rate_limited", "budget", "policy_budget"}:
                    category = info[key]
                    break
            break
    messages = {
        "auth_error": "Anthropic rechazó la clave. Abre «Clave de Claude», revisa la clave de la API y reanuda.",
        "quota_exceeded": "Anthropic indica que no hay saldo o cuota disponible. Comprueba tu cuenta antes de reanudar.",
        "rate_limited": "Anthropic ha limitado las solicitudes. Espera unos minutos y reanuda.",
        "timeout": "Anthropic tardó demasiado en responder. Revisa tu conexión y reanuda.",
        "connection_error": "No se pudo conectar con Anthropic. Comprueba tu acceso a Internet y reanuda.",
        "document_coverage_incomplete": "Revisa los archivos en Documentos. Divide el material en proyectos más pequeños.",
        "policy_blocked": "Comprueba el tope de gasto y los límites del proyecto antes de reanudar.",
        "budget": "El siguiente envío puede superar el tope. Revisa el presupuesto antes de reanudar.",
    }
    if "budget" in category:
        category = "budget"
    return messages.get(category, "El análisis se interrumpió. Revisa los datos y reanuda desde el último avance guardado.")


def _light_result(state: ProjectState) -> dict:
    return build_decision_brief(state) or {}


def _light_inputs(state, phases):
    from clarifications import current_authoritative_answers
    from knowledge.retrieval import evaluate_phase_retrieval

    answers = [
        {"question": answer.question_id, "text": answer.answer_text}
        for answer in current_authoritative_answers(state)
    ]
    unreadable = [
        file.filename for file in list_uploaded_files(state)
        if file.parse_summary.read_issues.get("missing_pages")
    ]
    if unreadable:
        return answers, [], (
            "Hay páginas sin texto en " + ", ".join(unreadable) +
            ". Vuelve a Documentos. Sustituye el PDF por una copia con texto reconocible o quítalo para continuar."
        )
    sources, seen = {}, set()
    for phase in phases:
        if phase not in {"audit", "strategy", "report"}:
            continue
        view = evaluate_phase_retrieval(state, phase)
        if view.document_coverage_errors:
            if any(error.startswith("Complete document context needs") for error in view.document_coverage_errors):
                return answers, [], (
                    "El conjunto de documentos supera el límite de 160,000 caracteres o 160 bloques de texto. "
                    "Quita algún archivo en Documentos y divide la revisión en varias decisiones. "
                    "No se enviará una versión recortada."
                )
            return answers, [], (
                "No se puede incluir todo el texto. Revisa los documentos y vuelve a adjuntar los originales."
            )
        for item in view.eligible_items:
            if item.item_id in seen:
                continue
            seen.add(item.item_id)
            projection = item.projection
            entry = sources.setdefault(item.source_id, {"name": item.source_name, "parts": []})
            entry["parts"].append("\n".join(filter(None, [
                projection.title, projection.summary, *(f"{fact.key} = {fact.value}" for fact in projection.facts)
            ])))
    return answers, list(sources.values()), ""


def _light_estimate(state, remaining, answers, sources):
    """Illustrative estimate only. The existing per-attempt gate caps every actual request."""
    from config import MODEL_ROUTING
    from llm_client import estimate_cost

    chars = len(state.brief) + len(state.data) + sum(len(a["text"]) for a in answers)
    extra = sum(len(text) for doc in sources for text in doc["parts"])
    total = 0.0
    for phase in remaining:
        config = MODEL_ROUTING[phase]
        count = chars + (extra if phase in {"audit", "strategy", "report"} else 0)
        count += len(decision_integrity.comparison_prompt(state, phase))
        # One request per unfinished step, 2k framing tokens plus a context
        # allowance, three characters per input token and half the output limit.
        total += estimate_cost(config.model, 2_000 + (count + 2) // 3, config.max_tokens // 2)
    return round(total, 4)


def _web_offer(state, remaining, estimate):
    """A public project permits a choice. Only the single-use review can authorize it."""
    import llm_client

    if state.confidential or state.web_review or "audit" not in remaining or not state.brief.strip():
        return None
    used, caps = state.budget_consumed, state.budget_caps
    available = caps["max_total_cost_usd"] - used["total_cost_usd"] - used.get("light_reserve_usd", 0)
    for limit in range(10, 0, -1):
        tokens, cost = llm_client.web_ceiling(limit)
        if tokens + used["total_tokens"] <= caps["max_total_tokens"] and cost + estimate <= available:
            return dict(limit=limit, reserve=cost, question=state.brief, instructions=llm_client.WEB_INSTRUCTIONS)
    return None


def _light_signature(state):
    # Hash the committed snapshot (including controls and upload checksums),
    # not a freshly derived view with volatile timestamps.
    with store.light_db() as db:
        raw = db.execute("SELECT snapshot FROM projects WHERE id=?", (state.project_id,)).fetchone()
    if not raw:
        raise HTTPException(404)
    return hashlib.sha256(raw[0].encode()).digest()


@app.get("/light/projects/{project_id}", include_in_schema=False)
async def light_project(project_id: str, request: Request, review: bool = False):
    import llm_client
    from orchestrator import get_first_unfinished_phase

    server = _light_server(request)
    state = await store.load(project_id)
    if not state:
        raise HTTPException(404, "No se encontró la decisión. Vuelve a Mis decisiones.")
    if state.project_type != "strategic_audit":
        raise HTTPException(409, "Abre este tipo de proyecto en Vista avanzada.")
    with store.light_db() as db:
        last = db.execute(
            "SELECT * FROM runs WHERE project_id=? ORDER BY rowid DESC LIMIT 1", (project_id,)
        ).fetchone()
    active = project_id in running or bool(last and last["status"] in {"queued", "running"})
    sequence = get_workflow_phase_sequence(state.project_type)
    upcoming = get_first_unfinished_phase(state)
    complete = not active and not upcoming and bool(state.report) and not _report_awaits_acceptance(state)
    position = sequence.index(upcoming) if upcoming else len(sequence)
    failed = not active and not complete and bool(last and last["status"] == "failed")
    consumed = state.budget_consumed
    result = {
        "active": active, "complete": complete, "failed": failed,
        "confidential": state.confidential, "web_offer": None,
        "web": state.web_review.model_dump(mode="json") if state.web_review and not state.confidential else None,
        "economics": decision_integrity.option_review(state)["economics"],
        "started": (last["started_at"] or last["created_at"]) if active and last else None,
        "done": position, "steps": len(sequence),
        "spent": consumed["total_cost_usd"], "reserved": consumed.get("light_reserve_usd", 0),
        "cap": state.budget_caps["max_total_cost_usd"],
        "message": _light_problem(state, upcoming, last) if failed else "",
        "result": _light_result(state) if complete else None,
    }
    if review and not active and not complete:
        remaining = sequence[position:]
        answers, sources, blocked = _light_inputs(state, remaining)
        if not state.brief.strip():
            blocked = "Escribe primero tu decisión en Pregunta."
        if state.risk_classification == "prohibited":
            blocked = "Este uso se marcó como prohibido. V4 no enviará información."
        if state.kill_switch_active:
            blocked = "El proyecto está detenido. Revisa el bloqueo en Vista avanzada."
        comparison = decision_integrity.comparison_summary(state)
        inputs = [state.project_name, state.brief, state.data, comparison, *(a["text"] for a in answers)]
        inputs.extend(text for doc in sources for text in doc["parts"])
        sensitive = any(_SENSITIVE_DECISION.search(text) for text in inputs)
        token = secrets.token_urlsafe(32)
        if not hasattr(server, "reviews"):
            server.reviews = {}
        estimate = _light_estimate(state, remaining, answers, sources)
        offer = None if blocked else _web_offer(state, remaining, estimate)
        server.reviews[project_id] = (token, _light_signature(state), sensitive, blocked, offer)
        result.update({
            "review": token, "revision": state._edit_revision,
            "brief": state.brief, "name": state.project_name, "data": state.data,
            "comparison": comparison,
            "sensitive": sensitive, "risk": state.risk_classification, "blocked": blocked,
            "answers": answers, "sources": sources, "configured": bool(llm_client.ANTHROPIC_API_KEY),
            "estimate": estimate, "web_offer": offer,
        })
    return result


def _check_light_review(state, token, risk, web=None):
    import llm_client

    server = getattr(app.state, "light", None)
    records = getattr(server, "reviews", {})
    receipt = records.get(state.project_id)
    if (not receipt or not isinstance(token, str) or not token.isascii()
            or not secrets.compare_digest(receipt[0], token) or receipt[1] != _light_signature(state)):
        raise HTTPException(409, "La decisión o el presupuesto cambió. Vuelve a revisar el envío.")
    if receipt[3]:
        raise HTTPException(409, receipt[3])
    if web is not None and (not receipt[4] or state.confidential or state.web_review
                            or web != str(receipt[4]["limit"]) or receipt[4]["question"] != state.brief):
        raise HTTPException(409, "Esta revisión no autoriza búsquedas web. Revisa la privacidad y el presupuesto.")
    if receipt[2] and risk != state.risk_classification:
        raise HTTPException(409, "Confirma el nivel de riesgo antes de continuar.")
    if not llm_client.ANTHROPIC_API_KEY:
        raise HTTPException(409, "Guarda la clave de Anthropic antes de continuar.")
    consumed = state.budget_consumed
    if consumed["total_cost_usd"] + consumed.get("light_reserve_usd", 0) >= state.budget_caps["max_total_cost_usd"]:
        raise HTTPException(409, "No queda presupuesto. Revisa el tope antes de reanudar.")
    del records[state.project_id]
    return (state._edit_revision, state.brief, receipt[4]["limit"]) if web else None


@app.exception_handler(store.ProjectWriteConflict)
async def project_write_conflict(request: Request, exc: store.ProjectWriteConflict):
    return JSONResponse(status_code=409, content={"detail": "Project changed. Reload before saving."})


@app.exception_handler(store.ProjectStoreUnavailable)
async def project_store_unavailable(request: Request, exc: store.ProjectStoreUnavailable):
    return JSONResponse(status_code=503, content={"detail": "Project storage is unavailable."})


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    light = store.light_home() is not None
    if light:
        if not _local_request(request):
            return Response(status_code=403)
        if request.app.state.light.should_exit and request.method not in {"GET", "HEAD"}:
            return JSONResponse(status_code=409, content={"detail": "V4 se está cerrando. Vuelve a abrirlo."})
    request_id = _normalize_request_id(request.headers.get(REQUEST_ID_HEADER))
    response = await call_next(request)
    response.headers[REQUEST_ID_HEADER] = request_id
    if light:
        _protect_light(response, request)
    return response


def _normalize_request_id(value: str | None) -> str:
    if value and _SAFE_REQUEST_ID.fullmatch(value):
        return value
    return str(uuid.uuid4())


async def require_operator_auth(
    operator_key: str | None = Header(default=None, alias=OPERATOR_AUTH_HEADER),
) -> None:
    auth_config = get_operator_auth_config()
    if not auth_config.require_operator_auth:
        return
    expected_key = auth_config.api_key
    if not expected_key:
        raise HTTPException(503, "Operator auth is required but not configured")
    supplied_key = (operator_key or "").strip()
    if not supplied_key or not secrets.compare_digest(supplied_key, expected_key):
        raise HTTPException(401, "Operator authentication required")


# Slice B (Automation ROI) PR2 operator API. Inherits the operator-auth control
# plane; each route is additionally gated by MAS_AUTOMATION_ROI_ENABLED and
# returns 404 while the flag is off, before any project lookup or database write.
app.include_router(automation_roi_router, dependencies=[Depends(require_operator_auth)])


def _output_config_from_project_payload(payload: Any) -> dict[str, str]:
    if not isinstance(payload, dict):
        return {}
    candidates: list[dict[str, Any]] = []
    case_payload = payload.get("case")
    if isinstance(case_payload, dict):
        candidates.append(case_payload)
    candidates.append(payload)

    output: dict[str, str] = {}
    for field, normalizer in (
        ("output_language", normalize_output_language),
        ("report_mode", normalize_report_mode),
    ):
        supplied = [candidate[field] for candidate in candidates if field in candidate]
        if not supplied:
            continue
        first = supplied[0]
        if any(value != first for value in supplied[1:]):
            raise ValueError(f"{field} was supplied with conflicting values")
        if first is None:
            raise ValueError(f"{field} must be a string")
        output[field] = normalizer(first)
    return output


class CreateProjectRequest(BaseModel):
    confidential: bool = Field(default=True, strict=True)
    comparison: DecisionComparison | None = None
    name: str = "New Project"
    brief: str
    data: str = ""
    project_type: str = "strategic_audit"
    output_language: str | None = None
    report_mode: str | None = None
    # v4.4 — optional combined classification at create time. Backward-compatible:
    # if omitted, project defaults to minimal_risk and operator can set later via
    # POST /projects/{id}/risk-classification.
    risk_classification: str | None = None
    risk_rationale: str = ""
    risk_set_by: str = "operator"

class RunPhaseRequest(BaseModel):
    phase: str

class PatchProjectInputRequest(BaseModel):
    confidential: bool = Field(default=True, strict=True)
    comparison: DecisionComparison | None = None
    project_name: str | None = None
    brief: str | None = None
    data: str | None = None
    output_language: str | None = None
    report_mode: str | None = None
    observations: dict[str, str] | None = None
    timer_logs: list[dict] | None = None


class CSVImportMappingRequest(BaseModel):
    column: str
    target_type: str = "ignore"
    target_field: str = ""
    value_type: str = "string"
    required: bool = False
    transform: list[str] = []
    signal_kind: str | None = None
    confidence: float | None = None
    drop_if_empty: bool = False
    default_value: Any = None


class CSVImportRequest(BaseModel):
    filename: str = "import.csv"
    csv_text: str
    mapping: list[CSVImportMappingRequest]
    actor: str = "operator"
    dry_run: bool = False
    source_ref: str | None = None


class KnowledgeSourceUpsertRequest(BaseModel):
    source_id: str | None = None
    name: str
    source_kind: str = "offline_fixture"
    connector_type: str = "offline_fixture"
    owner: str = "operator"
    domain_tags: list[str] = []
    sensitivity: str = "internal"
    trust_tier: str = "operator_curated"
    enabled: bool = True
    access_mode: str = "manual"
    freshness_policy_id: str = "default_offline"
    secret_ref: str = ""
    notes: str = ""


class KnowledgeFixtureItemRequest(BaseModel):
    source_ref: str
    title: str = ""
    summary: str = ""
    structured_payload: dict[str, Any] = {}
    observed_at: str = ""
    effective_at: str = ""
    expires_at: str = ""
    trust_tier: str = "operator_curated"
    sensitivity: str = "internal"


class KnowledgeSourceSyncRequest(BaseModel):
    actor: str = "operator"
    items: list[KnowledgeFixtureItemRequest] = []


class KnowledgeMultiSyncSourceRequest(BaseModel):
    source_id: str
    items: list[KnowledgeFixtureItemRequest] = []


class KnowledgeSyncRequest(BaseModel):
    actor: str = "operator"
    sources: list[KnowledgeMultiSyncSourceRequest]

class ProjectResponse(BaseModel):
    project_id: str
    name: str
    current_phase: str
    project_type: str = "strategic_audit"
    phase_status: dict
    classify_domain: str | None = None
    hypothesis_count: int = 0
    strategy_count: int = 0
    sqi_score: float | None = None
    det_score: float | None = None
    brier_score: float | None = None
    reentry_count: int = 0


class EvidenceReviewResolverStatus(BaseModel):
    status: str
    count: int = 0
    description: str = ""


class EvidenceReviewPayload(BaseModel):
    project_id: str
    schema_version: str = "cdp.v0.1"
    source: str = "ProjectState.report"
    extraction_method: str = ""
    source_report_sha256: str = ""
    source_report_length: int = 0
    report_text_preserved: bool = True
    read_only: bool = True
    review_only: bool = True
    summary_counts: dict[str, int] = Field(default_factory=dict)
    resolver_statuses: list[EvidenceReviewResolverStatus] = Field(default_factory=list)
    resolutions: list[CitationResolution] = Field(default_factory=list)
    load_bearing_reviews: list[LoadBearingReviewFinding] = Field(default_factory=list)
    malformed_candidates: list[str] = Field(default_factory=list)
    missing_inputs: list[str] = Field(default_factory=list)
    claims_requiring_review: list[str] = Field(default_factory=list)
    extraction_limitations: list[str] = Field(default_factory=list)
    anti_overclaiming_labels: list[str] = Field(default_factory=list)
    anti_overclaiming_caveats: list[str] = Field(default_factory=list)


def _build_evidence_review_payload(project_id: str, state: ProjectState) -> EvidenceReviewPayload:
    result = build_defense_pass_result(state)
    counts = dict(result.summary_counts)
    return EvidenceReviewPayload(
        project_id=project_id,
        schema_version=result.schema_version,
        source=result.source,
        extraction_method=result.extraction_method,
        source_report_sha256=result.source_report_sha256,
        source_report_length=result.source_report_length,
        report_text_preserved=result.report_text_preserved,
        summary_counts=counts,
        resolver_statuses=[
            EvidenceReviewResolverStatus(
                status=status,
                count=int(counts.get(status, 0) or 0),
                description=RESOLVER_STATUS_DESCRIPTIONS.get(status, ""),
            )
            for status in RESOLVER_STATUSES
        ],
        resolutions=list(result.resolutions),
        load_bearing_reviews=list(result.load_bearing_reviews),
        malformed_candidates=list(result.malformed_candidates),
        missing_inputs=list(result.missing_inputs),
        claims_requiring_review=list(result.claims_requiring_review),
        extraction_limitations=list(result.extraction_limitations),
        anti_overclaiming_labels=list(ANTI_OVERCLAIMING_LABELS),
        anti_overclaiming_caveats=list(CDP_REVIEW_CAVEATS),
    )


# v4.3 — policy layer request models
class KillSwitchRequest(BaseModel):
    reason: str
    triggered_by: str = "operator"

class RiskClassificationRequest(BaseModel):
    classification: str  # minimal_risk | limited_risk | high_risk | prohibited
    rationale: str
    set_by: str = "operator"

class BudgetCapsRequest(BaseModel):
    max_total_tokens: int | None = None
    max_total_cost_usd: float | None = None
    max_wall_clock_seconds: int | None = None
    max_llm_calls: int | None = None
    max_phase_reentries: int | None = None
    max_consecutive_failures: int | None = None

class ApprovalRequest(BaseModel):
    action: str
    approved_by: str = "operator"
    rationale: str = ""


class ResetBreakersRequest(BaseModel):
    phase: str | None = None
    reset_budget_failures: bool = True
    reset_phase_breakers: bool = True
    reset_by: str = "operator"
    rationale: str = ""


class ClarificationAnswerRequest(BaseModel):
    question_id: str
    answer_text: str = ""
    status: str = "answered"


EDITABLE_PHASES = all_editable_phases()


@app.get("/health")
async def health():
    pool = await store._get_pool()
    return {
        "status": "ok",
        "version": APP_VERSION,
        "git_sha": get_git_sha(),
        "persistence": "postgres" if pool else "memory",
        "tracing": "langfuse" if observability.enabled() else "off",
    }



@app.get("/templates")
async def list_templates():
    return {"templates": list_workflow_templates()}

@app.get("/runtime/preflight")
async def runtime_preflight():
    return await build_runtime_preflight(running_project_ids=running)


@app.get("/runtime/release-readiness")
async def runtime_release_readiness():
    preflight = await build_runtime_preflight(running_project_ids=running)
    return _build_release_readiness(preflight)


def _build_release_readiness(preflight: dict[str, Any]) -> dict[str, Any]:
    status = str(preflight.get("status") or "fail")
    gate = {
        "ok": "pass",
        "degraded": "warn",
        "fail": "block",
    }.get(status, "block")
    checks = preflight.get("checks") if isinstance(preflight.get("checks"), dict) else {}
    return {
        "status": status,
        "release_gate": gate,
        "blockers": _release_readiness_items(checks, "fail"),
        "warnings": _release_readiness_items(checks, "degraded"),
        "version": preflight.get("version") or APP_VERSION or "unknown",
        "operator_only": True,
    }


def _release_readiness_items(checks: dict[str, Any], target_status: str) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for name, check in checks.items():
        if not isinstance(check, dict):
            continue
        if str(check.get("status") or "") != target_status:
            continue
        items.append(
            {
                "check": str(name),
                "message": workflow_run_state.sanitize_error_summary(
                    str(check.get("message") or f"{name} reported {target_status}.")
                ),
            }
        )
    return items


@app.post("/projects", response_model=ProjectResponse, dependencies=[Depends(require_operator_auth)])
async def create_project(payload: dict[str, Any] = Body(...)):
    if isinstance(payload, CreateProjectRequest):
        payload = payload.model_dump(mode="json", exclude_none=True)
    try:
        req = normalize_project_ingestion(payload)
    except IngestionContractError as exc:
        raise HTTPException(400, str(exc)) from exc
    try:
        output_config = _output_config_from_project_payload(payload)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    case = payload.get("case") if isinstance(payload, dict) else None
    comparison = payload.get("comparison") if isinstance(payload, dict) else None
    if isinstance(case, dict) and "comparison" in case:
        if "comparison" in payload and case["comparison"] != comparison:
            raise HTTPException(400, "Conflicting comparisons")
        comparison = case["comparison"]
    if comparison is not None:
        if req.project_type != "strategic_audit":
            raise HTTPException(400, "El tipo de proyecto no admite esta comparación.")
        try:
            comparison = DecisionComparison.model_validate(comparison)
        except ValueError as exc:
            raise HTTPException(400, "Revisa los nombres de las opciones, los requisitos y sus valores.") from exc
    confidential = payload.get("confidential", True) if isinstance(payload, dict) else True
    if isinstance(case, dict) and "confidential" in case:
        if "confidential" in payload and case["confidential"] is not confidential:
            raise HTTPException(400, "Conflicting privacy settings")
        confidential = case["confidential"]
    if type(confidential) is not bool:
        raise HTTPException(400, "Revisa si el proyecto es confidencial.")
    state = ProjectState(
        confidential=confidential, comparison=comparison,
        project_id=str(uuid.uuid4()),
        project_name=req.name,
        brief=req.brief,
        data=req.data,
        ingestion_contract_version=req.contract_version,
        project_type=req.project_type,
        ingestion_source=req.source,
        ingestion_external_case_id=req.external_case_id,
        ingestion_metadata=req.metadata,
        **output_config,
        created_at=datetime.now(),
    )
    # v4.4 — apply optional classification at create time
    if store.light_home():
        state.budget_caps["max_total_cost_usd"] = 2.0
    if req.risk_classification:
        valid = ("minimal_risk", "limited_risk", "high_risk", "prohibited")
        if req.risk_classification not in valid:
            raise HTTPException(400, f"risk_classification must be one of {valid}")
        state.risk_classification = req.risk_classification
        state.risk_classification_rationale = req.risk_rationale
        state.risk_classification_set_by = req.risk_set_by
        try:
            from policy import log_policy_event
            log_policy_event(state, "risk_classification_set", {
                "classification": req.risk_classification,
                "rationale": req.risk_rationale,
                "set_by": req.risk_set_by,
                "set_at": "create_time",
            })
        except Exception as e:
            logger.debug(f"policy log skipped at create ({e})")
    ensure_decision_objects(state, trigger="api.create_project")
    await store.save(state)
    try:
        import decision_events

        await decision_events.append(
            state.project_id,
            "project.created",
            actor_type="operator",
            actor_id=req.risk_set_by or "operator",
            payload={
                "project_name": state.project_name,
                "project_type": state.project_type,
                "risk_classification": state.risk_classification,
            },
        )
    except Exception as e:
        logger.debug(f"decision event append skipped at create ({e})")
    return _to_response(state)


@app.get("/projects/queue", response_model=list[QueueItem])
async def get_project_queue():
    states = await store.list_all()
    return [
        build_queue_item(state, workflow_running=state.project_id in running)
        for state in states
    ]


@app.get("/projects/{project_id}", response_model=ProjectResponse)
async def get_project(project_id: str):
    state = await store.load(project_id)
    if not state:
        raise HTTPException(404, "Project not found")
    return _to_response(state)


@app.get("/projects/{project_id}/state")
async def get_full_state(project_id: str):
    state = await store.load(project_id)
    if not state:
        raise HTTPException(404, "Project not found")
    ensure_decision_objects(state, trigger="api.state")
    payload = state.model_dump(mode="json")
    payload["recorded_dq"] = dq_export_projection(state)
    payload["decision"] = None
    if _report_awaits_acceptance(state):
        payload["report"] = None
        payload["report_awaiting_acceptance"] = True
        payload["report_acceptance_retryable"] = _has_acceptance_receipt(state)
    elif state.report:
        payload["report"] = decision_report(state)
        payload["decision"] = build_decision_brief(state)
    return payload


@app.get("/projects/{project_id}/evidence-review", response_model=EvidenceReviewPayload)
async def get_evidence_review(project_id: str):
    state = await store.load(project_id)
    if not state:
        raise HTTPException(404, "Project not found")
    return _build_evidence_review_payload(project_id, state)


@app.get("/projects/{project_id}/delivery-review-readiness", response_model=DeliveryReviewReadiness)
async def get_delivery_review_readiness(project_id: str):
    state = await store.load(project_id)
    if not state:
        raise HTTPException(404, "Project not found")
    return build_delivery_review_readiness(project_id, state)


@app.get("/projects/{project_id}/workspace", response_model=WorkspaceSummary)
async def get_workspace(project_id: str):
    state = await store.load(project_id)
    if not state:
        raise HTTPException(404, "Project not found")
    return build_workspace_summary(state, workflow_running=project_id in running)


@app.get("/projects/{project_id}/overview", response_model=OperatorOverviewSummary)
async def get_overview(project_id: str):
    state = await store.load(project_id)
    if not state:
        raise HTTPException(404, "Project not found")
    return build_operator_overview(state)


@app.get("/projects/{project_id}/clarifications")
async def get_clarifications(project_id: str):
    state = await store.load(project_id)
    if not state:
        raise HTTPException(404, "Project not found")
    return _clarification_response(state)


# Exclude competing snapshot edits from the first read through the last
# side effect (including file and prediction writes). Operator controls use
# their own atomic merge and must remain available during a phase.
_editing_projects: set[str] = set()


def _project_edit(handler):
    @wraps(handler)
    async def guarded(project_id: str, *args, **kwargs):
        if store.DATABASE_URL:
            try:
                project_id = str(uuid.UUID(project_id))
            except ValueError:
                raise HTTPException(404, "Project not found") from None
        if project_id in _editing_projects:
            raise HTTPException(409, "Project is being edited. Retry the request.")
        _editing_projects.add(project_id)
        try:
            if not store.DATABASE_URL:
                return await handler(project_id, *args, **kwargs)
            pool = await store._project_pool()
            # Each short edit uses one lock connection and may need another
            # for existing store/ledger operations. Leave pool capacity for them.
            if len(_editing_projects) > pool.get_max_size() // 2:
                raise HTTPException(503, "Project edits are busy. Retry the request.")
            async with pool.acquire() as conn, conn.transaction():
                acquired = await conn.fetchval(
                    "SELECT pg_try_advisory_xact_lock(hashtextextended($1, 0))",
                    "project-edit:" + project_id,
                )
                if not acquired:
                    raise HTTPException(409, "Project is being edited. Retry the request.")
                return await handler(project_id, *args, **kwargs)
        finally:
            _editing_projects.discard(project_id)
    return guarded


@app.post("/projects/{project_id}/clarifications/cycles", dependencies=[Depends(require_operator_auth)])
@_project_edit
async def create_clarification_cycle(project_id: str):
    state = await _load_idle_project(project_id)

    generated = generate_clarification_cycle(state)
    latest = latest_clarification_cycle(state)
    if same_gap_set(latest, generated):
        cycle = latest
    else:
        supersede_open_questions(state)
        state.clarification_cycles.append(generated)
        cycle = generated
    await store.save(state)
    return _clarification_response(state, cycle=cycle)


@app.post("/projects/{project_id}/clarifications/answers", dependencies=[Depends(require_operator_auth)])
@_project_edit
async def answer_clarification(project_id: str, req: ClarificationAnswerRequest):
    state = await _load_idle_project(project_id)

    status = (req.status or "").strip().lower()
    try:
        if status == ClarificationStatus.ANSWERED.value:
            answer = record_clarification_answer(state, req.question_id, req.answer_text)
        elif status == ClarificationStatus.UNAVAILABLE.value:
            answer = mark_clarification_unavailable(state, req.question_id)
        else:
            raise HTTPException(400, "status must be answered or unavailable")
    except KeyError as exc:
        raise HTTPException(404, "Clarification question not found") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    await _light_changed_input(state, "strategy")
    await store.save(state)
    return _clarification_response(state, answer=answer)


@app.get("/projects/{project_id}/files")
async def get_uploaded_files(project_id: str):
    state = await store.load(project_id)
    if not state:
        raise HTTPException(404, "Project not found")
    return {
        "project_id": project_id,
        "files": [manifest.model_dump(mode="json") for manifest in list_uploaded_files(state)],
    }


@app.get("/projects/{project_id}/files/{file_id}")
async def get_uploaded_file(project_id: str, file_id: str):
    state = await store.load(project_id)
    if not state:
        raise HTTPException(404, "Project not found")
    try:
        return describe_uploaded_file(state, file_id)
    except KeyError:
        raise HTTPException(404, "Uploaded file not found") from None


@app.get("/projects/{project_id}/trace", response_model=ProjectTrace)
async def get_project_trace(project_id: str):
    state = await store.load(project_id)
    if not state:
        raise HTTPException(404, "Project not found")
    return build_project_trace(state)


@app.get("/projects/{project_id}/trace/{phase}", response_model=PhaseTraceSummary)
async def get_phase_trace(project_id: str, phase: str):
    state = await store.load(project_id)
    if not state:
        raise HTTPException(404, "Project not found")
    try:
        return build_phase_trace(state, phase)
    except KeyError:
        raise HTTPException(404, "Phase trace not found") from None


@app.get("/projects/{project_id}/explain", response_model=ExplainabilityReport)
async def get_explainability(project_id: str):
    state = await store.load(project_id)
    if not state:
        raise HTTPException(404, "Project not found")
    return build_explainability_report(state)


@app.get("/projects/{project_id}/scenarios/shadow", response_model=ProjectScenarioShadowView)
async def get_project_scenario_shadow(project_id: str):
    state = await store.load(project_id)
    if not state:
        raise HTTPException(404, "Project not found")
    return build_project_shadow_view(project_id)


@app.get("/projects/{project_id}/scenarios/shadow/{phase}", response_model=ScenarioPhaseShadowView)
async def get_project_scenario_shadow_phase(project_id: str, phase: str):
    state = await store.load(project_id)
    if not state:
        raise HTTPException(404, "Project not found")
    return build_phase_shadow_view(project_id, phase)


@app.get("/projects/{project_id}/knowledge")
async def get_knowledge(project_id: str):
    state = await store.load(project_id)
    if not state:
        raise HTTPException(404, "Project not found")
    layer = state.knowledge_layer or KnowledgeLayerState()
    return {
        "project_id": project_id,
        "summary": build_knowledge_health(state),
        "retrieval_summary": build_project_retrieval_summary(state).model_dump(mode="json"),
        "knowledge_layer": layer.model_dump(mode="json"),
    }


@app.get("/projects/{project_id}/knowledge/sources")
async def get_knowledge_sources(project_id: str):
    state = await store.load(project_id)
    if not state:
        raise HTTPException(404, "Project not found")
    return [source.model_dump(mode="json") for source in list_knowledge_sources(state)]


@app.get("/projects/{project_id}/knowledge/jobs")
async def get_knowledge_jobs(project_id: str):
    state = await store.load(project_id)
    if not state:
        raise HTTPException(404, "Project not found")
    return [job.model_dump(mode="json") for job in list_knowledge_jobs(state)]


@app.get("/projects/{project_id}/knowledge/retrieval", response_model=ProjectKnowledgeRetrievalSummary)
async def get_knowledge_retrieval_summary(project_id: str):
    state = await store.load(project_id)
    if not state:
        raise HTTPException(404, "Project not found")
    return build_project_retrieval_summary(state)


@app.get("/projects/{project_id}/knowledge/retrieval/{phase}", response_model=PhaseKnowledgeRetrievalView)
async def get_knowledge_retrieval_phase(project_id: str, phase: str):
    state = await store.load(project_id)
    if not state:
        raise HTTPException(404, "Project not found")
    try:
        return evaluate_phase_retrieval(state, phase)
    except KeyError:
        raise HTTPException(404, "Knowledge retrieval phase not found") from None


@app.post("/projects/{project_id}/knowledge/sources", dependencies=[Depends(require_operator_auth)])
@_project_edit
async def upsert_knowledge_source(project_id: str, req: KnowledgeSourceUpsertRequest):
    state = await _load_idle_project(project_id)

    ensure_knowledge_layer(state)
    source = upsert_source_entry(
        state,
        SourceRegistryEntry(
            source_id=req.source_id or str(uuid.uuid4()),
            name=req.name,
            source_kind=req.source_kind,
            connector_type=req.connector_type,
            owner=req.owner,
            domain_tags=list(req.domain_tags),
            sensitivity=req.sensitivity,
            trust_tier=req.trust_tier,
            enabled=req.enabled,
            access_mode=req.access_mode,
            freshness_policy_id=req.freshness_policy_id,
            secret_ref=req.secret_ref,
            notes=req.notes,
        ),
    )
    _log_knowledge_event(
        state,
        "knowledge_source_upserted",
        {
            "source_id": source.source_id,
            "name": source.name,
            "source_kind": source.source_kind,
            "connector_type": source.connector_type,
            "enabled": source.enabled,
            "access_mode": source.access_mode,
            "sensitivity": source.sensitivity,
        },
    )
    await store.save(state)
    return {
        "status": "registered",
        "project_id": project_id,
        "source": source.model_dump(mode="json"),
        "summary": build_knowledge_health(state),
    }


@app.post("/projects/{project_id}/knowledge/sync", dependencies=[Depends(require_operator_auth)])
@_project_edit
async def sync_project_knowledge(project_id: str, req: KnowledgeSyncRequest):
    state = await _load_idle_project(project_id)
    if not req.sources:
        raise HTTPException(400, "sources must contain at least one source sync payload")

    try:
        jobs = sync_multiple_sources(
            state,
            [
                {
                    "source_id": source.source_id,
                    "items": [item.model_dump(mode="json") for item in source.items],
                }
                for source in req.sources
            ],
            actor=req.actor,
        )
    except KeyError as exc:
        raise HTTPException(404, f"Knowledge source not found: {exc.args[0]}") from None
    _log_knowledge_event(
        state,
        "knowledge_sync_batch",
        {
            "actor": req.actor,
            "source_ids": [job.source_id for job in jobs],
            "statuses": [job.status.value if hasattr(job.status, "value") else str(job.status) for job in jobs],
        },
    )
    await store.save(state)
    return {
        "status": "completed",
        "project_id": project_id,
        "jobs": [job.model_dump(mode="json") for job in jobs],
        "summary": build_knowledge_health(state),
    }


@app.post("/projects/{project_id}/knowledge/sync/{source_id}", dependencies=[Depends(require_operator_auth)])
@_project_edit
async def sync_project_knowledge_source(project_id: str, source_id: str, req: KnowledgeSourceSyncRequest):
    state = await _load_idle_project(project_id)

    try:
        job = sync_offline_source(
            state,
            source_id,
            [item.model_dump(mode="json") for item in req.items],
            actor=req.actor,
        )
    except KeyError:
        raise HTTPException(404, "Knowledge source not found") from None

    _log_knowledge_event(
        state,
        "knowledge_sync",
        {
            "actor": req.actor,
            "source_id": source_id,
            "job_id": job.job_id,
            "job_status": job.status.value if hasattr(job.status, "value") else str(job.status),
            "item_count": job.item_count,
        },
    )
    await store.save(state)
    return {
        "status": job.status.value if hasattr(job.status, "value") else str(job.status),
        "project_id": project_id,
        "job": job.model_dump(mode="json"),
        "summary": build_knowledge_health(state),
    }


@app.post("/projects/{project_id}/files", dependencies=[Depends(require_operator_auth)])
async def upload_project_file(
    project_id: str,
    file: UploadFile = File(...),
    actor: str = Form("operator"),
    role: str = Form("context"),
    import_mode: str = Form("knowledge"),
    sheet_name: str = Form(""),
    mapping_json: str = Form(""),
):
    # Buffer the request outside the edit lock. Read the latest state only
    # after the upload finishes so an intervening edit is retained.
    if store.light_home():
        from config import UPLOAD_LAYER

        content = await file.read(UPLOAD_LAYER.max_file_bytes + 1)
    else:
        content = await file.read()
    return await _ingest_project_file(
        project_id, file, content, actor, role, import_mode, sheet_name, mapping_json,
    )


@_project_edit
async def _ingest_project_file(
    project_id: str, file: UploadFile, content: bytes, actor: str, role: str,
    import_mode: str, sheet_name: str, mapping_json: str,
):
    state = await _load_idle_project(project_id)

    normalized_import_mode = (import_mode or "knowledge").strip().lower()
    if normalized_import_mode not in {"knowledge", "structured_import"}:
        raise HTTPException(400, "import_mode must be knowledge or structured_import")

    mapping = _parse_upload_mapping_json(mapping_json)
    try:
        result = ingest_uploaded_file(
            state,
            filename=file.filename or "upload.bin",
            media_type=file.content_type or "",
            content=content,
            actor=actor,
            role=role,
            import_mode=normalized_import_mode,
            sheet_name=sheet_name,
            mapping=mapping,
        )
    except UploadParseError as exc:
        if store.light_home() and exc.read_issues:
            raise HTTPException(400, {"read_issues": exc.read_issues}) from exc
        raise HTTPException(400, str(exc)) from exc
    except UploadStorageError as exc:
        logger.error(
            "Upload storage failure for project %s during %s at %s: %s",
            project_id,
            exc.operation or "unknown",
            exc.path or "unknown",
            exc.cause or exc,
            exc_info=True,
        )
        raise HTTPException(503, exc.public_message) from exc

    _log_uploaded_file_event(
        state,
        result=result,
        actor=actor,
        import_mode=normalized_import_mode,
    )
    await _light_changed_input(state, "audit" if normalized_import_mode == "knowledge" else "classify")
    await store.save(state)
    return {
        "status": "uploaded",
        "project_id": project_id,
        "manifest": result.manifest.model_dump(mode="json"),
        "parse_summary": result.manifest.parse_summary.model_dump(mode="json"),
        "source": result.source.model_dump(mode="json"),
        "knowledge_summary": result.knowledge_summary,
        "structured_import_summary": result.import_summary,
    }


@app.delete("/projects/{project_id}/files/{file_id}", dependencies=[Depends(require_operator_auth)])
@_project_edit
async def delete_project_file(project_id: str, file_id: str):
    state = await _load_idle_project(project_id)
    manifest = get_uploaded_file_manifest(state, file_id)
    if manifest is None:
        raise HTTPException(404, "Uploaded file not found")
    try:
        result = delete_uploaded_file(state, file_id)
    except DeletionBlockedError as exc:
        # Slice A fail-closed deletion guard: the stored file is linked to a
        # retained evidence snapshot. No storage, project state, or evidence has
        # been mutated. Translate the boundary into a clear 409 rather than an
        # opaque 500. No-op (this branch never triggers) when the feature flag is
        # off, preserving prior deletion behavior exactly.
        raise HTTPException(
            409,
            "Upload retained: it is linked to an evidence snapshot and cannot be "
            "deleted through this endpoint.",
        ) from exc
    _log_knowledge_event(
        state,
        "uploaded_file_deleted",
        {
            "file_id": file_id,
            "filename": manifest.filename,
            "source_id": manifest.source_id,
            "deleted_by": "operator",
        },
    )
    await _light_changed_input(state, "audit")
    await store.save(state)
    return result


@app.post("/projects/{project_id}/run", dependencies=[Depends(require_operator_auth)])
@_project_edit
async def run_full_workflow(
    project_id: str, background_tasks: BackgroundTasks, accept_only: bool = False, request: Request = None,
):
    if project_id in running:
        raise HTTPException(409, "Workflow already running")
    recovery = await workflow_run_state.recover_stale_project_run(project_id)
    if recovery.status == "fail":
        logger.error("Unable to recover stale workflow run state for project %s", project_id)
        raise HTTPException(503, workflow_run_state.WorkflowRunStateError.public_message)
    state = await _load_idle_project(project_id)
    if is_workflow_complete(state):
        if store.light_home() and request and "X-V4-Web-Search" in request.headers:
            raise HTTPException(409, "El análisis ya terminó. No se repetirá la búsqueda.")
        if store.DATABASE_URL and not state.analysis_generation_id:
            await _retry_completed_analysis(state)
            return {"status": "accepted", "project_id": project_id}
        return {"status": "already_complete", "project_id": project_id}
    if accept_only:
        # The dashboard may have read a complete checkpoint just before a
        # concurrent edit. An acceptance request must never launch phases.
        raise HTTPException(409, "Analysis changed. Review the pending phases before running.")

    web = None
    if store.light_home():
        headers = request.headers if request else {}
        web = _check_light_review(state, headers.get("X-V4-Review"), headers.get("X-V4-Risk"),
                                  headers.get("X-V4-Web-Search"))
    acquisition = await _acquire_project_run(project_id)
    if acquisition.durable and not store.light_home():
        try:
            await workflow_queue.enqueue_workflow_job(acquisition.run.run_id, project_id)
        except workflow_queue.WorkflowQueueError as exc:
            logger.error("Unable to enqueue workflow job for project %s", project_id, exc_info=True)
            await _safe_mark_workflow_run(
                workflow_run_state.mark_run_failed,
                acquisition.run.run_id,
                error=workflow_queue.QUEUE_ENQUEUE_ERROR_SUMMARY,
            )
            raise HTTPException(503, exc.public_message) from exc
        try:
            background_tasks.add_task(_drain_workflow_queue)
        except Exception:
            logger.error("Unable to schedule local workflow queue drain for project %s", project_id, exc_info=True)
        return {"status": "started", "project_id": project_id, "run_id": acquisition.run.run_id}

    running.add(project_id)
    background_tasks.add_task(_run_workflow, project_id, acquisition.run.run_id, **({"web": web} if web else {}))
    return {"status": "started", "project_id": project_id, "run_id": acquisition.run.run_id}


async def _acquire_project_run(project_id: str):
    try:
        acquisition = await workflow_run_state.create_workflow_run(project_id, code_version=APP_VERSION)
    except workflow_run_state.WorkflowRunStateError as exc:
        logger.error("Unable to acquire workflow run state for project %s", project_id, exc_info=True)
        raise HTTPException(503, exc.public_message) from exc
    if not acquisition.created:
        raise HTTPException(409, "Workflow already running")
    return acquisition


@_project_edit
async def _reserve_manual_phase(project_id: str, phase: str):
    # Share the unique active-run constraint with /run and release the edit
    # transaction before the first provider call.
    state = await _load_idle_project(project_id)
    if phase not in get_workflow_phase_sequence(state.project_type):
        raise HTTPException(400, "Unknown phase for this project.")
    acquisition = await _acquire_project_run(project_id)
    return state, acquisition.run.run_id


def _new_usage(run_id: str) -> dict:
    return {"run_id": run_id, "total_tokens": 0, "total_cost_usd": 0.0, "llm_call_count": 0}


async def _settle_interrupted_usage(project_id: str, usage: dict) -> None:
    if not usage["llm_call_count"]:
        return
    try:
        await store.reconcile_usage(project_id, usage)
    except Exception:
        # A lost acknowledgement can follow a committed transaction. Retry
        # only settlement, with precisely the same receipt, never the call.
        await store.reconcile_usage(project_id, usage)


@app.post("/projects/{project_id}/phase", dependencies=[Depends(require_operator_auth)])
async def run_single_phase_endpoint(project_id: str, req: RunPhaseRequest):
    if store.light_home():
        raise HTTPException(409, "Confirma el envío en la vista sencilla.")
    state, run_id = await _reserve_manual_phase(project_id, req.phase)
    project_id = state.project_id
    usage = _new_usage(run_id)
    state._phase_usage = usage
    running.add(project_id)
    try:
        async with workflow_run_state.manual_phase_lease(run_id, project_id):
            if not await workflow_run_state.mark_run_running(run_id, current_phase=req.phase):
                raise HTTPException(409, "Manual phase reservation expired.")
            async with workflow_run_state.workflow_owner(run_id, project_id):
                result = await _execute_manual_phase(state, req)
            if result["status"] == PhaseStatus.COMPLETED.value:
                terminal = await workflow_run_state.mark_run_succeeded(run_id, current_phase=req.phase)
            else:
                terminal = await workflow_run_state.mark_run_failed(
                    run_id, current_phase=req.phase, error="Manual phase did not complete."
                )
            if terminal is None:
                raise HTTPException(409, "Manual phase reservation expired.")
            return result
    except BaseException:
        # Even if the lease was lost, a response may already have incurred
        # usage. Never give an expired writer authority over phase outputs.
        try:
            await _settle_interrupted_usage(project_id, usage)
        finally:
            await _safe_mark_workflow_run(
                workflow_run_state.mark_run_failed, run_id, error="Manual phase interrupted."
            )
        raise
    finally:
        state._phase_usage = None
        running.discard(project_id)


async def _execute_manual_phase(state: ProjectState, req: RunPhaseRequest):
    project_id = state.project_id
    expected_base_generation_id = await _current_generation_id(state)
    state.analysis_generation_id = ""

    # A manual phase execution replaces that phase's contribution to the
    # analysis.  Clear its existing dependency cone before the replacement can
    # run so stale completed outputs can never make a partial rerun appear
    # complete (and therefore promotable).  This is the same template-driven
    # invalidation used by resumable full-workflow execution; terminal phases
    # such as Report naturally have no downstream cone.
    invalidated = invalidate_downstream(state, req.phase)
    if invalidated:
        logger.info(
            "Manual %s replacement invalidated downstream phases: %s",
            req.phase,
            invalidated,
        )
    await prediction_ledger.withdraw_if_strategy_invalidated(
        state, invalidated, reason=f"upstream_rerun:{req.phase}"
    )

    # The manual phase endpoint is a supported entry point and carries its own
    # truthful identity: the project it acts on and the phase it runs.
    async with telemetry_scope(
        entry_point=ENTRY_POINT_API_MANUAL_PHASE,
        project_id=project_id,
        phase=req.phase,
        expected_phases=(req.phase,),
    ):
        with observability.trace_phase(project_id, req.phase, {"trigger": "manual"}):
            updated = await run_phase_node(state, req.phase)
    if state._phase_usage and state._phase_usage["llm_call_count"]:
        from policy import log_policy_event
        log_policy_event(updated, "manual_usage_saved", dict(state._phase_usage))
    await _save_checkpoint(updated, expected_base_generation_id)
    if is_workflow_complete(updated):
        await _accept_completed_analysis(updated, expected_base_generation_id)
    phase_status = updated.phase_status.get(req.phase)
    return {
        "status": phase_status.value if hasattr(phase_status, "value") else str(phase_status),
        "phase": req.phase,
    }


@app.patch("/projects/{project_id}/input", dependencies=[Depends(require_operator_auth)])
@_project_edit
async def patch_project_input(project_id: str, req: PatchProjectInputRequest):
    state = await _load_idle_project(project_id)

    updates = req.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(400, "No input fields provided")

    changed_keys: list[str] = []
    changed_field_paths: list[str] = []
    for field, value in updates.items():
        if field == "comparison":
            if state.project_type != "strategic_audit":
                raise HTTPException(400, "El tipo de proyecto no admite esta comparación.")
            value = req.comparison
        elif field == "output_language":
            try:
                value = normalize_output_language(value)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
        elif field == "report_mode":
            try:
                value = normalize_report_mode(value)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
        if getattr(state, field) != value:
            setattr(state, field, value)
            changed_keys.append(field)
            changed_field_paths.append(f"input.{field}")

    if not changed_keys:
        return {
            "status": "unchanged",
            "project_id": project_id,
            "section": "input",
            "changed_fields": [],
            "invalidated_phases": [],
            "next_phase": state.current_phase,
        }

    invalidated: list[str] = []
    sequence = get_workflow_phase_sequence(getattr(state, "project_type", "strategic_audit"))
    if any(key in ("brief", "data", "comparison", "confidential") for key in changed_keys):
        state.web_review = None
        restart_phase = "classify" if "classify" in sequence else sequence[0]
        invalidated = _invalidate_from_phase(state, restart_phase, include_self=True)
        state.current_phase = invalidated[0] if invalidated else restart_phase
    elif any(key in ("observations", "timer_logs") for key in changed_keys):
        restart_phase = "monitor" if "monitor" in sequence else sequence[0]
        invalidated = _invalidate_from_phase(state, restart_phase, include_self=True)
        state.current_phase = invalidated[0] if invalidated else restart_phase
    elif any(key in ("output_language", "report_mode") for key in changed_keys):
        if _mark_report_configuration_stale(state):
            invalidated = ["report"]
            state.current_phase = "report"

    _log_operator_edit(state, "input", changed_field_paths, invalidated)
    ensure_decision_objects(state, trigger="api.patch_input")
    if "strategy" in invalidated:
        await prediction_ledger.withdraw_predictions(state, reason="operator_edit:input")
    await store.save(state)
    return {
        "status": "updated",
        "project_id": project_id,
        "section": "input",
        "changed_fields": changed_field_paths,
        "invalidated_phases": invalidated,
        "next_phase": state.current_phase,
    }


@app.patch("/projects/{project_id}/phase-output/{phase}", dependencies=[Depends(require_operator_auth)])
@_project_edit
async def patch_phase_output(project_id: str, phase: str, payload: Any = Body(...)):
    phase = phase.strip().lower()
    if phase not in EDITABLE_PHASES:
        raise HTTPException(400, f"phase must be one of {sorted(EDITABLE_PHASES)}")

    state = await _load_idle_project(project_id)

    validated, changed_field_paths = _validate_phase_payload(phase, payload)
    if phase == "strategy":
        invalidated = invalidate_strategy_replacement(state)
    else:
        invalidated = []
    _apply_phase_output(state, phase, validated)
    _finalize_phase_output_edit(state, phase)

    if phase != "strategy":
        invalidated = _invalidate_from_phase(state, phase, include_self=False)
    state.current_phase = invalidated[0] if invalidated else phase

    _log_operator_edit(state, phase, changed_field_paths, invalidated)
    ensure_decision_objects(state, trigger=f"api.patch_phase:{phase}")
    if phase == "report":
        await prediction_ledger.sync_predictions(state)
    elif phase == "strategy" or "strategy" in invalidated:
        await prediction_ledger.withdraw_predictions(state, reason=f"operator_edit:{phase}")
    await store.save(state)
    return {
        "status": "updated",
        "project_id": project_id,
        "section": phase,
        "changed_fields": changed_field_paths,
        "invalidated_phases": invalidated,
        "next_phase": state.current_phase,
    }


@app.post("/projects/{project_id}/imports/csv", dependencies=[Depends(require_operator_auth)])
@_project_edit
async def import_csv(project_id: str, req: CSVImportRequest):
    state = await _load_idle_project(project_id)

    connector = CONNECTOR_REGISTRY.get("csv")
    if connector is None:
        raise HTTPException(503, "CSV connector is not available")

    mapping = [
        CSVColumnMappingSpec(**item.model_dump())
        for item in req.mapping
    ]
    source_ref = req.source_ref or f"{project_id}:{req.filename}"
    result = connector.ingest(
        ConnectorImportRequest(
            source_ref=source_ref,
            raw_text=req.csv_text,
            initiated_by=req.actor,
            dry_run=req.dry_run,
            filename=req.filename,
            mapping=mapping,
        )
    )

    totals: dict[str, int] = {
        "evidence_total": len(state.imported_evidence or []),
        "signal_total": len(state.imported_signals or []),
    }
    persisted = False
    if not req.dry_run:
        totals = merge_imported_records(
            state,
            evidence=result.evidence,
            signals=result.signals,
        )
        _log_connector_import(state, req, result)
        ensure_decision_objects(state, trigger="api.import_csv")
        await store.save(state)
        persisted = True

    return {
        "status": "imported" if persisted else "validated",
        "project_id": project_id,
        "connector": result.connector_name,
        "dry_run": req.dry_run,
        "persisted": persisted,
        "checksum": result.checksum,
        "row_count": result.row_count,
        "imported_rows": result.imported_rows,
        "skipped_rows": result.skipped_rows,
        "evidence_count": len(result.evidence),
        "signal_count": len(result.signals),
        "warnings": list(result.warnings),
        "unknown_columns": list(result.unknown_columns),
        "mapped_columns": list(result.mapped_columns),
        "row_issues": [vars(issue) for issue in result.row_issues],
        "totals": totals,
    }


@app.get("/projects/{project_id}/gate/{phase}")
async def check_phase_gate(project_id: str, phase: str):
    state = await store.load(project_id)
    if not state:
        raise HTTPException(404, "Project not found")
    return check_gate(state, phase)


def _report_awaits_acceptance(state: ProjectState) -> bool:
    # STALE, FAILED and other phase labels cannot establish provenance.
    # An accepted historical copy may remain readable after a display edit.
    return bool(
        state.report and state.effective_input_snapshot_id and not state.analysis_generation_id
        and not (state._accepted_history and state.phase_status.get("report") == PhaseStatus.STALE)
    )


async def _load_delivery_state(project_id: str) -> ProjectState:
    state = await store.load(project_id)
    if not state:
        raise HTTPException(404, "Project not found")
    if store.light_home() and (not is_workflow_complete(state) or project_id in running or not state.report):
        raise HTTPException(409, "Termina el análisis actualizado antes de descargar el informe.")
    if _report_awaits_acceptance(state):
        raise HTTPException(409, "Analysis not accepted for this input. Review before delivery.")
    return state


@app.get("/projects/{project_id}/report")
async def get_report(project_id: str):
    state = await _load_delivery_state(project_id)
    if not state.report:
        raise HTTPException(404, "Report not generated yet")
    return {
        "report": decision_report(state),
        "decision": build_decision_brief(state),
        "report_freshness": report_freshness.report_freshness_manifest(state),
    }


@app.get("/projects/{project_id}/export/{fmt}")
async def export_project(project_id: str, fmt: str):
    from exporters import build_export_filename, export_project_docx_bytes, export_project_pdf_bytes

    state = await _load_delivery_state(project_id)

    fmt = fmt.strip().lower()
    if fmt == "docx":
        payload = export_project_docx_bytes(state)
        media_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    elif fmt == "pdf":
        payload = export_project_pdf_bytes(state)
        media_type = "application/pdf"
    else:
        raise HTTPException(400, "fmt must be pdf or docx")

    filename = build_export_filename(state, fmt)
    return Response(
        content=payload,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/projects/{project_id}/export")
async def export_project_profile(project_id: str, profile: str = "report", format: str | None = None):
    from exporters import ExportProfileConflict, export_project_profile_bytes

    state = await _load_delivery_state(project_id)
    if not format:
        raise HTTPException(400, "format is required")

    try:
        payload, media_type, filename = export_project_profile_bytes(state, profile, format)
    except ExportProfileConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    return Response(
        content=payload,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/projects")
async def list_projects():
    states = await store.list_all()
    return [_to_response(s) for s in states]


@app.delete("/projects/{project_id}", dependencies=[Depends(require_operator_auth)])
@_project_edit
async def delete_project(project_id: str):
    await _ensure_project_not_running(project_id)
    ok = await store.delete(project_id)
    if ok:
        delete_project_uploads(project_id)
    return {"deleted": ok}


# ═══ Outcomes (feedback loop) ═══

class OutcomeRecord(BaseModel):
    """A realized outcome.

    With ``prediction_id`` it resolves a pending or expired decision-ledger prediction
    (mas/prediction_ledger.py); the prediction already carries its hypothesis,
    phase and probability. Without it, the original manual record, which needs
    all three.
    """

    prediction_id: str | None = None
    hypothesis_id: str | None = None
    phase: str | None = None
    predicted_probability: float | None = None
    realized: bool
    realized_value: float | None = None
    notes: str = ""
    recorded_by: str = "client"

    @model_validator(mode="after")
    def _manual_record_is_complete(self):
        if self.prediction_id is None:
            missing = [
                name
                for name in ("hypothesis_id", "phase", "predicted_probability")
                if getattr(self, name) is None
            ]
            if missing:
                raise ValueError("missing for a manual outcome: " + ", ".join(missing))
        return self


# asyncpg errors raised when the outcomes table predates sql/v65 (a column, the
# partial unique index named by ON CONFLICT, or the table itself is missing).
_LEDGER_SCHEMA_ERRORS = frozenset({"UndefinedColumnError", "UndefinedTableError", "InvalidColumnReferenceError"})


def _raise_if_ledger_schema_missing(exc: Exception) -> None:
    if type(exc).__name__ in _LEDGER_SCHEMA_ERRORS:
        raise HTTPException(
            503,
            "The outcomes schema predates the decision ledger: apply sql/v65_decision_ledger_predictions.sql",
        ) from exc


async def _record_manual_outcome(pool, project_id: str, outcome: "OutcomeRecord") -> None:
    async with pool.acquire() as conn:
        # A hypothesis tracked by a decision-ledger prediction is resolved
        # through that prediction; a second, manual row would put the same
        # expectation into Brier twice.
        tracked = await conn.fetchval(
            """
            SELECT count(*) FROM outcomes
            WHERE project_id = $1::uuid AND hypothesis_id = $2
              AND prediction_key IS NOT NULL AND status <> 'superseded'
            """,
            project_id, outcome.hypothesis_id,
        )
        if tracked:
            raise HTTPException(
                409,
                f"{outcome.hypothesis_id} is tracked by a decision-ledger prediction; "
                "resolve it from the pending predictions instead",
            )
        # The partial unique index of sql/v65 covers manual outcomes only
        # (prediction_key IS NULL); a manual outcome is resolved when recorded.
        await conn.execute(
            """
            INSERT INTO outcomes (
                project_id, hypothesis_id, phase, predicted_probability,
                realized, realized_value, notes, recorded_by, resolution_date, status
            ) VALUES ($1::uuid, $2, $3, $4, $5, $6, $7, $8, NOW(), 'resolved')
            ON CONFLICT (project_id, hypothesis_id) WHERE prediction_key IS NULL DO UPDATE
            SET realized = EXCLUDED.realized,
                realized_value = EXCLUDED.realized_value,
                notes = EXCLUDED.notes,
                resolution_date = NOW(),
                status = 'resolved'
            """,
            project_id, outcome.hypothesis_id, outcome.phase,
            outcome.predicted_probability, outcome.realized,
            outcome.realized_value, outcome.notes, outcome.recorded_by,
        )


@app.post("/projects/{project_id}/outcomes", dependencies=[Depends(require_operator_auth)])
async def record_outcome(project_id: str, outcome: OutcomeRecord):
    """Record a realized outcome. Feeds jobs/update_priors.py the next time it runs."""
    if outcome.prediction_id is not None:
        return await _resolve_ledger_prediction(project_id, outcome)
    pool = await store._get_pool()
    if pool is None:
        raise HTTPException(503, "Outcomes require database persistence (set DATABASE_URL)")
    try:
        await _record_manual_outcome(pool, project_id, outcome)
    except Exception as exc:
        _raise_if_ledger_schema_missing(exc)
        raise
    try:
        import decision_events

        await decision_events.append(
            project_id,
            "outcome.recorded",
            actor_type="operator",
            actor_id=outcome.recorded_by,
            phase=outcome.phase,
            payload={
                "hypothesis_id": outcome.hypothesis_id,
                "phase": outcome.phase,
                "predicted_probability": outcome.predicted_probability,
                "realized": outcome.realized,
                "realized_value": outcome.realized_value,
                "notes": outcome.notes,
            },
        )
    except Exception as e:
        logger.debug(f"decision event append skipped for outcome ({e})")
    return {"status": "recorded", "project_id": project_id, "hypothesis_id": outcome.hypothesis_id}


async def _resolve_ledger_prediction(project_id: str, outcome: OutcomeRecord) -> dict:
    try:
        row = await prediction_ledger.resolve_prediction(
            project_id,
            outcome.prediction_id,
            realized=outcome.realized,
            realized_value=outcome.realized_value,
            notes=outcome.notes,
            recorded_by=outcome.recorded_by,
        )
    except prediction_ledger.PredictionNotFound:
        raise HTTPException(404, "Prediction not found for this project")
    except prediction_ledger.PredictionNotResolvable as exc:
        raise HTTPException(
            409, f"Prediction is {exc.status}; only a pending or expired prediction can be resolved"
        )
    except Exception as exc:
        _raise_if_ledger_schema_missing(exc)
        raise
    return {"status": "resolved", "project_id": project_id, "prediction": row}


async def _list_ledger_predictions(project_id: str | None, status: str) -> list[dict]:
    if status not in _PREDICTION_STATUS_FILTERS:
        raise HTTPException(400, f"status must be one of {list(_PREDICTION_STATUS_FILTERS)}")
    try:
        return await prediction_ledger.list_predictions(project_id, status=status)
    except Exception as exc:
        _raise_if_ledger_schema_missing(exc)
        raise


_PREDICTION_STATUS_FILTERS = ("pending", "overdue", "expired", "resolved", "superseded", "all")


@app.get("/projects/{project_id}/predictions")
async def project_predictions(project_id: str, status: str = "pending"):
    """Decision-ledger predictions of one project. ``overdue``: pending and past due."""
    rows = await _list_ledger_predictions(project_id, status)
    return {"project_id": project_id, "status": status, "predictions": rows}


# Declared before /predictions and any future /predictions/{...} route, so a
# parameterized route can never capture it. Unauthenticated like the other
# prediction reads (only writes require the operator key).
@app.get("/predictions/due-summary")
async def predictions_due_summary():
    """Predictions past due and unresolved, per project: the console's reminder.

    ``overdue``: pending and past due (the daily job has not expired them yet).
    ``expired``: expired by the daily job, still resolvable.
    """
    try:
        return await prediction_ledger.due_summary()
    except Exception as exc:
        _raise_if_ledger_schema_missing(exc)
        raise


@app.get("/predictions")
async def predictions_for_review(status: str = "pending"):
    """Decision-ledger predictions across projects, for the review queue."""
    rows = await _list_ledger_predictions(None, status)
    return {"status": status, "predictions": rows}


@app.get("/projects/{project_id}/calibration")
async def get_calibration(project_id: str):
    """Return the calibration_delta view for a project: Brier, mean_pred, mean_realized."""
    pool = await store._get_pool()
    if pool is None:
        raise HTTPException(503, "Calibration requires database persistence")
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM calibration_deltas WHERE project_id = $1::uuid", project_id
        )
    if not row:
        raise HTTPException(404, "Project not found")
    return dict(row)


@app.get("/calibration/priors")
async def latest_priors():
    """Return the latest prior_snapshots row per phase (what the orchestrator should seed with)."""
    pool = await store._get_pool()
    if pool is None:
        return {"priors": [], "note": "database not configured"}
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT DISTINCT ON (phase)
                phase, snapshot_date, n_outcomes, brier_score, ece,
                recommended_alpha, recommended_beta, direction
            FROM prior_snapshots
            ORDER BY phase, snapshot_date DESC
            """
        )
    return {"priors": [dict(r) for r in rows]}


@app.get("/calibration/framework-performance")
async def framework_performance(days: int = 90):
    """Return framework usage stub from jobs/update_priors.py (v4.2).

    Brier-weighted columns stay NULL until the operator populates them — dashboards
    should treat NULL as 'data not yet available', not 'framework had no value'.
    """
    pool = await store._get_pool()
    if pool is None:
        return {"rows": [], "note": "database not configured"}
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT DISTINCT ON (framework_name, phase)
                framework_name, phase, snapshot_date, n_uses, n_verdict_changes,
                avg_brier_when_used, avg_brier_when_absent, value_score
            FROM framework_performance
            ORDER BY framework_name, phase, snapshot_date DESC
            """
        )
    return {"rows": [dict(r) for r in rows]}


@app.get("/calibration/deltas")
async def calibration_deltas_endpoint():
    """Return calibration_deltas view rows — Brier per project across resolved outcomes."""
    pool = await store._get_pool()
    if pool is None:
        return {"deltas": [], "note": "database not configured"}
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT project_id, name, completed_at,
                   n_predictions, n_resolved, mean_brier,
                   mean_predicted, mean_realized, calibration_delta
            FROM calibration_deltas
            ORDER BY completed_at DESC NULLS LAST
            LIMIT 100
            """
        )
    return {"deltas": [dict(r) for r in rows]}


# ═══════════════════════════════════════════════════════════════════════════
# v4.3 — POLICY LAYER ENDPOINTS
# ═══════════════════════════════════════════════════════════════════════════

@app.post("/projects/{project_id}/kill", dependencies=[Depends(require_operator_auth)])
async def kill_project(project_id: str, req: KillSwitchRequest):
    """Trigger the kill switch on a project. The orchestrator will halt
    on its next phase or LLM call check. Persisted to the store so it
    survives orchestrator restarts.

    This is the deterministic enforcement primitive — the LLM cannot
    disarm or bypass it. Returns 200 even if the project is already
    halted (idempotent)."""
    async with store.edit_operator_controls(project_id) as state:
        if not state:
            raise HTTPException(404, "project not found")

        from policy import trigger_kill_switch, log_policy_event
        trigger_kill_switch(state, reason=req.reason, triggered_by=req.triggered_by)
        log_policy_event(state, "kill_switch_triggered", {
            "reason": req.reason,
            "triggered_by": req.triggered_by,
        })

    return {
        "project_id": project_id,
        "kill_switch_active": True,
        "reason": req.reason,
        "triggered_by": req.triggered_by,
        "triggered_at": state.kill_switch_triggered_at,
    }


@app.post("/projects/{project_id}/risk-classification", dependencies=[Depends(require_operator_auth)])
async def set_risk_classification(project_id: str, req: RiskClassificationRequest):
    """Set the EU AI Act risk classification for a project. Default for
    every new project is minimal_risk; the operator MUST override if the
    use case is in Annex III (employment, creditworthiness, life/health
    insurance, etc.).

    See compliance/eu-ai-act-classification.md for the decision tree.
    """
    if store.light_home():
        await _ensure_project_not_running(project_id)
    valid = ("minimal_risk", "limited_risk", "high_risk", "prohibited")
    if req.classification not in valid:
        raise HTTPException(400, f"classification must be one of {valid}")

    async with store.edit_operator_controls(project_id) as state:
        if not state:
            raise HTTPException(404, "project not found")

        state.risk_classification = req.classification
        state.risk_classification_rationale = req.rationale
        state.risk_classification_set_by = req.set_by

        from policy import log_policy_event
        log_policy_event(state, "risk_classification_set", {
            "classification": req.classification,
            "rationale": req.rationale,
            "set_by": req.set_by,
        })
        ensure_decision_objects(state, trigger="api.risk_classification")

    return {
        "project_id": project_id,
        "risk_classification": req.classification,
        "rationale": req.rationale,
        "set_by": req.set_by,
    }


@app.get("/projects/{project_id}/budget")
async def get_budget(project_id: str):
    """Return current budget consumption against caps. Operators check
    this before scaling up or running additional phases."""
    state = await store.load(project_id)
    if not state:
        raise HTTPException(404, "project not found")

    consumed = state.budget_consumed
    caps = state.budget_caps

    return {
        "project_id": project_id,
        "caps": caps,
        "consumed": {
            "total_tokens": consumed.get("total_tokens", 0),
            "total_cost_usd": round(consumed.get("total_cost_usd", 0.0), 4),
            "llm_call_count": consumed.get("llm_call_count", 0),
            "consecutive_failures": consumed.get("consecutive_failures", 0),
        },
        "headroom": {
            "tokens": caps.get("max_total_tokens", 0) - consumed.get("total_tokens", 0),
            "cost_usd": round(caps.get("max_total_cost_usd", 0.0) - consumed.get("total_cost_usd", 0.0), 4),
            "llm_calls": caps.get("max_llm_calls", 0) - consumed.get("llm_call_count", 0),
        },
    }


@app.post("/projects/{project_id}/budget", dependencies=[Depends(require_operator_auth)])
async def set_budget_caps(project_id: str, req: BudgetCapsRequest):
    """Update budget caps for a project. Only fields provided in the
    request are updated; omitted fields keep their existing values.
    Caps cannot be set below current consumption."""
    if store.light_home():
        await _ensure_project_not_running(project_id)
        amount = req.max_total_cost_usd
        if amount is not None and (not math.isfinite(amount) or amount <= 0 or amount != round(amount, 2)):
            raise HTTPException(400, "Elige un tope mayor que cero, con un máximo de dos decimales.")
    async with store.edit_operator_controls(project_id) as state:
        if not state:
            raise HTTPException(404, "project not found")

        caps = state.budget_caps
        consumed = state.budget_consumed
        if store.light_home() and amount is not None:
            used = consumed.get("total_cost_usd", 0) + consumed.get("light_reserve_usd", 0)
            if amount < used:
                raise HTTPException(400, "El tope debe cubrir lo consumido y la reserva pendiente.")
        updates = req.model_dump(exclude_unset=True)
        for key, value in updates.items():
            if value is None:
                continue
            # Sanity check: cannot set cap below current consumption
            if key == "max_total_tokens" and value < consumed.get("total_tokens", 0):
                raise HTTPException(400, f"cannot set max_total_tokens below current consumption {consumed['total_tokens']}")
            if key == "max_total_cost_usd" and value < consumed.get("total_cost_usd", 0.0):
                raise HTTPException(400, f"cannot set max_total_cost_usd below current consumption {consumed['total_cost_usd']}")
            caps[key] = value

        from policy import log_policy_event
        log_policy_event(state, "budget_caps_updated", updates)

    return {"project_id": project_id, "caps": caps}


@app.post("/projects/{project_id}/approvals", dependencies=[Depends(require_operator_auth)])
async def grant_approval(project_id: str, req: ApprovalRequest):
    """Grant HITL approval for a specific action on a project. Required
    for irreversible_internal actions on high-risk projects and for any
    irreversible_external action."""
    async with store.edit_operator_controls(project_id) as state:
        if not state:
            raise HTTPException(404, "project not found")

        if state.approvals_granted is None:
            state.approvals_granted = {}
        state.approvals_granted[req.action] = {
            "approved_by": req.approved_by,
            "rationale": req.rationale,
            "granted_at": datetime.now().isoformat(),
        }

        from policy import log_policy_event
        log_policy_event(state, "approval_granted", {
            "action": req.action,
            "approved_by": req.approved_by,
            "rationale": req.rationale,
        })
        ensure_decision_objects(state, trigger=f"api.approval:{req.action}")

    return {"project_id": project_id, "action": req.action, "approved": True}


@app.post("/projects/{project_id}/breakers/reset", dependencies=[Depends(require_operator_auth)])
async def reset_breakers(project_id: str, req: ResetBreakersRequest):
    """Operator reset for stuck policy breakers on a single project.

    This clears the project-wide consecutive failure counter used by the
    budget gate and/or closes one or more persisted phase breakers.
    """
    async with store.edit_operator_controls(project_id) as state:
        if not state:
            raise HTTPException(404, "project not found")

        budget_before = 0
        budget_after = 0
        reset_phases: list[str] = []

        if req.reset_budget_failures:
            if state.budget_consumed is None:
                state.budget_consumed = {}
            budget_before = state.budget_consumed.get("consecutive_failures", 0)
            state.budget_consumed["consecutive_failures"] = 0
            budget_after = 0
        else:
            budget_after = (state.budget_consumed or {}).get("consecutive_failures", 0)

        if req.reset_phase_breakers:
            if state.phase_breakers is None:
                state.phase_breakers = {}
            targets = [req.phase] if req.phase else list(state.phase_breakers.keys())
            for phase_name in targets:
                if not phase_name:
                    continue
                state.phase_breakers[phase_name] = {
                    "state": "closed",
                    "failure_count": 0,
                    "last_failure_at": None,
                    "opened_at": None,
                }
                reset_phases.append(phase_name)

        from policy import log_policy_event
        log_policy_event(state, "circuit_breaker_reset", {
            "phase": req.phase or "all_persisted",
            "reset_budget_failures": req.reset_budget_failures,
            "reset_phase_breakers": req.reset_phase_breakers,
            "budget_consecutive_failures_before": budget_before,
            "budget_consecutive_failures_after": budget_after,
            "reset_phases": reset_phases,
            "reset_by": req.reset_by,
            "rationale": req.rationale,
        })

    return {
        "project_id": project_id,
        "budget_consecutive_failures": (state.budget_consumed or {}).get("consecutive_failures", 0),
        "phase_breakers_reset": reset_phases,
        "reset_by": req.reset_by,
    }


@app.get("/projects/{project_id}/policy-audit")
async def get_policy_audit(project_id: str):
    """Return the full policy audit log for a project. This is the
    source of truth for any compliance review or post-incident
    investigation."""
    state = await store.load(project_id)
    if not state:
        raise HTTPException(404, "project not found")
    return {
        "project_id": project_id,
        "audit_log": state.policy_audit_log,
        "intake_sanitization": state.intake_sanitization_findings,
        "risk_classification": state.risk_classification,
        "kill_switch_active": state.kill_switch_active,
    }


async def _load_idle_project(project_id: str) -> ProjectState:
    # The caller holds the edit lock against new starts. An existing worker
    # could still finish at any point, so check it BEFORE reading its output.
    await _ensure_project_not_running(project_id)
    state = await store.load(project_id)
    if not state:
        raise HTTPException(404, "Project not found")
    return state


async def _ensure_project_not_running(project_id: str) -> None:
    if project_id in running:
        raise HTTPException(409, "Workflow already running")
    try:
        active = await workflow_run_state.has_active_project_run(project_id)
    except workflow_run_state.WorkflowRunStateError as exc:
        logger.error("Unable to check workflow run state for project %s", project_id, exc_info=True)
        raise HTTPException(503, exc.public_message) from exc
    if active:
        raise HTTPException(409, "Workflow already running")


def _phase_has_material_output(state: ProjectState, phase: str) -> bool:
    if phase == "audit":
        return state.audit is not None or bool(state.audit_raw)
    if phase == "strategy":
        return state.strategy is not None or bool(state.strategy_raw)
    if phase == "report":
        return bool(state.report)
    value = getattr(state, phase, None)
    if isinstance(value, list):
        return len(value) > 0
    return value is not None


def _clear_phase_output(state: ProjectState, phase: str) -> None:
    if phase == "classify":
        state.classify = None
    elif phase == "hypotheses":
        state.hypotheses = None
        state.sealed = False
        state.seal_date = None
    elif phase == "gauntlet":
        state.gauntlet = None
    elif phase == "audit":
        state.audit = None
        state.audit_raw = None
    elif phase == "strategy":
        state.strategy = None
        state.strategy_raw = None
        state.det_scores = None
    elif phase == "monitor":
        state.monitor = None
    elif phase == "sqi":
        state.sqi = None
    elif phase == "report":
        state.report = None
    elif phase in get_workflow_phase_sequence(getattr(state, "project_type", "strategic_audit")):
        if hasattr(state, phase):
            setattr(state, phase, None)


def _mark_phase_stale(state: ProjectState, phase: str) -> bool:
    had_output = _phase_has_material_output(state, phase)
    had_status = state.phase_status.get(phase, PhaseStatus.PENDING) != PhaseStatus.PENDING
    had_summary = phase in state.phase_summaries
    had_confidence = phase in state.phase_confidence

    _clear_phase_output(state, phase)

    if had_output or had_status or had_summary or had_confidence:
        state.phase_status[phase] = PhaseStatus.STALE
        state.phase_confidence.pop(phase, None)
        state.phase_summaries.pop(phase, None)
        return True
    return False


def _mark_report_configuration_stale(state: ProjectState) -> bool:
    if not state.report:
        return False
    report_status = state.phase_status.get("report", PhaseStatus.PENDING)
    if report_status == PhaseStatus.STALE:
        return False
    state.phase_status["report"] = PhaseStatus.STALE
    state.phase_confidence.pop("report", None)
    state.phase_summaries.pop("report", None)
    return True


async def _light_changed_input(state: ProjectState, phase: str):
    """Skip completed work only when its inputs still match."""
    if not store.light_home() or state.project_type != "strategic_audit":
        return
    invalidated = _invalidate_from_phase(state, phase, include_self=True)
    if invalidated:
        state.current_phase = invalidated[0]
        await prediction_ledger.withdraw_if_strategy_invalidated(
            state, invalidated, reason="light_input_changed",
        )


def _invalidate_from_phase(
    state: ProjectState, phase: str, include_self: bool = False
) -> list[str]:
    invalidated: list[str] = []
    if include_self and _mark_phase_stale(state, phase):
        invalidated.append(phase)
    invalidated.extend(invalidate_downstream(state, phase))
    return invalidated


def _field_paths_for_payload(section: str, payload: Any) -> list[str]:
    if isinstance(payload, dict):
        return [f"{section}.{key}" for key in sorted(payload.keys())]
    if isinstance(payload, list):
        paths: list[str] = []
        for index, item in enumerate(payload):
            label = item.get("id", index) if isinstance(item, dict) else index
            if isinstance(item, dict):
                for key in sorted(item.keys()):
                    paths.append(f"{section}[{label}].{key}")
            else:
                paths.append(f"{section}[{index}]")
        return paths or [section]
    return [section]


def _require_dict_payload(phase: str, payload: Any) -> dict:
    if not isinstance(payload, dict):
        raise HTTPException(400, f"{phase} payload must be a JSON object")
    return payload


def _validate_phase_payload(phase: str, payload: Any):
    try:
        if phase == "classify":
            data = _require_dict_payload(phase, payload)
            return ClassifyOutput(**data), _field_paths_for_payload(phase, data)

        if phase == "hypotheses":
            items = payload.get("hypotheses") if isinstance(payload, dict) and "hypotheses" in payload else payload
            if not isinstance(items, list):
                raise HTTPException(400, "hypotheses payload must be a JSON array or an object with a hypotheses array")
            return [Hypothesis(**item) for item in items], _field_paths_for_payload("hypotheses", items)

        if phase == "gauntlet":
            data = _require_dict_payload(phase, payload)
            return GauntletOutput(**data), _field_paths_for_payload(phase, data)

        if phase == "audit":
            data = _require_dict_payload(phase, payload)
            return AuditOutput(**data), _field_paths_for_payload(phase, data)

        if phase == "strategy":
            data = _require_dict_payload(phase, payload)
            return validate_strategy_payload(data), _field_paths_for_payload(phase, data)

        if phase == "monitor":
            data = _require_dict_payload(phase, payload)
            return MonitorOutput(**data), _field_paths_for_payload(phase, data)

        if phase == "sqi":
            data = _require_dict_payload(phase, payload)
            return SQIOutput(**data), _field_paths_for_payload(phase, data)

        if phase in TECHNOLOGY_READINESS_PHASE_SEQUENCE:
            data = _require_dict_payload(phase, payload)
            return validate_technology_readiness_output(phase, data), _field_paths_for_payload(phase, data)

        if phase == "report":
            if isinstance(payload, dict):
                report_text = payload.get("report")
                if not isinstance(report_text, str):
                    raise HTTPException(400, "report payload must contain a string field named report")
                return report_text, ["report"]
            if not isinstance(payload, str):
                raise HTTPException(400, "report payload must be a string or an object with a report field")
            return payload, ["report"]
    except HTTPException:
        raise
    except (ValidationError, TypeError, ValueError) as exc:
        raise HTTPException(400, f"Invalid {phase} payload: {exc}") from exc

    raise HTTPException(400, f"Unsupported editable phase: {phase}")


def _apply_phase_output(state: ProjectState, phase: str, validated) -> None:
    if phase == "classify":
        state.classify = validated
    elif phase == "hypotheses":
        state.hypotheses = validated
    elif phase == "gauntlet":
        state.gauntlet = validated
    elif phase == "audit":
        state.audit = validated
        state.audit_raw = None
    elif phase == "strategy":
        state.strategy = validated
        state.strategy_raw = None
        state.det_scores = compute_det_scores(state.strategy)
    elif phase == "monitor":
        state.monitor = validated
    elif phase == "sqi":
        state.sqi = validated
    elif phase in TECHNOLOGY_READINESS_PHASE_SEQUENCE:
        setattr(state, phase, validated)
    elif phase == "report":
        state.report = validated


def _finalize_phase_output_edit(state: ProjectState, phase: str) -> None:
    state.phase_status[phase] = PhaseStatus.COMPLETED
    if phase == "hypotheses":
        state.sealed = True
        state.seal_date = datetime.now().date().isoformat()
    if phase == "report":
        # An operator-edited report is still a finalized report, so the same
        # deterministic guarantees apply to it.
        decision_integrity.apply_decision_integrity(state)
        prediction_ledger.apply_prediction_ledger(state)
    record_gate_confidence(state, phase)
    state.phase_summaries[phase] = summarize_phase_output(phase, state)


def _log_operator_edit(
    state: ProjectState,
    section: str,
    changed_field_paths: list[str],
    invalidated_phases: list[str],
) -> None:
    from policy import log_policy_event

    log_policy_event(state, "operator_state_edit", {
        "section": section,
        "changed_field_paths": changed_field_paths,
        "invalidated_phases": invalidated_phases,
        "edited_by": "operator",
    })


def _analysis_pending_phase_for_import(state: ProjectState) -> str:
    for phase in reversed(get_workflow_phase_sequence(getattr(state, "project_type", "strategic_audit"))):
        if _phase_has_material_output(state, phase):
            return phase
    return ""


def _log_connector_import(state: ProjectState, req: CSVImportRequest, result) -> None:
    from policy import log_policy_event

    pending_phase = _analysis_pending_phase_for_import(state)
    log_policy_event(state, "connector_import", {
        "connector": "csv",
        "filename": req.filename,
        "source_ref": req.source_ref or f"{state.project_id}:{req.filename}",
        "imported_by": req.actor,
        "dry_run": req.dry_run,
        "row_count": result.row_count,
        "imported_rows": result.imported_rows,
        "skipped_rows": result.skipped_rows,
        "evidence_count": len(result.evidence),
        "signal_count": len(result.signals),
        "warning_count": len(result.warnings),
        "row_issue_count": len(result.row_issues),
        "checksum": result.checksum,
        "unknown_columns": list(result.unknown_columns),
        "mapped_columns": list(result.mapped_columns),
        "analysis_pending": bool(pending_phase),
        "analysis_pending_phase": pending_phase,
    })


def _parse_upload_mapping_json(mapping_json: str) -> list[CSVColumnMappingSpec]:
    raw = (mapping_json or "").strip()
    if not raw:
        return []
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(400, f"mapping_json is invalid JSON: {exc.msg}") from exc
    if not isinstance(payload, list):
        raise HTTPException(400, "mapping_json must be a JSON array")
    try:
        return [CSVColumnMappingSpec(**item) for item in payload]
    except (TypeError, ValidationError, ValueError) as exc:
        raise HTTPException(400, f"mapping_json is invalid: {exc}") from exc


def _log_uploaded_file_event(state: ProjectState, *, result, actor: str, import_mode: str) -> None:
    pending_phase = _analysis_pending_phase_for_import(state)
    _log_knowledge_event(
        state,
        "uploaded_file_ingested",
        {
            "file_id": result.manifest.file_id,
            "source_id": result.manifest.source_id,
            "filename": result.manifest.filename,
            "uploaded_by": actor,
            "role": result.manifest.role.value if hasattr(result.manifest.role, "value") else str(result.manifest.role),
            "parser_kind": result.manifest.parser_kind,
            "import_mode": import_mode,
            "knowledge_item_count": result.manifest.parse_summary.knowledge_item_count,
            "evidence_count": result.manifest.parse_summary.evidence_count,
            "signal_count": result.manifest.parse_summary.signal_count,
            "analysis_pending": bool(pending_phase),
            "analysis_pending_phase": pending_phase,
        },
    )


def _log_knowledge_event(state: ProjectState, event_type: str, details: dict[str, Any]) -> None:
    state.policy_audit_log.append(
        {
            "ts": datetime.now().timestamp(),
            "event_type": event_type,
            "phase": state.current_phase,
            "details": details,
        }
    )


async def _safe_mark_workflow_run(mark_func, *args, **kwargs) -> None:
    try:
        await mark_func(*args, **kwargs)
    except Exception:
        logger.error("Unable to update workflow run state", exc_info=True)


async def _drain_workflow_queue(max_jobs: int = 1):
    for _ in range(max(1, int(max_jobs or 1))):
        try:
            job = await workflow_queue.claim_next_workflow_job()
        except workflow_queue.WorkflowQueueError:
            logger.error("Unable to claim workflow queue job", exc_info=True)
            return
        if job is None:
            return
        await _execute_workflow_job(job)


async def _execute_workflow_job(job: workflow_queue.WorkflowJobRecord):
    running.add(job.project_id)
    try:
        await _run_workflow(job.project_id, job.run_id, job_id=job.job_id)
        record = await workflow_run_state.get_workflow_run(job.run_id)
        # run_state closes the job and its run in a single transaction. Never
        # compensate a failed commit by writing just one of those records.
        if record and record.status in workflow_run_state.TERMINAL_RUN_STATUSES:
            return
        await _safe_mark_workflow_run(
            workflow_run_state.mark_run_failed,
            job.run_id,
            error="Workflow job finished without a terminal run state.",
        )
    except Exception as exc:
        logger.error("Workflow queue job failed unexpectedly", exc_info=True)
        await _safe_mark_workflow_run(workflow_run_state.mark_run_failed, job.run_id, error=exc)
    finally:
        running.discard(job.project_id)


def _workflow_incomplete_error_summary(final_state: ProjectState, current_phase: str) -> str:
    phase = final_state.current_phase or current_phase or "unknown"
    detail = _phase_failure_detail(final_state, phase)
    if detail is None:
        for candidate, status in final_state.phase_status.items():
            if status == PhaseStatus.FAILED:
                detail = _phase_failure_detail(final_state, candidate)
                if detail is not None:
                    phase = candidate
                    break
    if detail is not None:
        detail_phase = _phase_failure_detail_value(detail, "phase") or phase
        message = _phase_failure_detail_value(detail, "message")
        category = _phase_failure_detail_value(detail, "category")
        if message:
            diagnostic = f"{category}: {message}" if category else message
            return f"Workflow stopped before completion at phase {detail_phase}: {diagnostic}"
    return f"Workflow stopped before completion at phase {phase}."


def _phase_failure_detail(final_state: ProjectState, phase: str):
    return (getattr(final_state, "phase_failure_details", None) or {}).get(phase)


def _phase_failure_detail_value(detail, key: str) -> str:
    if isinstance(detail, dict):
        return str(detail.get(key) or "")
    return str(getattr(detail, key, "") or "")


async def _run_workflow(project_id: str, run_id: str | None = None, *, job_id: str = "", web=None):
    """Bind telemetry and write ownership to the same worker task."""
    async with telemetry_scope(
        entry_point=ENTRY_POINT_API_WORKFLOW_RUN,
        project_id=project_id,
        run_id=run_id or "",
        job_id=job_id,
    ):
        async with workflow_run_state.workflow_owner(run_id, project_id):
            await _run_workflow_sequence_for_run(project_id, run_id, **({"web": web} if web else {}))


async def _current_generation_id(state: ProjectState) -> str | None:
    pool = await store._project_pool()
    if pool is None:
        return None
    coherence_ready = await state_coherence.schema_available(pool)
    if store.DATABASE_URL and not coherence_ready:
        raise state_coherence.StateCoherenceError(
            "v64 decision-state coherence migration is required"
        )
    if not coherence_ready:
        return None
    current = await state_coherence.current_generation(
        pool,
        state.project_id,
        state_coherence.primary_decision_id(state),
    )
    return str(current["id"]) if current is not None else None


async def _save_checkpoint(state: ProjectState, expected_base: str | None) -> None:
    if store.DATABASE_URL and is_workflow_complete(state):
        await store.save(state, pending_acceptance={
            "base": expected_base,
            "snapshot": state_coherence.effective_input_identity(state).snapshot_id,
            "workflow": state_coherence.workflow_fingerprint(state, code_version=APP_VERSION),
        })
    else:
        await store.save(state, checkpoint=True)


def _has_acceptance_receipt(state: ProjectState) -> bool:
    receipt = state._pending_acceptance
    return bool(
        receipt and "base" in receipt
        and receipt.get("snapshot") == state.effective_input_snapshot_id
        and receipt.get("workflow") == state_coherence.workflow_fingerprint(state, code_version=APP_VERSION)
        and state_coherence.is_complete_analysis(state)
    )


async def _retry_completed_analysis(state: ProjectState) -> None:
    """POST /run may finish a pending acceptance, never rerun its phases."""
    if not _has_acceptance_receipt(state):
        raise HTTPException(409, "Analysis not accepted. Review the input and completed phases.")
    receipt = state._pending_acceptance
    pool = await store._project_pool()
    current = await state_coherence.current_generation(
        pool, state.project_id, state_coherence.primary_decision_id(state)
    )
    if current and state_coherence.matches_interrupted_promotion(current, state, receipt):
        # Promotion committed but saving the working copy failed. Rebind
        # the exact accepted result instead of creating a duplicate.
        state.analysis_generation_id = str(current["id"])
        await store.save(state, rebind=True)
    elif (str(current["id"]) if current else None) == receipt["base"]:
        await _accept_completed_analysis(state, receipt["base"])
    else:
        raise HTTPException(409, "The accepted analysis changed. Review the pending result.")
    if not state.analysis_generation_id:
        raise HTTPException(409, "The input changed during acceptance. Review the pending result.")


async def _accept_completed_analysis(
    state: ProjectState,
    expected_base_generation_id: str | None,
) -> None:
    """Validate and atomically accept one explicitly requested completed run."""
    pool = await store._project_pool()
    if pool is None:
        await store.save(state)
        return
    coherence_ready = await state_coherence.schema_available(pool)
    if store.DATABASE_URL and not coherence_ready:
        raise state_coherence.StateCoherenceError(
            "v64 decision-state coherence migration is required"
        )
    if not coherence_ready:
        await store.save(state)
        return
    candidate = await state_coherence.create_candidate(
        pool,
        state,
        workflow_identity=state_coherence.workflow_fingerprint(
            state, code_version=APP_VERSION
        ),
        expected_base_generation_id=expected_base_generation_id,
    )
    try:
        await state_coherence.validate_candidate(pool, candidate.generation_id)
        state.analysis_generation_id = candidate.generation_id
        state.effective_input_snapshot_id = candidate.snapshot_id
        await store.save(state, promotion=candidate)
    except Exception:
        try:
            await state_coherence.abandon_candidate(
                pool, candidate.generation_id, failed=True
            )
        except state_coherence.StateCoherenceError:
            # A lost commit acknowledgement may hide a successful transaction.
            # Never demote an already accepted generation.
            pass
        state.analysis_generation_id = ""
        raise


async def _run_workflow_sequence_for_run(project_id: str, run_id: str | None = None, *, web=None):
    current_phase = ""
    try:
        state = await store.load(project_id)
        if not state:
            logger.error(f"Project {project_id} vanished before run")
            if run_id:
                await _safe_mark_workflow_run(
                    workflow_run_state.mark_run_failed,
                    run_id,
                    error="Project vanished before workflow execution started.",
                )
            return
        if store.light_home():
            if web and not state.confidential and web[:2] == (state._edit_revision, state.brief):
                state._web_limit = web[2]
            elapsed = state.budget_consumed.get("light_elapsed_seconds", 0)
            state.budget_consumed["wall_clock_started_at"] = time.monotonic() - elapsed
        current_phase = state.current_phase or ""
        if run_id:
            # Recovery may have closed the run after the job was claimed.
            started = await workflow_run_state.mark_run_running(run_id, current_phase=current_phase)
            if started is None:
                return
        expected_base_generation_id = await _current_generation_id(state)
        state.analysis_generation_id = ""

        async def require_active_run() -> None:
            # A phase may outlive its run. Stop at this boundary instead of
            # writing its output over a replacement or starting another phase.
            if run_id and await workflow_run_state.mark_run_phase(run_id, current_phase) is None:
                raise workflow_run_state.WorkflowRunStateError("Workflow run is no longer active.")

        # Only this run's unsettled delta. A run may span many paid phases.
        usage = dict(_new_usage(run_id), batch=0) if run_id else None
        state._phase_usage = usage

        async def persist_workflow_state(updated_state: ProjectState) -> None:
            nonlocal current_phase
            current_phase = updated_state.current_phase or current_phase
            await require_active_run()
            if usage and usage["llm_call_count"]:
                from policy import log_policy_event
                # The receipt and the updated budget commit together. If the
                # acknowledgement is lost, settlement finds the receipt.
                log_policy_event(updated_state, "workflow_usage_saved", dict(usage))
            await _save_checkpoint(updated_state, expected_base_generation_id)
            if usage and usage["llm_call_count"]:
                usage.update(_new_usage(run_id), batch=usage["batch"] + 1)

        try:
            with observability.trace_phase(project_id, "full_workflow", {"trigger": "api"}):
                final_state = await run_workflow_sequence(state, persist_state=persist_workflow_state)
        finally:
            state._phase_usage = None
            if usage:
                await _settle_interrupted_usage(project_id, usage)
        current_phase = final_state.current_phase or current_phase
        if is_workflow_complete(final_state):
            await require_active_run()
            await _accept_completed_analysis(final_state, expected_base_generation_id)
            if run_id:
                await _safe_mark_workflow_run(
                    workflow_run_state.mark_run_succeeded,
                    run_id,
                    current_phase=current_phase,
                )
            logger.info(f"✅ Workflow complete: {project_id}")
        else:
            if run_id:
                await _safe_mark_workflow_run(
                    workflow_run_state.mark_run_failed,
                    run_id,
                    error=_workflow_incomplete_error_summary(final_state, current_phase),
                    current_phase=current_phase,
                )
            logger.warning(
                f"Workflow stopped before completion: {project_id} "
                f"(current_phase={final_state.current_phase}, "
                f"status={final_state.phase_status.get(final_state.current_phase)})"
            )
    except Exception as e:
        logger.error(f"❌ Workflow failed: {e}", exc_info=True)
        if run_id:
            await _safe_mark_workflow_run(
                workflow_run_state.mark_run_failed,
                run_id,
                error=e,
                current_phase=current_phase,
            )
    finally:
        running.discard(project_id)


def _to_response(s: ProjectState) -> ProjectResponse:
    return ProjectResponse(
        project_id=s.project_id,
        name=s.project_name,
        current_phase=s.current_phase,
        phase_status={k: v.value if hasattr(v, 'value') else str(v) for k, v in s.phase_status.items()},
        project_type=s.project_type,
        classify_domain=s.classify.domain if s.classify else None,
        hypothesis_count=len(s.hypotheses or []),
        strategy_count=len(s.strategy.strategies) if s.strategy else 0,
        sqi_score=s.sqi.sqi_overall if s.sqi else None,
        det_score=s.det_scores.overall if s.det_scores else None,
        brier_score=s.brier_score,
        reentry_count=len(s.reentry_triggers_fired),
    )


def _clarification_response(
    state: ProjectState,
    *,
    cycle: ClarificationCycle | None = None,
    answer: ClarificationAnswer | None = None,
) -> dict[str, Any]:
    latest = latest_clarification_cycle(state)
    derived_summary = build_clarification_summary(state)
    all_questions = [
        question
        for existing_cycle in state.clarification_cycles
        for question in existing_cycle.questions
    ]
    status_counts = {
        status.value: sum(
            1
            for question in all_questions
            if (question.status.value if hasattr(question.status, "value") else str(question.status)) == status.value
        )
        for status in ClarificationStatus
    }
    payload: dict[str, Any] = {
        "project_id": state.project_id,
        "cycles": [existing_cycle.model_dump(mode="json") for existing_cycle in state.clarification_cycles],
        "latest_cycle": latest.model_dump(mode="json") if latest else None,
        "open_questions": [
            question.model_dump(mode="json")
            for question in open_clarification_questions(state)
        ],
        "answers": [existing_answer.model_dump(mode="json") for existing_answer in state.clarification_answers],
        "status_counts": status_counts,
        "summary": latest.summary if latest else "No clarification cycle generated yet.",
        "derived_summary": derived_summary.model_dump(mode="json"),
        "review_rows": [row.model_dump(mode="json") for row in derived_summary.review_rows],
    }
    if cycle is not None:
        payload["cycle"] = cycle.model_dump(mode="json")
    if answer is not None:
        payload["answer"] = answer.model_dump(mode="json")
    return payload
