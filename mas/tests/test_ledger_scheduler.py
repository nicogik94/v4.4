"""The daily decision-ledger run scheduled in the API (mas/ledger_scheduler.py).

A fake asyncpg pool models what the scheduler relies on: session-level
advisory locks shared by every connection of one database, connections that
go back to the pool (keeping any lock their session still holds, as a real
session would), terminated connections that release their locks and are
dropped, and the scheduled_job_runs row. The real SQL, the real lock and the
real job run against Postgres in test_prediction_ledger_pg.py.
"""
from __future__ import annotations

import asyncio
import os
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import decision_events  # noqa: E402
import ledger_scheduler as ls  # noqa: E402
import prediction_ledger as pl  # noqa: E402
import store  # noqa: E402
from tests.test_prediction_ledger import _state  # noqa: E402

TODAY = date(2027, 12, 1)


class _FakeDatabase:
    def __init__(self):
        self.lock_holder = None  # the connection whose session holds LOCK_KEY
        self.runs: dict[str, dict] = {}


class _FakeConn:
    def __init__(self, db: _FakeDatabase, *, fail_unlock: bool = False):
        self.db = db
        self.fail_unlock = fail_unlock
        self.closed = False

    async def fetchval(self, sql: str, *args):
        if "pg_try_advisory_lock" in sql:
            assert args == (ls.LOCK_KEY,)
            if self.db.lock_holder in (None, self):
                self.db.lock_holder = self
                return True
            return False
        if "pg_advisory_unlock" in sql:
            if self.fail_unlock:
                raise ConnectionError("connection lost during unlock")
            if self.db.lock_holder is self:
                self.db.lock_holder = None
                return True
            return False
        if "FROM scheduled_job_runs" in sql:
            row = self.db.runs.get(args[0])
            return row["last_succeeded_on"] if row else None
        raise AssertionError(f"unexpected fetchval: {sql}")

    # The rest of update_priors.run_daily (priors and framework stats) on an
    # empty database: no resolved outcomes, no phase outputs.
    async def fetch(self, sql: str, *args):
        return []

    async def fetchrow(self, sql: str, *args):
        return {"n_uses": 0}

    async def execute(self, sql: str, *args):
        assert self.db.lock_holder is self, "written outside the lock"
        if "framework_performance" in sql:
            self.db.framework_writes = getattr(self.db, "framework_writes", 0) + 1
            return "OK"
        name = args[0]
        if sql == ls._MARK_STARTED_SQL:
            row = self.db.runs.setdefault(
                name, {"last_succeeded_on": None, "run_count": 0, "failure_count": 0, "last_error": ""}
            )
            row["run_count"] += 1
            row["last_status"] = "running"
        elif sql == ls._MARK_SUCCEEDED_SQL:
            row = self.db.runs[name]
            row.update(last_status="succeeded", last_succeeded_on=args[1], last_error="", last_result=args[2])
        elif sql == ls._MARK_FAILED_SQL:
            row = self.db.runs[name]
            row.update(last_status="failed", last_error=args[1])
            row["failure_count"] += 1
        else:
            raise AssertionError(f"unexpected execute: {sql}")
        return "OK"

    def terminate(self):
        self.closed = True
        if self.db.lock_holder is self:
            self.db.lock_holder = None  # the server ends the session and its locks


class _FakePool:
    def __init__(self, db: _FakeDatabase | None = None, **conn_kwargs):
        self.db = db or _FakeDatabase()
        self.conn_kwargs = conn_kwargs
        self.idle: list[_FakeConn] = []
        self.released: list[_FakeConn] = []

    async def acquire(self):
        return self.idle.pop() if self.idle else _FakeConn(self.db, **self.conn_kwargs)

    async def release(self, conn):
        self.released.append(conn)
        if not conn.closed:
            self.idle.append(conn)


def _pool_getter(pool):
    return AsyncMock(return_value=pool)


class _CountingJob:
    def __init__(self, *, fail_times: int = 0):
        self.calls: list[date] = []
        self.fail_times = fail_times

    async def __call__(self, conn, today):
        assert conn.db.lock_holder is conn, "the job ran without the lock"
        self.calls.append(today)
        if len(self.calls) <= self.fail_times:
            raise RuntimeError("outcomes table locked by a migration")
        return {"expired": 2, "phases": 1, "snapshots": 0, "dry_run": False}


