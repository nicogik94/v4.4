"""
v4 MAS — Persistent Project Store
Replaces the in-memory `projects: dict` in api.py with a PostgreSQL-backed store.
Uses the existing `projects` table from sql/init.sql plus a new `state_snapshots` table
that holds the full ProjectState as JSONB. Operator edits and checkpoints serialize on the same project row.

V4_LIGHT_HOME selects a single-owner SQLite workspace without DATABASE_URL.
In-memory storage is only for a deliberately unconfigured database. A configured
project store must not acknowledge an operation while PostgreSQL is unavailable.
"""
from copy import deepcopy
import os
import json
import logging
from contextlib import asynccontextmanager, closing, contextmanager
from typing import Optional
from datetime import date, datetime, timezone
from pathlib import Path
import asyncio
import hashlib
import sqlite3
import time

from state import PhaseStatus, ProjectState
from decision_objects import ensure_decision_objects
from state_coherence import (
    AnalysisGenerationIdentity,
    analysis_state_sha256,
    effective_input_identity,
    primary_decision_id,
    promote_on_connection,
    bind_effective_input,
    bootstrap_current_analysis,
    is_complete_analysis,
    schema_available,
    schema_available_conn,
)

logger = logging.getLogger(__name__)

DATABASE_URL = os.getenv("DATABASE_URL", "")

_pool = None
_mem: dict[str, ProjectState] = {}  # Detached snapshots for the in-memory backend only


async def _get_pool():
    global _pool
    if _pool is not None:
        return _pool
    if not DATABASE_URL:
        return None
    try:
        import asyncpg
        _pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=10)
        async with _pool.acquire() as conn:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS state_snapshots (
                    project_id UUID PRIMARY KEY,
                    state_json JSONB NOT NULL,
                    version INT NOT NULL DEFAULT 1,
                    updated_at TIMESTAMPTZ DEFAULT NOW()
                )
            """)
        logger.info("Project store: PostgreSQL persistence active")
        return _pool
    except Exception as e:
        logger.warning("Project store unavailable (%s)", type(e).__name__)
        return None


class ProjectWriteConflict(RuntimeError):
    """A detached writer missed a newer non-control snapshot."""


class ProjectStoreUnavailable(RuntimeError):
    """A configured database cannot be replaced by process-local state."""


def light_home() -> Path | None:
    """Only the lightweight launcher opts in. Never mask a configured PG failure."""
    root = os.environ.get("V4_LIGHT_HOME")
    if DATABASE_URL or not root:
        return None
    path = Path(root)
    if not path.is_absolute():
        raise ProjectStoreUnavailable("The light data directory must be absolute.")
    return path


@contextmanager
def light_db(*, write: bool = False):
    """A short transaction. Never hold a write lock across a provider call."""
    home = light_home()
    if not home or _light_owner != home:
        raise ProjectStoreUnavailable("Light storage has not been opened.")
    try:
        uri = (home / "v4.sqlite3").as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
    except sqlite3.Error as exc:
        raise ProjectStoreUnavailable("Light storage is unavailable.") from exc


_light_owner: Path | None = None


def _initialize_light(home: Path) -> None:
    with closing(sqlite3.connect(home / "v4.sqlite3")) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY, snapshot TEXT NOT NULL, updated INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS files (
                project_id TEXT REFERENCES projects(id) ON DELETE CASCADE,
                file_id TEXT NOT NULL, sha256 TEXT NOT NULL, content BLOB NOT NULL,
                PRIMARY KEY (project_id, file_id)
            );
            CREATE TABLE IF NOT EXISTS runs (
                run_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                status TEXT NOT NULL, current_phase TEXT NOT NULL, created_at TEXT NOT NULL,
                started_at TEXT, finished_at TEXT, heartbeat_at TEXT NOT NULL,
                error_summary TEXT NOT NULL, code_version TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_active_run
                ON runs(project_id) WHERE status IN ('queued', 'running');
            CREATE TABLE IF NOT EXISTS prediction_ledgers (
                project_id TEXT PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
                entries TEXT NOT NULL
            );
        """)
        # We hold the process lease. No previous worker can still own these runs.
        with db:
            now = datetime.now(timezone.utc).isoformat()
            active = db.execute(
                "SELECT project_id, snapshot FROM runs JOIN projects ON projects.id = runs.project_id "
                "WHERE status IN ('queued','running')"
            ).fetchall()
            for project_id, raw in active:
                fields = json.loads(raw)
                for key, status in fields.get("phase_status", {}).items():
                    if status == PhaseStatus.RUNNING:
                        fields["phase_status"][key] = PhaseStatus.FAILED.value
                fields["_edit_revision"] = fields.get("_edit_revision", 0) + 1
                db.execute("UPDATE projects SET snapshot = ? WHERE id = ?", (json.dumps(fields), project_id))
            db.execute(
                "UPDATE runs SET status='failed', finished_at=?, error_summary='Interrupted by shutdown' "
                "WHERE status IN ('queued','running')", (now,),
            )


