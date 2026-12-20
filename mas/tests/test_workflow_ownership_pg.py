"""Check worker ownership across independent PostgreSQL transactions."""
import asyncio
from contextlib import nullcontext
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
import uuid

from runtime import run_state, work_queue


@unittest.skipUnless(os.getenv("TEST_EVIDENCE_PG_DSN"), "Requires disposable PostgreSQL")
class TestWorkflowOwnershipPostgres(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import asyncpg

        # Both sessions need committed fixtures. Drop only this test's schema
        # after the writer closes, including when a test or setup step fails.
        schema = "workflow_owner_" + uuid.uuid4().hex

        async def connect():
            conn = await asyncpg.connect(
                os.environ["TEST_EVIDENCE_PG_DSN"],
                server_settings={"search_path": schema, "lock_timeout": "8s"},
                timeout=10,
                command_timeout=12,
            )

            async def close():
                await conn.close(timeout=5)

            self.addAsyncCleanup(close)
            return conn

        self.recovery = await connect()
        await self.recovery.execute(f'CREATE SCHEMA "{schema}"')

        async def drop_schema():
            await self.recovery.execute(f'DROP SCHEMA "{schema}" CASCADE')

        self.addAsyncCleanup(drop_schema)
        self.writer = await connect()
        pool = SimpleNamespace(acquire=lambda: nullcontext(self.recovery))
        self.enterContext(patch("store._get_pool", new=AsyncMock(return_value=pool)))
        self.enterContext(patch.object(run_state, "_schema_ready_for_pool", set()))
        self.enterContext(patch.object(work_queue, "_schema_ready_for_pool", set()))

        self.project = str(uuid.uuid4())
        run = (await run_state.create_workflow_run(self.project)).run
        await work_queue.enqueue_workflow_job(run.run_id, self.project)
        self.job = await work_queue.claim_next_workflow_job()
        await run_state.mark_run_running(run.run_id)

    async def _assert_rejected_failure_is_atomic(self, error):
        import api

        await self.recovery.execute("ALTER TABLE workflow_runs ADD CHECK (status <> 'failed')")
        execute = AsyncMock(return_value=None, side_effect=error)
        with (
            patch.object(api, "_run_workflow", new=execute),
            patch.object(run_state, "mark_run_failed", wraps=run_state.mark_run_failed) as fail,
            self.assertLogs(api.logger, level="ERROR"),
        ):
            await api._execute_workflow_job(self.job)
        execute.assert_awaited_once()
        fail.assert_awaited()
        # Observe committed state from the other connection. A compensating
        # job-only update would leave the project blocked by an active run.
        row = await self.writer.fetchrow(
            """
            SELECT r.status, j.status, r.finished_at, j.finished_at
            FROM workflow_runs r JOIN workflow_jobs j ON j.run_id = r.run_id
            WHERE j.job_id = $1::uuid
            """,
            self.job.job_id,
        )
        self.assertEqual(tuple(row), ("running", "running", None, None))
        self.assertNotIn(self.project, api.running)

    async def test_rejected_failure_after_worker_exception(self):
        await self._assert_rejected_failure_is_atomic(RuntimeError("worker interrupted"))

    async def test_rejected_failure_after_missing_terminal_state(self):
        await self._assert_rejected_failure_is_atomic(None)

    async def test_stale_worker_cannot_write_any_project_target(self):
        import prediction_ledger
        import state_coherence
        import store
        from state import ProjectState

        state = ProjectState(project_id=self.project, project_name="Synthetic", brief="Test")
        state.prediction_ledger = {"predictions": []}
        pool = SimpleNamespace(acquire=lambda: nullcontext(self.writer))
        await run_state.mark_run_failed(self.job.run_id, error="expired")
        async with run_state.workflow_owner(self.job.run_id, self.project):
            with self.assertRaises(run_state.WorkflowRunStateError):
                await store.save(state)
            with self.assertRaises(run_state.WorkflowRunStateError):
                await state_coherence.create_candidate(
                    pool, state, workflow_identity="unit", expected_base_generation_id=None
                )
            with self.assertRaises(state_coherence.StateCoherenceError) as problem:
                await state_coherence.promote_candidate(
                    pool, str(uuid.uuid4()), expected_base_generation_id=None
                )
            self.assertIsInstance(problem.exception.__cause__, run_state.WorkflowRunStateError)
            synced = await prediction_ledger.sync_predictions(state, pool=pool)
            withdrawn = await prediction_ledger.withdraw_predictions(state, pool=pool, reason="test")
            for result in (synced, withdrawn):
                self.assertEqual(result["error_type"], "WorkflowRunStateError")

    async def test_recovery_fences_writer_waiting_for_the_run_lock(self):
        await self.recovery.execute("CREATE TABLE checkpoints (payload TEXT NOT NULL)")

        async def save(payload):
            async with run_state.workflow_owner(self.job.run_id, self.project):
                async with self.writer.transaction():
                    await run_state.lock_active_workflow(self.writer, self.project)
                    await self.writer.execute("INSERT INTO checkpoints VALUES ($1)", payload)

        await save("active")
        await self.recovery.execute(
            "UPDATE workflow_runs SET heartbeat_at = NOW() - INTERVAL '2 hours'"
        )

        async def late_save():
            with self.assertRaises(run_state.WorkflowRunStateError):
                await save("late")

        async with asyncio.TaskGroup() as tasks:
            async with self.recovery.transaction():
                result = await run_state.recover_stale_project_run(self.project, stale_after_seconds=300)
                self.assertEqual(result.recovered_count, 1)
                replacement = await run_state.create_workflow_run(self.project)
                self.assertTrue(replacement.created)
                task = tasks.create_task(late_save())
                # Prove the old writer reached the row lock before COMMIT.
                # Timing alone would also pass a purely sequential test.
                async with asyncio.timeout(5):
                    while not await self.recovery.fetchval(
                        "SELECT pg_backend_pid() = ANY(pg_blocking_pids($1::int))",
                        self.writer.get_server_pid(),
                    ):
                        self.assertFalse(task.done(), "writer did not wait for recovery")
                        await asyncio.sleep(0.01)
            # COMMIT releases the writer, which must recheck the original run.

        saved = await self.writer.fetchval("SELECT array_agg(payload) FROM checkpoints")
        self.assertEqual(saved, ["active"])
        self.assertEqual((await work_queue.get_workflow_job(self.job.job_id)).status, "failed")
        current = await run_state.get_active_project_run(self.project)
        self.assertEqual(current.run_id, replacement.run.run_id)