class TestRunOnce(unittest.IsolatedAsyncioTestCase):
    async def test_runs_once_and_records_the_day(self):
        pool, job = _FakePool(), _CountingJob()
        result = await ls.run_once(today=TODAY, get_pool=_pool_getter(pool), job=job)
        self.assertEqual(result["status"], ls.STATUS_SUCCEEDED)
        self.assertEqual(job.calls, [TODAY])
        row = pool.db.runs[ls.JOB_NAME]
        self.assertEqual((row["last_status"], row["last_succeeded_on"], row["run_count"]), ("succeeded", TODAY, 1))
        self.assertIsNone(pool.db.lock_holder)

    async def test_two_runs_in_a_row_the_second_sees_the_mark_inside_the_lock(self):
        pool, job = _FakePool(), _CountingJob()
        first = await ls.run_once(today=TODAY, get_pool=_pool_getter(pool), job=job)
        second = await ls.run_once(today=TODAY, get_pool=_pool_getter(pool), job=job)
        self.assertEqual((first["status"], second["status"]), (ls.STATUS_SUCCEEDED, ls.STATUS_ALREADY_RAN))
        self.assertEqual(job.calls, [TODAY])
        self.assertEqual(pool.db.runs[ls.JOB_NAME]["run_count"], 1)
        self.assertIsNone(pool.db.lock_holder)

    async def test_the_mark_is_read_only_after_the_lock_is_taken(self):
        pool = _FakePool()
        order: list[str] = []
        conn = _FakeConn(pool.db)
        original = conn.fetchval

        async def tracing(sql, *args):
            order.append("lock" if "advisory_lock" in sql else "unlock" if "unlock" in sql else "mark")
            return await original(sql, *args)

        conn.fetchval = tracing
        pool.idle.append(conn)
        await ls.run_once(today=TODAY, get_pool=_pool_getter(pool), job=_CountingJob())
        self.assertEqual(order, ["lock", "mark", "unlock"])

    async def test_concurrent_runs_only_one_works(self):
        db = _FakeDatabase()
        pool_a, pool_b = _FakePool(db), _FakePool(db)  # two processes, one database
        started, finish = asyncio.Event(), asyncio.Event()
        calls: list[str] = []

        async def slow_job(conn, today):
            calls.append("a")
            started.set()
            await finish.wait()
            return {}

        first = asyncio.create_task(ls.run_once(today=TODAY, get_pool=_pool_getter(pool_a), job=slow_job))
        await started.wait()
        second = await ls.run_once(today=TODAY, get_pool=_pool_getter(pool_b), job=_CountingJob())
        finish.set()
        self.assertEqual(second["status"], ls.STATUS_LOCKED)
        self.assertEqual((await first)["status"], ls.STATUS_SUCCEEDED)
        self.assertEqual(calls, ["a"])
        self.assertEqual(db.runs[ls.JOB_NAME]["run_count"], 1)

    async def test_a_process_starting_after_a_day_without_a_run_catches_up(self):
        pool, job = _FakePool(), _CountingJob()
        pool.db.runs[ls.JOB_NAME] = {
            "last_succeeded_on": TODAY - timedelta(days=2), "run_count": 5, "failure_count": 0, "last_error": "",
        }
        result = await ls.run_once(today=TODAY, get_pool=_pool_getter(pool), job=job)
        self.assertEqual(result["status"], ls.STATUS_SUCCEEDED)
        self.assertEqual(job.calls, [TODAY])
        self.assertEqual(pool.db.runs[ls.JOB_NAME]["last_succeeded_on"], TODAY)

    async def test_a_failing_job_is_recorded_and_the_connection_keeps_no_lock(self):
        pool, job = _FakePool(), _CountingJob(fail_times=1)
        result = await ls.run_once(today=TODAY, get_pool=_pool_getter(pool), job=job)
        self.assertEqual(result["status"], ls.STATUS_FAILED)
        self.assertIn("RuntimeError", result["error"])
        row = pool.db.runs[ls.JOB_NAME]
        self.assertEqual((row["last_status"], row["failure_count"], row["last_succeeded_on"]), ("failed", 1, None))
        self.assertIn("outcomes table locked", row["last_error"])
        # The connection went back to the pool, and its session holds no lock.
        self.assertEqual(len(pool.idle), 1)
        self.assertIsNone(pool.db.lock_holder)
        self.assertTrue(await _FakeConn(pool.db).fetchval("SELECT pg_try_advisory_lock($1)", ls.LOCK_KEY))

    async def test_a_failed_unlock_discards_the_connection(self):
        pool = _FakePool(fail_unlock=True)
        result = await ls.run_once(today=TODAY, get_pool=_pool_getter(pool), job=_CountingJob())
        self.assertEqual(result["status"], ls.STATUS_SUCCEEDED)
        (conn,) = pool.released
        self.assertTrue(conn.closed)
        self.assertEqual(pool.idle, [])  # never handed to another borrower
        self.assertIsNone(pool.db.lock_holder)

    async def test_cancellation_mid_job_still_unlocks(self):
        pool = _FakePool()
        started = asyncio.Event()

        async def blocking_job(conn, today):
            started.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(ls.run_once(today=TODAY, get_pool=_pool_getter(pool), job=blocking_job))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIsNone(pool.db.lock_holder)
        self.assertEqual(len(pool.idle), 1)

    async def test_no_pool_skips_the_check(self):
        job = _CountingJob()
        result = await ls.run_once(today=TODAY, get_pool=_pool_getter(None), job=job)
        self.assertEqual(result["status"], ls.STATUS_NO_POOL)
        self.assertEqual(job.calls, [])

    async def test_a_missing_run_table_is_a_failure_not_a_crash(self):
        class _NoTableConn(_FakeConn):
            async def fetchval(self, sql, *args):
                if "FROM scheduled_job_runs" in sql:
                    raise type("UndefinedTableError", (Exception,), {})('relation "scheduled_job_runs" does not exist')
                return await super().fetchval(sql, *args)

        pool = _FakePool()
        pool.idle.append(_NoTableConn(pool.db))
        job = _CountingJob()
        result = await ls.run_once(today=TODAY, get_pool=_pool_getter(pool), job=job)
        self.assertEqual(result["status"], ls.STATUS_FAILED)
        self.assertEqual(job.calls, [])
        self.assertIsNone(pool.db.lock_holder)


