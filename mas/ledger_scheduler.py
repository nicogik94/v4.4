"""Daily decision-ledger run, scheduled inside the API process.

Every hour (and once at startup) the API checks whether the daily job of
jobs/update_priors.py has succeeded today; if not, it runs it. The job expires
overdue decision-ledger predictions (prediction.expired events), then refreshes
prior snapshots and the framework stub.

Safety:
- Off unless MAS_LEDGER_DAILY_JOB_ENABLED is true (docker-compose turns it on),
  and never started without DATABASE_URL. Tests run with neither.
- A session-level Postgres advisory lock makes one process work at a time
  (several workers, replicas, or a --reload restart). The "already ran today"
  check is made inside the lock, against scheduled_job_runs (sql/v66).
- The lock is released in a finally; if that fails the connection is
  terminated instead of going back to the pool holding the lock.
- A failure is logged and recorded, and the next hourly check retries it. It
  never reaches the API.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import date
from typing import Any, Awaitable, Callable, Optional

import store

logger = logging.getLogger("ledger_scheduler")

ENABLED_ENV = "MAS_LEDGER_DAILY_JOB_ENABLED"
JOB_NAME = "ledger_daily"
# First 8 bytes of sha1(b"v4.ledger_daily") as a signed bigint. Fixed so every
# process of every version competes for the same lock.
LOCK_KEY = -1358765113950136608
CHECK_INTERVAL_SECONDS = 3600
# On shutdown, a check in progress gets this long to finish before it is
# cancelled: expiring a prediction commits first and emits prediction.expired
# afterwards, so cutting in between would lose events for good. A run takes
# well under a second; this stays inside docker stop's 10 s before SIGKILL.
STOP_GRACE_SECONDS = 5.0
_ERROR_LIMIT = 500

STATUS_NO_POOL = "no_pool"
STATUS_LOCKED = "locked"
STATUS_ALREADY_RAN = "already_ran"
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"


def enabled() -> bool:
    # Same semantics as config._env_flag; read here so the flag needs no
    # change to config.py.
    value = os.getenv(ENABLED_ENV)
    return value is not None and value.strip().lower() in {"1", "true", "yes", "on"}


def should_start() -> bool:
    return enabled() and bool(store.DATABASE_URL)


async def _default_job(conn: Any, today: date) -> dict:
    from jobs import update_priors

    # A failed expiry must fail the run, so the next check retries it.
    return await update_priors.run_daily(conn, today=today, raise_on_expiry_error=True)


_LAST_RUN_SQL = "SELECT last_succeeded_on FROM scheduled_job_runs WHERE job_name = $1"

_MARK_STARTED_SQL = """
INSERT INTO scheduled_job_runs (job_name, last_started_at, last_status, run_count)
VALUES ($1, NOW(), 'running', 1)
ON CONFLICT (job_name) DO UPDATE
SET last_started_at = NOW(), last_status = 'running',
    run_count = scheduled_job_runs.run_count + 1
"""

_MARK_SUCCEEDED_SQL = """
UPDATE scheduled_job_runs
SET last_status = 'succeeded', last_finished_at = NOW(), last_succeeded_at = NOW(),
    last_succeeded_on = $2, last_error = '', last_result = $3::jsonb
WHERE job_name = $1
"""

_MARK_FAILED_SQL = """
UPDATE scheduled_job_runs
SET last_status = 'failed', last_finished_at = NOW(), last_error = $2,
    failure_count = failure_count + 1
