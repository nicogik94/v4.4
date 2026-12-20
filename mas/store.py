"""
v4 MAS — Persistent Project Store
Replaces the in-memory `projects: dict` in api.py with a PostgreSQL-backed store.
Uses the existing `projects` table from sql/init.sql plus a new `state_snapshots` table
that holds the full ProjectState as JSONB. Operator edits and checkpoints serialize on the same project row.

In-memory storage is only for a deliberately unconfigured database. A configured
project store must not acknowledge an operation while PostgreSQL is unavailable.
"""
from copy import deepcopy
import os
import json
import logging
from contextlib import asynccontextmanager
from typing import Optional
from datetime import datetime

from state import ProjectState
from decision_objects import ensure_decision_objects
from state_coherence import (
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


class ProjectStoreUnavailable(RuntimeError):
    """A configured database cannot be replaced by process-local state."""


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
    seen = state._stored_policy_events
    events = current.get("policy_audit_log", [])
    if seen is None or len(events) < seen or len(state.policy_audit_log) < seen:
        raise RuntimeError("Project policy history is inconsistent.")
    for key in _OPERATOR_FIELDS:
        if key in current:
            setattr(state, key, current[key])
    if len(events) == seen:
        return
    for event in events[seen:]:
        if event.get("event_type") == "circuit_breaker_reset":
            details = event["details"]
            if details["reset_budget_failures"]:
                # Keep any new failures recorded by the phase since the reset.
                usage = state.budget_consumed
                usage["consecutive_failures"] = max(
                    0, usage.get("consecutive_failures", 0) - details["budget_consecutive_failures_before"]
                )
    state.policy_audit_log[seen:seen] = events[seen:]
    state._stored_policy_events = len(events)
    ensure_decision_objects(state, trigger="store.operator_controls")


async def _sync_controls(state: ProjectState, conn=None) -> None:
    if state._stored_policy_events is None:
        return
    if conn is None:
        current = _mem.get(state.project_id)
        if current is None:
            raise RuntimeError("Project controls unavailable.")
        fields = {key: deepcopy(getattr(current, key)) for key in _OPERATOR_FIELDS}
        fields["policy_audit_log"] = deepcopy(current.policy_audit_log)
    else:
        row = await conn.fetchrow(
            "SELECT state_json FROM state_snapshots WHERE project_id = $1::uuid",
            state.project_id,
        )
        if not row:
            raise RuntimeError("Project controls unavailable.")
        fields = json.loads(row["state_json"])
    _merge_operator_controls(state, fields)


async def refresh_operator_controls(state: ProjectState) -> None:
    """Read the latest controls before authorizing a phase or provider attempt."""
    if state._stored_policy_events is None:
        return  # Offline phase inputs have no backing project.
    from runtime.run_state import lock_active_workflow

    pool = await _project_pool()
    if pool is None:
        await lock_active_workflow(None, state.project_id)
        await _sync_controls(state)
        return
    async with pool.acquire() as conn, _transaction(conn):
        await lock_active_workflow(conn, state.project_id)
        await _sync_controls(state, conn)


async def _write_snapshot(conn, state: ProjectState, *, preserve_legacy: bool = False) -> None:
    coherence_ready = await schema_available_conn(conn)
    if DATABASE_URL and not coherence_ready:
        raise RuntimeError("v64 decision-state coherence migration is required")
    if coherence_ready and not (preserve_legacy and _legacy_analysis(state)):
        await bind_effective_input(conn, state)
    payload = state.model_dump(mode="json")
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
        state = ProjectState.model_validate_json(raw)
        yield state
        await _write_snapshot(conn, state, preserve_legacy=True)
    _mem.pop(project_id, None)


async def save(state: ProjectState) -> None:
    from runtime.run_state import lock_active_workflow

    pool = await _project_pool()
    if pool is None:
        await lock_active_workflow(None, state.project_id)
        await _sync_controls(state)
        state._stored_policy_events = len(state.policy_audit_log)
        _mem[state.project_id] = state.model_copy(deep=True)
        return
    async with pool.acquire() as conn:
        async with _transaction(conn):
            await lock_active_workflow(conn, state.project_id)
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
            await _sync_controls(state, conn)
            await _write_snapshot(conn, state)
    state._stored_policy_events = len(state.policy_audit_log)
    _mem.pop(state.project_id, None)


async def load(project_id: str) -> Optional[ProjectState]:
    """Return an independent working copy. Other processes can edit controls."""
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
    state = ProjectState.model_validate(json.loads(row["state_json"]))
    state._stored_policy_events = len(state.policy_audit_log)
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
    states = [ProjectState.model_validate(json.loads(r["state_json"])) for r in rows]
    for s in states:
        s._stored_policy_events = len(s.policy_audit_log)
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