class TestTheRunExpiresOverduePredictions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        pl._reset_memory_for_tests()
        decision_events._reset_memory_for_tests()

    async def asyncTearDown(self):
        pl._reset_memory_for_tests()
        decision_events._reset_memory_for_tests()

    async def test_the_daily_run_marks_overdue_predictions_expired_and_emits_events(self):
        from jobs import update_priors

        state = _state()
        with patch("store._get_pool", new=AsyncMock(return_value=None)), \
                patch("decision_events._get_pool", new=AsyncMock(return_value=None)):
            pl.apply_prediction_ledger(state, today=date(2026, 12, 12))
            await pl.sync_predictions(state)

            async def ledger_part_of_the_job(conn, today):
                # The scheduler's connection is the fake; the ledger itself
                # runs on its in-memory backend here (pool None).
                return {"expired": await update_priors.expire_overdue_predictions(None, False, today=today)}

            result = await ls.run_once(today=TODAY, get_pool=_pool_getter(_FakePool()), job=ledger_part_of_the_job)

        self.assertEqual(result, {"status": ls.STATUS_SUCCEEDED, "result": {"expired": 3}})
        rows = await pl.list_predictions(state.project_id, status="all")
        self.assertEqual({row["status"] for row in rows}, {pl.STATUS_EXPIRED})
        events = [e for e in decision_events._mem_events.get(state.project_id, []) if e["event_type"] == "prediction.expired"]
        self.assertEqual(len(events), 3)