WHERE job_name = $1
"""


def _error_text(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:_ERROR_LIMIT]


async def run_once(
    *,
    today: Optional[date] = None,
    get_pool: Optional[Callable[[], Awaitable[Any]]] = None,
    job: Callable[[Any, date], Awaitable[dict]] = _default_job,
) -> dict:
    """One check: lock, see whether today's run is done, run it if not.

    The pool is asked for on every check, so a database that was down at
    startup is picked up later. Never raises an Exception; a failure is
    returned and recorded.
    """
    today = today or date.today()
    try:
        pool = await (get_pool or store._get_pool)()
    except Exception as exc:
        logger.warning("Ledger daily job: database unavailable (%s); next check retries", _error_text(exc))
        return {"status": STATUS_NO_POOL}
    if pool is None:
        logger.info("Ledger daily job: no database pool this check; next check retries")
        return {"status": STATUS_NO_POOL}

    try:
        conn = await pool.acquire()
    except Exception as exc:
        logger.warning("Ledger daily job: could not get a connection (%s); next check retries", _error_text(exc))
        return {"status": STATUS_NO_POOL}
    keep_connection = True
    try:
        try:
            locked = await conn.fetchval("SELECT pg_try_advisory_lock($1)", LOCK_KEY)
        except Exception as exc:
            logger.warning("Ledger daily job: lock attempt failed (%s); next check retries", _error_text(exc))
            return {"status": STATUS_FAILED, "error": _error_text(exc)}
        if not locked:
            logger.info("Ledger daily job: another process holds the lock; skipping")
            return {"status": STATUS_LOCKED}
        try:
            return await _run_locked(conn, today, job)
        finally:
            try:
                released = await conn.fetchval("SELECT pg_advisory_unlock($1)", LOCK_KEY)
                if not released:
                    raise RuntimeError("pg_advisory_unlock returned false")
            except BaseException as exc:
                # Never hand a connection that may still hold the lock back to
                # the pool: the next borrower would hold it unknowingly.
                logger.warning("Ledger daily job: unlock failed (%s); discarding the connection", _error_text(exc))
                keep_connection = False
                conn.terminate()
                if not isinstance(exc, Exception):
                    raise
    finally:
        # A terminated connection is dropped by the pool, not reused.
        try:
            await pool.release(conn)
        except Exception:
            logger.debug("Ledger daily job: release after terminate", exc_info=True)
        if not keep_connection:
            logger.info("Ledger daily job: connection discarded")


async def _run_locked(conn: Any, today: date, job: Callable[[Any, date], Awaitable[dict]]) -> dict:
    try:
        last_on = await conn.fetchval(_LAST_RUN_SQL, JOB_NAME)
    except Exception as exc:
        logger.warning(
            "Ledger daily job: cannot read scheduled_job_runs (is sql/v66 applied?): %s", _error_text(exc)
        )
        return {"status": STATUS_FAILED, "error": _error_text(exc)}
    if last_on is not None and last_on >= today:
        logger.debug("Ledger daily job: already succeeded on %s", last_on)
        return {"status": STATUS_ALREADY_RAN, "last_succeeded_on": last_on.isoformat()}

    try:
        await conn.execute(_MARK_STARTED_SQL, JOB_NAME)
        result = await job(conn, today)
    except Exception as exc:
        logger.error("Ledger daily job failed; next check retries: %s", _error_text(exc), exc_info=True)
        try:
            await conn.execute(_MARK_FAILED_SQL, JOB_NAME, _error_text(exc))
        except Exception:
            logger.warning("Ledger daily job: could not record the failure", exc_info=True)
        return {"status": STATUS_FAILED, "error": _error_text(exc)}

    summary = {key: value for key, value in (result or {}).items() if isinstance(value, (int, float, str, bool))}
    try:
        await conn.execute(_MARK_SUCCEEDED_SQL, JOB_NAME, today, json.dumps(summary))
    except Exception as exc:
        # The work is done and idempotent; without the mark the next check
        # simply runs it again.
        logger.warning("Ledger daily job: could not record success: %s", _error_text(exc))
    logger.info("Ledger daily job succeeded for %s: %s", today, summary)
    return {"status": STATUS_SUCCEEDED, "result": summary}


async def run_forever(
    *,
    interval: float = CHECK_INTERVAL_SECONDS,
    check: Callable[[], Awaitable[dict]] = run_once,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> None:
    """Check now (startup catch-up), then every ``interval`` seconds, until cancelled.

    Cancelling while a check runs lets that check finish (up to
    STOP_GRACE_SECONDS) before the cancellation goes on; cancelling during the
    sleep ends at once.
    """
    while True:
        in_flight = asyncio.ensure_future(check())
        try:
            await asyncio.shield(in_flight)
        except asyncio.CancelledError:
            if not in_flight.done():
                logger.info("Ledger daily job: stopping; letting the current check finish")
                try:
                    await asyncio.wait_for(in_flight, STOP_GRACE_SECONDS)
                except asyncio.TimeoutError:
                    logger.warning(
                        "Ledger daily job: check still running after %ss; cancelled", STOP_GRACE_SECONDS
                    )
                except Exception:
                    logger.exception("Ledger daily job: the last check failed while stopping")
            raise
        except Exception:
            logger.exception("Ledger daily job: unexpected error; next check retries")
        await sleep(interval)


def start() -> Optional[asyncio.Task]:
    """Create the background task, or return None when it must not run."""
    if not enabled():
        logger.debug("Ledger daily job: off (%s is not true)", ENABLED_ENV)
        return None
    if not store.DATABASE_URL:
        logger.info("Ledger daily job: not started, DATABASE_URL is not set")
        return None
    logger.info("Ledger daily job: scheduled, checking every %ss", CHECK_INTERVAL_SECONDS)
    return asyncio.create_task(run_forever(), name="ledger-daily-job")


async def stop(task: Optional[asyncio.Task]) -> None:
    """Cancel the task and wait for it, so the lock is released before the pool closes."""
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.warning("Ledger daily job: task ended with an error", exc_info=True)