def backup_light(*, refresh: bool = False) -> None:
    """Use SQLite's snapshot API, publish atomically, then keep seven daily files."""
    home = light_home()
    if not home or _light_owner != home:
        return
    output = home / "backups"
    output.mkdir(exist_ok=True)
    destination = output / f"v4-{date.today().isoformat()}.sqlite3"
    if not refresh and destination.exists():
        return
    temporary = destination.with_suffix(".pending")
    try:
        with closing(sqlite3.connect((home / "v4.sqlite3").as_uri() + "?mode=ro", uri=True)) as source:
            if not source.execute("SELECT 1 FROM projects LIMIT 1").fetchone():
                return
            with closing(sqlite3.connect(temporary)) as copy:
                source.backup(copy)
                if copy.execute("PRAGMA quick_check").fetchone() != ("ok",):
                    raise sqlite3.DatabaseError("Invalid light backup.")
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)
    backups = sorted(output.glob("v4-[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].sqlite3"))
    for old in backups[:-7]:
        old.unlink()


async def _daily_backups(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.to_thread(backup_light)
        except (OSError, sqlite3.Error):
            logger.warning("Daily light backup failed. Check disk space and permissions.")
        try:
            await asyncio.wait_for(stop.wait(), timeout=3600)
        except TimeoutError:
            pass


@asynccontextmanager
async def light_session():
    global _light_owner
    home = light_home()
    if not home:
        yield
        return
    home.mkdir(parents=True, exist_ok=True)
    # A separate SQLite lock is released by Windows even on power loss. It
    # does not lock the project database during a run or between requests.
    with closing(sqlite3.connect(home / "owner.lock", timeout=0)) as lease:
        try:
            lease.execute("BEGIN EXCLUSIVE")
            _initialize_light(home)
        except sqlite3.Error as exc:
            raise ProjectStoreUnavailable("Cannot open the light database exclusively.") from exc
        _light_owner = home
        stop = asyncio.Event()
        task = asyncio.create_task(_daily_backups(stop))
        try:
            yield
        finally:
            stop.set()
            try:
                await task
                await asyncio.to_thread(backup_light, refresh=True)
            except (OSError, sqlite3.Error):
                logger.warning("Light backup failed. Check disk space and permissions.")
            finally:
                _light_owner = None


def _light_read(db, project_id: str) -> dict | None:
    row = db.execute("SELECT snapshot FROM projects WHERE id = ?", (project_id,)).fetchone()
    return json.loads(row[0]) if row else None


def reserve_light_attempt(state: ProjectState, cost: float, *, web_review=None) -> None:
    """Hold the maximum outstanding cost before I/O without inventing usage.

    The next checkpoint replaces this disk-only hold with the worker's measured
    usage and any still-uncertain amount. A power loss preserves the hold.
    """
    with light_db(write=True) as db:
        fields = _light_read(db, state.project_id)
        if not fields or fields.get("_edit_revision") != state._edit_revision:
            raise ProjectWriteConflict("Project changed before dispatch.")
        if web_review is not None:
            # Atomic single-use marker survives process loss even if no response
            # was recorded. A restart cannot issue another tool-enabled turn.
            if (state.confidential or fields.get("confidential") is not False
                    or fields.get("web_review") or fields.get("brief") != state.brief
                    or state._web_limit != web_review.limit or state.web_review is not None):
                raise ProjectWriteConflict("Web review is not available.")
            fields["web_review"] = web_review.model_dump(mode="json")
        consumed = fields["budget_consumed"]
        confirmed = state.budget_consumed.get("total_cost_usd", 0.0)
        ceiling = confirmed + cost
        if not 0 < ceiling <= fields["budget_caps"]["max_total_cost_usd"]:
            raise ProjectWriteConflict("Budget changed before dispatch.")
        consumed["light_reserve_usd"] = max(0, ceiling - consumed["total_cost_usd"])
        db.execute("UPDATE projects SET snapshot=? WHERE id=?",
                   (json.dumps(fields, ensure_ascii=False, allow_nan=False), state.project_id))


def _light_write(db, state: ProjectState, *, controls_only: bool = False) -> None:
    payload = state.model_dump(mode="json")
    # Monotonic timestamps cannot be compared after a reboot. Persist only
    # cumulative working time, excluding the wait for an operator to resume.
    usage = payload["budget_consumed"]
    if usage.get("wall_clock_started_at") is not None:
        usage["light_elapsed_seconds"] = max(0.0, time.monotonic() - usage["wall_clock_started_at"])
        usage["wall_clock_started_at"] = None
    revision = state._edit_revision + int(not controls_only)
    payload["_edit_revision"] = revision
    db.execute(
        "INSERT INTO projects(id, snapshot, updated) VALUES (?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET snapshot=excluded.snapshot, updated=excluded.updated",
        (state.project_id, json.dumps(payload, ensure_ascii=False, allow_nan=False), time.time_ns()),
    )
    if controls_only:
        return
    stored = dict(db.execute("SELECT file_id, sha256 FROM files WHERE project_id=?", (state.project_id,)))
    for file in state.knowledge_layer.uploaded_files if state.knowledge_layer else ():
        checksum = stored.pop(file.file_id, None)
        if checksum is None:
            data = state._pending_uploads.get(file.file_id)
            if data is None or hashlib.sha256(data).hexdigest() != file.checksum_sha256:
                raise ProjectWriteConflict("Missing upload bytes.")
            db.execute("INSERT INTO files VALUES (?, ?, ?, ?)",
                       (state.project_id, file.file_id, file.checksum_sha256, data))
        elif checksum != file.checksum_sha256:
            raise ProjectWriteConflict("Upload checksum changed.")
    db.executemany("DELETE FROM files WHERE project_id=? AND file_id=?",
                   ((state.project_id, file_id) for file_id in stored))


def _save_light(state: ProjectState, checkpoint: bool) -> None:
    with light_db(write=True) as db:
        fields = _light_read(db, state.project_id)
        if fields is None and state._stored_policy_events is not None:
            raise ProjectWriteConflict("This project was deleted.")
        if fields is not None:
            if state._stored_policy_events is None:
                raise ProjectWriteConflict("This project already exists.")
            _merge_operator_controls(state, fields)
        changed = checkpoint and state._analysis_input_changed
        result = _interrupted_checkpoint(_read_snapshot(fields), state) if changed else state
        _light_write(db, result)
    if changed:
        raise ProjectWriteConflict("Analysis input changed before checkpoint.")
    state._pending_uploads.clear()
    state._stored_policy_events = len(state.policy_audit_log)
    state._pending_failure_times.clear()
    state._edit_revision += 1


async def _project_pool():
    pool = await _get_pool()
    if pool is None and DATABASE_URL:
        raise ProjectStoreUnavailable("Project storage is unavailable.")
    return pool


def _legacy_analysis(state: ProjectState) -> bool:
    # A modern completed checkpoint already has an input identity. Its
    # generation can still be awaiting validation and explicit promotion.
    return (
        not state.effective_input_snapshot_id
        and not state.analysis_generation_id
        and is_complete_analysis(state)
    )


# These fields belong to the operator, whereas usage, phase outputs and
# worker audit events must survive a concurrent edit.
_OPERATOR_FIELDS = (
    "kill_switch_active", "kill_switch_reason", "kill_switch_triggered_by",
    "kill_switch_triggered_at", "budget_caps", "approvals_granted",
    "risk_classification", "risk_classification_rationale", "risk_classification_set_by",
    "phase_breakers",
)


def _merge_operator_controls(state: ProjectState, current: dict) -> None:
    """Insert newly committed events before this task's uncommitted suffix."""
    if current.get("_edit_revision", 0) != state._edit_revision:
        raise ProjectWriteConflict("Project changed. Reload before saving.")
    seen = state._stored_policy_events
    events = current.get("policy_audit_log", [])
    if seen is None or len(events) < seen or len(state.policy_audit_log) < seen:
        raise RuntimeError("Project policy history is inconsistent.")
    # A risk edit is both a live control and a change to the analysis input.
    # Keep the control immediately, but never attribute older output to it.
    risk = (state.risk_classification, state.risk_classification_rationale)
    for event in events[seen:]:
        if event.get("event_type") == "risk_classification_set":
            detail = event["details"]
            if (detail["classification"], detail["rationale"]) != risk:
                state._analysis_input_changed = True
    for key in _OPERATOR_FIELDS:
        if key in current:
            setattr(state, key, current[key])
    if (state.risk_classification, state.risk_classification_rationale) != risk:
        state._analysis_input_changed = True
    if state._analysis_input_changed:
        # Even an unrelated edit must not restore a generation revoked
        # while this detached writer was open, including a change back.
        state.analysis_generation_id = ""
        state._accepted_history = False
    if len(events) == seen:
        return
    for event in events[seen:]:
        if event.get("event_type") in ("manual_usage_reconciled", "workflow_usage_reconciled"):
            _add_usage(state, event["details"])
        if event.get("event_type") == "circuit_breaker_reset":
            details = event["details"]
            if details["reset_budget_failures"]:
                # A success in this working copy may already have cleared
                # the old streak. Count only failures after both boundaries.
                state._pending_failure_times = [
                    ts for ts in state._pending_failure_times if ts >= event["ts"]
                ]
                state.budget_consumed["consecutive_failures"] = len(state._pending_failure_times)
    state.policy_audit_log[seen:seen] = events[seen:]
    state._stored_policy_events = len(events)
    ensure_decision_objects(state, trigger="store.operator_controls")


async def _sync_controls(state: ProjectState, conn=None) -> dict | None:
    if state._stored_policy_events is None:
        return
    if conn is None:
        if light_home():
            with light_db() as db:
                fields = _light_read(db, state.project_id)
            if fields is None:
                raise ProjectWriteConflict("This project was deleted.")
            _merge_operator_controls(state, fields)
            return fields
        current = _mem.get(state.project_id)
        if current is None:
            raise RuntimeError("Project controls unavailable.")
        fields = {key: deepcopy(getattr(current, key)) for key in _OPERATOR_FIELDS}
        fields["policy_audit_log"] = deepcopy(current.policy_audit_log)
        fields["_edit_revision"] = current._edit_revision
    else:
        row = await conn.fetchrow(
            "SELECT state_json FROM state_snapshots WHERE project_id = $1::uuid",
            state.project_id,
        )
        if not row:
            raise RuntimeError("Project controls unavailable.")
        fields = json.loads(row["state_json"])
    _merge_operator_controls(state, fields)
    return fields


async def refresh_operator_controls(state: ProjectState) -> None:
    """Read the latest controls before authorizing a phase or provider attempt."""
    if state._stored_policy_events is None:
        return  # Offline phase inputs have no backing project.
    from runtime.run_state import lock_active_workflow, require_manual_phase_lease

    require_manual_phase_lease()
    pool = await _project_pool()
    if pool is None:
        await lock_active_workflow(None, state.project_id)
        await _sync_controls(state)
    else:
        async with pool.acquire() as conn, _transaction(conn):
            await lock_active_workflow(conn, state.project_id)
            await _sync_controls(state, conn)
    if state._analysis_input_changed:
        raise ProjectWriteConflict("Analysis input changed during execution.")


def _keeps_accepted_history(state: ProjectState, previous: dict | None) -> bool:
    """Carry provenance across presentation-only edits, never reconstruct it from STALE."""
    if (
        not previous or not state.report or state.analysis_generation_id or state._analysis_input_changed
        or state.phase_status.get("report") != PhaseStatus.STALE
        or previous.get("report") != state.report
        or not (previous.get("analysis_generation_id") or previous.get("_accepted_history") is True)
    ):
        return False
    # Compare with the authoritative row under the project lock. Language and
    # report mode are the only input differences allowed for a historical view.
    prior_display = state.model_copy(update={
        key: previous.get(key, getattr(state, key)) for key in ("output_language", "report_mode")
    })
    return effective_input_identity(prior_display).snapshot_id == previous.get("effective_input_snapshot_id")


async def _write_snapshot(
    conn, state: ProjectState, *, controls_only: bool = False,
    pending_acceptance: dict | None = None, previous: dict | None = None,
    run_id: str | None = None,
) -> None:
    coherence_ready = await schema_available_conn(conn)
    if DATABASE_URL and not coherence_ready:
        raise RuntimeError("v64 decision-state coherence migration is required")
    if coherence_ready and not (controls_only and _legacy_analysis(state) and not state._analysis_input_changed):
        await bind_effective_input(conn, state)
    payload = state.model_dump(mode="json")
    if controls_only and previous:
        run_id = previous.get("_running_run_id")
    if run_id and state.phase_status.get(state.current_phase) == PhaseStatus.RUNNING:
        payload["_running_run_id"] = run_id
    state._accepted_history = _keeps_accepted_history(state, previous)
    if state._accepted_history:
        payload["_accepted_history"] = True
    # The table version advances on every write including kill switches.
    # Keep the revision for conflicting full edits separate in the envelope.
    payload["_edit_revision"] = state._edit_revision + (0 if controls_only else 1)
    # Authorize a promotion retry only for a completed workflow checkpoint.
    # Normal edits drop the receipt. Pure controls preserve it unless they
    # changed the authoritative input (e.g. a new risk classification).
    if pending_acceptance and not state.analysis_generation_id and is_complete_analysis(state):
        if pending_acceptance["snapshot"] == state.effective_input_snapshot_id:
            receipt = dict(pending_acceptance)
            if "digest" not in receipt:
                receipt["digest"] = analysis_state_sha256(state)
            payload["_pending_acceptance"] = receipt
    await conn.execute("""
        INSERT INTO state_snapshots (project_id, state_json, version, updated_at)
        VALUES ($1::uuid, $2::jsonb, 1, NOW())
        ON CONFLICT (project_id) DO UPDATE
        SET state_json = EXCLUDED.state_json,
            version = state_snapshots.version + 1,
            updated_at = NOW()
    """, state.project_id, json.dumps(payload))


@asynccontextmanager
async def edit_operator_controls(project_id: str):
    """Read, edit and commit one authoritative snapshot. No provider I/O here."""
    pool = await _project_pool()
    if pool is None:
        if light_home():
            with light_db(write=True) as db:
                fields = _light_read(db, project_id)
                state = _read_snapshot(fields) if fields else None
                yield state
                if state is not None:
                    _light_write(db, state, controls_only=True)
            return
        current = _mem.get(project_id)
        if current is None:
            yield None
            return
        # The five edit handlers are synchronous inside this context.
        state = current.model_copy(deep=True)
        yield state
        state._stored_policy_events = len(state.policy_audit_log)
        _mem[project_id] = state
        return

    # Same lock order as save: project first, then snapshot. Read after
    # acquiring the lock so an operator never writes a stale cached phase.
    async with pool.acquire() as conn, _transaction(conn):
        await conn.execute(
            "UPDATE projects SET updated_at = NOW() WHERE id = $1::uuid", project_id
        )
        raw = await conn.fetchval(
            "SELECT state_json FROM state_snapshots WHERE project_id = $1::uuid FOR UPDATE",
            project_id,
        )
        if not raw:
            yield None
            return
        fields = json.loads(raw)
        state = _read_snapshot(fields)
        prior_risk = (state.risk_classification, state.risk_classification_rationale)
        yield state
        # Leave legacy bootstrap available for a pure stop/budget edit, but
        # never let a first risk edit bootstrap the old report under new inputs.
        state._analysis_input_changed = prior_risk != (
            state.risk_classification, state.risk_classification_rationale
        )
        await _write_snapshot(
            conn, state, controls_only=True, previous=fields,
            pending_acceptance=fields.get("_pending_acceptance"),
        )
    _mem.pop(project_id, None)


def _add_usage(state: ProjectState, usage: dict) -> None:
    for key in ("total_tokens", "total_cost_usd", "llm_call_count"):
        state.budget_consumed[key] = state.budget_consumed.get(key, 0) + usage[key]


async def reconcile_usage(project_id: str, usage: dict) -> None:
    """Settle only an unacknowledged batch, never an obsolete writer's outputs."""
    if not usage["llm_call_count"]:
        return
    from policy import log_policy_event

    async with edit_operator_controls(project_id) as current:
        if current is None:
            raise ProjectWriteConflict("Cannot reconcile a missing project.")
        kind = "workflow" if "batch" in usage else "manual"
        receipts = (f"{kind}_usage_saved", f"{kind}_usage_reconciled")
        if any(
            event.get("event_type") in receipts
            and event["details"]["run_id"] == usage["run_id"]
            and event["details"].get("batch") == usage.get("batch")
            for event in reversed(current.policy_audit_log)
        ):
            return
        _add_usage(current, usage)
        log_policy_event(current, f"{kind}_usage_reconciled", dict(usage))


def _interrupted_checkpoint(current: ProjectState, attempt: ProjectState) -> ProjectState:
    """Retain charges and audit facts, never relabel a result with a later input."""
    current.policy_audit_log = attempt.policy_audit_log
    current.budget_consumed = attempt.budget_consumed
    phase = current.current_phase
    if current.phase_status.get(phase) == PhaseStatus.RUNNING:
        current.phase_status[phase] = PhaseStatus.FAILED
    current.analysis_generation_id = ""
    current._pending_acceptance = None
    return current


async def save(
    state: ProjectState, *, pending_acceptance: dict | None = None,
    promotion: AnalysisGenerationIdentity | None = None, checkpoint: bool = False, rebind: bool = False,
) -> None:
    from runtime.run_state import lock_active_workflow

    pool = await _project_pool()
    if pool is None:
        await lock_active_workflow(None, state.project_id)
        if light_home():
            _save_light(state, checkpoint or pending_acceptance is not None)
            return
        await _sync_controls(state)
        changed = checkpoint and state._analysis_input_changed
        result = _interrupted_checkpoint(_mem[state.project_id].model_copy(deep=True), state) if changed else state
        result._stored_policy_events = len(result.policy_audit_log)
        result._pending_failure_times.clear()
        result._edit_revision += 1
        _mem[state.project_id] = result.model_copy(deep=True)
        _mem[state.project_id]._phase_usage = None
        if changed:
            raise ProjectWriteConflict("Analysis input changed before checkpoint.")
        return
    async with pool.acquire() as conn:
        async with _transaction(conn):
            run_id = await lock_active_workflow(conn, state.project_id)
            # Ensure the FK-parent row in projects exists so that outcomes,
            # decision_events, approvals, and policy_decisions INSERTs succeed.
            await conn.execute("""
                INSERT INTO projects (id, name, brief, data, current_phase, status, created_at, updated_at)
                VALUES ($1::uuid, $2, $3, $4, $5, 'active', $6::timestamptz, NOW())
                ON CONFLICT (id) DO UPDATE
                SET name          = EXCLUDED.name,
                    brief         = EXCLUDED.brief,
                    current_phase = EXCLUDED.current_phase,
                    updated_at    = NOW()
            """, state.project_id, state.project_name, state.brief,
                 state.data, state.current_phase,
                 state.created_at)
            fields = await _sync_controls(state, conn)
            if rebind:
                generation = await conn.fetchval(
                    "SELECT generation_id FROM current_analysis_generations "
                    "WHERE project_id = $1::uuid AND decision_id = $2 FOR UPDATE",
                    state.project_id, primary_decision_id(state),
                )
                if state._analysis_input_changed or str(generation) != state.analysis_generation_id:
                    raise ProjectWriteConflict("Acceptance changed during recovery.")
            if promotion is not None:
                # The parent row above serializes all snapshot writers. Check
                # BOTH identities before changing currentness, in the very
                # transaction that persists the working copy's new binding.
                if (
                    not fields or state._analysis_input_changed
                    or promotion.project_id != state.project_id
                    or promotion.generation_id != state.analysis_generation_id
                    or promotion.snapshot_id != fields.get("effective_input_snapshot_id")
                    or promotion.snapshot_id != effective_input_identity(state).snapshot_id
                ):
                    raise ProjectWriteConflict("Analysis input changed before acceptance.")
                await promote_on_connection(
                    conn, promotion.generation_id, promotion.expected_base_generation_id
                )
            changed = (checkpoint or pending_acceptance is not None) and state._analysis_input_changed
            if changed:
                current = _interrupted_checkpoint(_read_snapshot(fields), state)
                await _write_snapshot(conn, current)
            else:
                await _write_snapshot(
                    conn, state, pending_acceptance=pending_acceptance, previous=fields, run_id=run_id
                )
    if changed:
        raise ProjectWriteConflict("Analysis input changed before checkpoint.")
    state._edit_revision += 1
    state._pending_failure_times.clear()
    state._pending_acceptance = None
    state._stored_policy_events = len(state.policy_audit_log)
    _mem.pop(state.project_id, None)


async def close_failed_phases(conn, run_ids: list) -> None:
    """Finish the exact running phase even if its process never comes back."""
    if not await conn.fetchval("SELECT to_regclass('state_snapshots') IS NOT NULL"):
        return
    # Modify the durable row in place. Never replace operator edits or a
    # newer phase from a detached worker's copy. Older, unmarked rows do
    # not prove ownership and must not be rewritten by age alone.
    await conn.execute(
        """
        UPDATE state_snapshots s
        SET state_json = jsonb_set(
                s.state_json - '_running_run_id',
                ARRAY['phase_status', s.state_json->>'current_phase'], '"failed"'
            ) || jsonb_build_object('_edit_revision',
                    COALESCE((s.state_json->>'_edit_revision')::bigint, 0) + 1),
            version = s.version + 1, updated_at = NOW()
        FROM workflow_runs r
        WHERE r.run_id = ANY($1::uuid[]) AND r.status = 'failed'
          AND r.project_id = s.project_id::text
          AND s.state_json->>'_running_run_id' = r.run_id::text
          AND s.state_json->'phase_status'->>(s.state_json->>'current_phase') = 'running'
        """,
        run_ids,
    )


def _read_snapshot(fields: dict) -> ProjectState:
    state = ProjectState.model_validate(fields)
    state._edit_revision = fields.get("_edit_revision", 0)
    state._pending_acceptance = fields.get("_pending_acceptance")
    state._accepted_history = fields.get("_accepted_history") is True
    state._stored_policy_events = len(state.policy_audit_log)
    return state


async def load(project_id: str) -> Optional[ProjectState]:
    """Return an independent working copy. Other processes can edit controls."""
    if light_home():
        with light_db() as db:
            fields = _light_read(db, project_id)
        if not fields:
            return None
        state = _read_snapshot(fields)
        ensure_decision_objects(state, trigger="store.load:sqlite")
        return state
    if not DATABASE_URL and project_id in _mem:
        state = _mem[project_id].model_copy(deep=True)
        state._stored_policy_events = len(state.policy_audit_log)
        ensure_decision_objects(state, trigger="store.load:mem")
        return state
    pool = await _project_pool()
    if pool is None:
        return None
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT state_json FROM state_snapshots WHERE project_id = $1::uuid",
            project_id,
        )
    if not row:
        return None
    coherence_ready = await schema_available(pool)
    if DATABASE_URL and not coherence_ready:
        raise RuntimeError("v64 decision-state coherence migration is required")
    state = _read_snapshot(json.loads(row["state_json"]))
    ensure_decision_objects(state, trigger="store.load:db")
    if coherence_ready and _legacy_analysis(state):
        generation_id = await bootstrap_current_analysis(pool, state)
        if generation_id:
            state.analysis_generation_id = generation_id
            await save(state)
    return state