class TestDueSummary(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        pl._reset_memory_for_tests()
        decision_events._reset_memory_for_tests()
        self._patches = [
            patch("store._get_pool", new=AsyncMock(return_value=None)),
            patch("decision_events._get_pool", new=AsyncMock(return_value=None)),
        ]
        for item in self._patches:
            item.start()

    async def asyncTearDown(self):
        for item in self._patches:
            item.stop()
        pl._reset_memory_for_tests()
        decision_events._reset_memory_for_tests()

    async def test_counts_overdue_and_expired_per_project(self):
        state = _state()
        pl.apply_prediction_ledger(state, today=date(2026, 12, 12))
        await pl.sync_predictions(state)
        rows = await pl.list_predictions(state.project_id, status="all")

        self.assertEqual((await pl.due_summary(today=date(2026, 12, 12)))["due"], 0)  # nothing past due yet
        await pl.expire_overdue_predictions(today=TODAY)  # all three expire
        await pl.resolve_prediction(state.project_id, rows[0]["id"], realized=True)  # one resolved late

        other = _state()
        other.project_id = "other-project"
        pl.apply_prediction_ledger(other, today=date(2026, 12, 12))
        await pl.sync_predictions(other)  # pending, past due on TODAY: overdue

        summary = await pl.due_summary(today=TODAY)
        by_project = {item["project_id"]: item for item in summary["projects"]}
        self.assertEqual((by_project[state.project_id]["overdue"], by_project[state.project_id]["expired"]), (0, 2))
        self.assertEqual((by_project["other-project"]["overdue"], by_project["other-project"]["expired"]), (3, 0))
        self.assertEqual((summary["overdue"], summary["expired"], summary["due"]), (3, 2, 5))
        self.assertEqual(by_project["other-project"]["oldest_due_date"], "2027-03-01")

    def test_the_route_is_declared_before_the_other_prediction_routes(self):
        import api

        paths = [getattr(route, "path", "") for route in api.app.routes]
        self.assertLess(paths.index("/predictions/due-summary"), paths.index("/predictions"))

    async def test_without_credentials_it_answers_like_the_other_prediction_reads(self):
        import api
        from fastapi.testclient import TestClient

        env = {"MAS_REQUIRE_OPERATOR_AUTH": "true", "MAS_OPERATOR_API_KEY": "valid-operator-key"}
        with patch.dict(os.environ, env):
            client = TestClient(api.app)
            summary = client.get("/predictions/due-summary")
            listing = client.get("/predictions?status=overdue")
            write = client.post("/projects/p/outcomes", json={"prediction_id": "x", "realized": True})
            client.close()
        self.assertEqual((summary.status_code, listing.status_code), (200, 200))
        self.assertEqual(summary.json()["due"], 0)
        self.assertEqual(write.status_code, 401)  # writes stay protected


class TestRunForever(unittest.IsolatedAsyncioTestCase):
    async def _loop(self, checks: int, check) -> list:
        results, sleeps = [], []

        async def recording_check():
            result = await check()
            results.append(result)
            return result

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= checks:
                raise asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            await ls.run_forever(interval=3600, check=recording_check, sleep=fake_sleep)
        self.assertEqual(sleeps, [3600] * checks)
        return results

    async def test_pool_down_at_startup_then_available_runs_on_the_next_check(self):
        pool, job = _FakePool(), _CountingJob()
        get_pool = AsyncMock(side_effect=[None, pool])
        results = await self._loop(2, lambda: ls.run_once(today=TODAY, get_pool=get_pool, job=job))
        self.assertEqual([r["status"] for r in results], [ls.STATUS_NO_POOL, ls.STATUS_SUCCEEDED])
        self.assertEqual(job.calls, [TODAY])

    async def test_a_failure_is_retried_on_the_next_check(self):
        pool, job = _FakePool(), _CountingJob(fail_times=1)
        results = await self._loop(2, lambda: ls.run_once(today=TODAY, get_pool=_pool_getter(pool), job=job))
        self.assertEqual([r["status"] for r in results], [ls.STATUS_FAILED, ls.STATUS_SUCCEEDED])
        self.assertEqual(pool.db.runs[ls.JOB_NAME]["last_succeeded_on"], TODAY)

    async def test_an_unexpected_error_in_a_check_never_ends_the_loop(self):
        calls = []

        async def exploding_check():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("bug")
            return {"status": "ok"}

        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 2:
                raise asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            await ls.run_forever(interval=1, check=exploding_check, sleep=fake_sleep)
        self.assertEqual(len(calls), 2)


class TestReviewFindings(unittest.IsolatedAsyncioTestCase):
    """Regressions for the /code-review findings on this branch."""

    async def test_the_real_job_succeeds_on_an_empty_database(self):
        import prediction_ledger

        pool = _FakePool()
        with patch.object(prediction_ledger, "expire_overdue_predictions", AsyncMock(return_value=[])):
            result = await ls.run_once(today=TODAY, get_pool=_pool_getter(pool))
        self.assertEqual(result["status"], ls.STATUS_SUCCEEDED)
        self.assertEqual(result["result"]["expired"], 0)
        self.assertGreater(pool.db.framework_writes, 0)

    async def test_a_failed_expiry_fails_the_run_and_the_next_check_retries(self):
        import prediction_ledger

        pool = _FakePool()
        failing = AsyncMock(side_effect=ConnectionError("lock timeout on outcomes"))
        with patch.object(prediction_ledger, "expire_overdue_predictions", failing):
            result = await ls.run_once(today=TODAY, get_pool=_pool_getter(pool))
        self.assertEqual(result["status"], ls.STATUS_FAILED)
        self.assertIn("lock timeout", result["error"])
        row = pool.db.runs[ls.JOB_NAME]
        self.assertEqual((row["last_status"], row["last_succeeded_on"]), ("failed", None))

        self.assertEqual(getattr(pool.db, "framework_writes", 0), 0)  # the run stopped at the expiry

        job = _CountingJob()
        retried = await ls.run_once(today=TODAY, get_pool=_pool_getter(pool), job=job)
        self.assertEqual(retried["status"], ls.STATUS_SUCCEEDED)  # not "already_ran"
        self.assertEqual(job.calls, [TODAY])

    async def test_a_manual_run_stays_fail_soft_on_expiry(self):
        from jobs import update_priors
        import prediction_ledger

        failing = AsyncMock(side_effect=ConnectionError("down"))
        with patch.object(prediction_ledger, "expire_overdue_predictions", failing):
            self.assertEqual(await update_priors.expire_overdue_predictions(object(), False, today=TODAY), 0)
            with self.assertRaises(ConnectionError):
                await update_priors.expire_overdue_predictions(object(), False, today=TODAY, raise_on_error=True)

    async def test_stopping_lets_a_check_in_progress_finish(self):
        started, release = asyncio.Event(), asyncio.Event()
        emitted = []

        async def check():
            started.set()
            await release.wait()
            emitted.extend(["prediction.expired"] * 3)  # the events after the commit
            return {"status": ls.STATUS_SUCCEEDED}

        task = asyncio.create_task(ls.run_forever(interval=3600, check=check))
        await started.wait()
        stopping = asyncio.create_task(ls.stop(task))
        await asyncio.sleep(0)
        self.assertFalse(stopping.done())  # waits for the check, does not cut it
        release.set()
        await stopping
        self.assertEqual(emitted, ["prediction.expired"] * 3)
        self.assertTrue(task.done())

    async def test_a_check_stuck_past_the_grace_period_is_cancelled(self):
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def stuck_check():
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        with patch.object(ls, "STOP_GRACE_SECONDS", 0.05):
            task = asyncio.create_task(ls.run_forever(interval=3600, check=stuck_check))
            await started.wait()
            await asyncio.wait_for(ls.stop(task), 2)
        self.assertTrue(cancelled.is_set())
        self.assertTrue(task.done())

    async def test_stopping_during_the_sleep_is_immediate(self):
        checked = asyncio.Event()

        async def check():
            checked.set()
            return {"status": ls.STATUS_ALREADY_RAN}

        task = asyncio.create_task(ls.run_forever(interval=3600, check=check))
        await checked.wait()
        await asyncio.sleep(0)
        await asyncio.wait_for(ls.stop(task), 1)
        self.assertTrue(task.done())


class TestStartAndStop(unittest.IsolatedAsyncioTestCase):
    async def test_off_by_default(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ls.ENABLED_ENV, None)
            with patch.object(store, "DATABASE_URL", "postgresql://db/x"):
                self.assertIsNone(ls.start())

    async def test_off_when_the_variable_is_false(self):
        with patch.dict(os.environ, {ls.ENABLED_ENV: "false"}), patch.object(store, "DATABASE_URL", "postgresql://db/x"):
            self.assertIsNone(ls.start())

    async def test_not_started_without_database_url(self):
        with patch.dict(os.environ, {ls.ENABLED_ENV: "true"}), patch.object(store, "DATABASE_URL", ""):
            self.assertIsNone(ls.start())

    async def test_started_with_database_url_even_if_the_pool_is_down_and_stopped_cleanly(self):
        entered, cancelled = asyncio.Event(), asyncio.Event()

        async def fake_forever():
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        with patch.dict(os.environ, {ls.ENABLED_ENV: "true"}), patch.object(store, "DATABASE_URL", "postgresql://db/x"), \
                patch("store._get_pool", new=AsyncMock(return_value=None)), patch.object(ls, "run_forever", fake_forever):
            task = ls.start()
            self.assertIsNotNone(task)
            await entered.wait()
            await ls.stop(task)
        self.assertTrue(cancelled.is_set())
        self.assertTrue(task.done())


class TestApiLifespan(unittest.TestCase):
    """The API's lifespan, through TestClient (which runs it inside ``with``)."""

    def _spy(self):
        calls = {"started": 0, "cancelled": 0, "done_before_close": None}

        async def fake_forever():
            calls["started"] += 1
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                calls["cancelled"] += 1
                raise

        return calls, fake_forever

    def test_existing_testclient_usage_never_starts_the_job(self):
        import api
        from fastapi.testclient import TestClient

        calls, fake_forever = self._spy()
        with patch.dict(os.environ, {ls.ENABLED_ENV: "true"}), patch.object(ls, "run_forever", fake_forever):
            client = TestClient(api.app)  # as the existing tests do: no lifespan
            self.assertEqual(client.get("/health").status_code, 200)
            client.close()
            # conftest empties store.DATABASE_URL, so even with the lifespan
            # and the variable on, nothing starts.
            with TestClient(api.app) as entered:
                entered.get("/health")
        self.assertEqual(calls["started"], 0)

    def test_variable_off_with_a_database_starts_nothing(self):
        import api
        from fastapi.testclient import TestClient

        calls, fake_forever = self._spy()
        with patch.dict(os.environ, {ls.ENABLED_ENV: "false"}), patch.object(store, "DATABASE_URL", "postgresql://db/x"), \
                patch("store._get_pool", new=AsyncMock(return_value=None)), patch.object(ls, "run_forever", fake_forever):
            with TestClient(api.app) as client:
                client.get("/health")
        self.assertEqual(calls["started"], 0)

    def test_shutdown_waits_for_the_task_before_closing_the_pool(self):
        import api
        from fastapi.testclient import TestClient

        calls, fake_forever = self._spy()
        seen = {}

        async def recording_close():
            seen["cancelled_before_close"] = calls["cancelled"]

        with patch.dict(os.environ, {ls.ENABLED_ENV: "true"}), patch.object(store, "DATABASE_URL", "postgresql://db/x"), \
                patch("store._get_pool", new=AsyncMock(return_value=None)), patch("store.close", new=recording_close), \
                patch.object(ls, "run_forever", fake_forever):
            with TestClient(api.app) as client:
                self.assertEqual(client.get("/health").status_code, 200)
        self.assertEqual(calls["started"], 1)
        self.assertEqual(seen, {"cancelled_before_close": 1})


class TestUpdatePriorsCli(unittest.IsolatedAsyncioTestCase):
    async def test_dry_run_writes_nothing(self):
        from jobs import update_priors

        statements: list[str] = []

        class _Conn:
            async def fetch(self, sql, *args):
                statements.append(sql)
                return []

            async def fetchrow(self, sql, *args):
                statements.append(sql)
                return {"n_uses": 0}

            async def execute(self, sql, *args):
                statements.append(sql)
                return "OK"

        class _Pool(_Conn):
            closed = False

            def acquire(self):
                conn = _Conn()

                class _Ctx:
                    async def __aenter__(self):
                        return conn

                    async def __aexit__(self, *exc):
                        return False

                return _Ctx()

            async def close(self):
                self.closed = True

        pool = _Pool()
        fake_asyncpg = type(sys)("asyncpg")
        fake_asyncpg.create_pool = AsyncMock(return_value=pool)
        with patch.object(sys, "argv", ["update_priors", "--dry-run"]), \
                patch.object(update_priors, "DATABASE_URL", "postgresql://db/x"), \
                patch.dict(sys.modules, {"asyncpg": fake_asyncpg}), \
                patch("decision_events._get_pool", new=AsyncMock(return_value=None)):
            await update_priors.main()

        self.assertTrue(statements, "the dry run read nothing")
        writes = [s for s in statements if any(w in s.upper() for w in ("INSERT", "UPDATE ", "DELETE"))]
        self.assertEqual(writes, [])
        self.assertTrue(pool.closed)

    async def test_importing_the_job_leaves_logging_alone(self):
        import importlib
        import logging

        root = logging.getLogger()
        before = list(root.handlers)
        from jobs import update_priors

        importlib.reload(update_priors)
        self.assertEqual(root.handlers, before)


if __name__ == "__main__":
    unittest.main()