async def list_all() -> list[ProjectState]:
    pool = await _project_pool()
    if pool is None:
        if light_home():
            with light_db() as db:
                states = [_read_snapshot(json.loads(row[0])) for row in
                          db.execute("SELECT snapshot FROM projects ORDER BY updated DESC")]
            for state in states:
                ensure_decision_objects(state, trigger="store.list_all:sqlite")
            return states
        states = [item.model_copy(deep=True) for item in _mem.values()]
        for state in states:
            state._stored_policy_events = len(state.policy_audit_log)
            ensure_decision_objects(state, trigger="store.list_all:mem")
        return states
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT state_json FROM state_snapshots ORDER BY updated_at DESC LIMIT 200"
        )
    coherence_ready = await schema_available(pool)
    if DATABASE_URL and not coherence_ready:
        raise RuntimeError("v64 decision-state coherence migration is required")
    states = [_read_snapshot(json.loads(r["state_json"])) for r in rows]
    for s in states:
        ensure_decision_objects(s, trigger="store.list_all:db")
        if coherence_ready and _legacy_analysis(s):
            generation_id = await bootstrap_current_analysis(pool, s)
            if generation_id:
                s.analysis_generation_id = generation_id
                await save(s)
    return states


async def delete(project_id: str) -> bool:
    pool = await _project_pool()
    if pool is None:
        if light_home():
            with light_db(write=True) as db:
                return db.execute("DELETE FROM projects WHERE id=?", (project_id,)).rowcount == 1
        _mem.pop(project_id, None)
        return True
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM state_snapshots WHERE project_id = $1::uuid", project_id
        )
        result = await conn.execute(
            "DELETE FROM projects WHERE id = $1::uuid", project_id
        )
    return "DELETE 1" in result


async def close():
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


@asynccontextmanager
async def _transaction(conn):
    """Use a real database transaction; retain compatibility with test fakes."""
    transaction_factory = getattr(conn, "transaction", None)
    if callable(transaction_factory):
        async with transaction_factory():
            yield
    else:
        yield
