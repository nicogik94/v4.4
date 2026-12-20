"""Exercise queue transitions in a private, rolled-back PostgreSQL schema."""
from contextlib import nullcontext
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
import uuid

from runtime import run_state, work_queue


@unittest.skipUnless(os.getenv("TEST_EVIDENCE_PG_DSN"), "Requires disposable PostgreSQL")
class TestWorkflowQueuePostgres(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import asyncpg

        self.conn = await asyncpg.connect(os.environ["TEST_EVIDENCE_PG_DSN"])
        self.addAsyncCleanup(self.conn.close)
        tx = self.conn.transaction()
        await tx.start()

        # asyncpg decorates rollback, so unittest cannot detect it as a coroutine.
        async def rollback():
            await tx.rollback()
            self.assertFalse(self.conn.is_in_transaction())

        self.addAsyncCleanup(rollback)
        schema = "workflow_test_" + uuid.uuid4().hex
        await self.conn.execute(f'CREATE SCHEMA "{schema}"')
        await self.conn.execute(f'SET LOCAL search_path TO "{schema}"')
        pool = SimpleNamespace(acquire=lambda: nullcontext(self.conn))
        self.enterContext(patch("store._get_pool", new=AsyncMock(return_value=pool)))
        self.enterContext(patch.object(run_state, "_schema_ready_for_pool", set()))
        self.enterContext(patch.object(work_queue, "_schema_ready_for_pool", set()))

    async def enqueue(self, project):
        run = (await run_state.create_workflow_run(project)).run
        return (await work_queue.enqueue_workflow_job(run.run_id, project)).job

    async def test_historical_orphans_are_visible_but_never_claimed_or_rewritten(self):
        job = await self.enqueue("old")
        await work_queue.claim_next_workflow_job()
        # Simulate the old partial write after interruption.
        await self.conn.execute("UPDATE workflow_runs SET status='failed'")
        await self.conn.execute("""
            INSERT INTO workflow_jobs (job_id, run_id, project_id, status)
            VALUES (gen_random_uuid(), gen_random_uuid(), 'missing', 'queued')
        """)
        stale = await self.enqueue("exhausted")
        await self.conn.execute(
            "UPDATE workflow_jobs SET attempt_count = max_attempts WHERE job_id=$1::uuid", stale.job_id
        )
        active = await self.enqueue("live")
        self.assertEqual((await work_queue.claim_next_workflow_job()).job_id, active.job_id)
        before = await self.conn.fetch("SELECT * FROM workflow_jobs ORDER BY job_id")
        posture = await work_queue.get_queue_posture()
        self.assertEqual(posture["orphaned_job_count"], 3)
        self.assertEqual(posture["running_job_count"], 1)
        self.assertEqual(posture["queued_job_count"], 0)
        self.assertIsNone(await work_queue.claim_next_workflow_job())
        for existing in (job, stale):
            with self.assertRaises(work_queue.WorkflowQueueError):
                await work_queue.enqueue_workflow_job(existing.run_id, existing.project_id)
        self.assertIsNone(await work_queue.mark_job_succeeded(job.job_id))
        self.assertEqual(before, await self.conn.fetch("SELECT * FROM workflow_jobs ORDER BY job_id"))

    async def test_recovery_closes_only_matching_jobs_and_rejects_late_worker(self):
        claimed = await self.enqueue("first")
        await work_queue.claim_next_workflow_job()
        queued = await self.enqueue("second")
        await self.conn.execute("UPDATE workflow_runs SET heartbeat_at = NOW() - INTERVAL '2 hours'")
        batch = await run_state.recover_stale_active_runs(exclude_project_ids=["second"])
        self.assertEqual(batch.recovered_count, 1)
        self.assertEqual((await work_queue.get_workflow_job(queued.job_id)).status, "queued")
        single = await run_state.recover_stale_project_run("second")
        self.assertEqual(single.recovered_count, 1)
        replacement = await self.enqueue("first")
        for job in (claimed, queued):
            self.assertIsNone(await run_state.mark_run_running(job.run_id))
            self.assertIsNone(await run_state.mark_run_succeeded(job.run_id))
            self.assertIsNone(await work_queue.mark_job_succeeded(job.job_id))
            closed = await work_queue.get_workflow_job(job.job_id)
            self.assertEqual(closed.status, "failed")
            self.assertEqual(closed.error_summary, run_state.ABANDONED_RUN_ERROR_SUMMARY)
            self.assertIsNotNone(closed.finished_at)
        self.assertEqual((await work_queue.claim_next_workflow_job()).job_id, replacement.job_id)
        self.assertIsNone(await work_queue.claim_next_workflow_job())

    async def test_terminal_change_is_atomic_even_if_job_write_fails(self):
        import asyncpg

        job = await self.enqueue("atomic")
        await work_queue.claim_next_workflow_job()
        await self.conn.execute("ALTER TABLE workflow_jobs ADD CHECK (status <> 'failed')")
        with self.assertRaises(asyncpg.CheckViolationError):
            await run_state.mark_run_failed(job.run_id, error="simulate rejected update")
        self.assertEqual((await run_state.get_workflow_run(job.run_id)).status, "queued")
        self.assertEqual((await work_queue.get_workflow_job(job.job_id)).status, "running")
        await run_state.mark_run_succeeded(job.run_id)
        self.assertIsNone(await run_state.mark_run_failed(job.run_id, error="late failure"))
        finished = await work_queue.get_workflow_job(job.job_id)
        self.assertEqual(finished.status, "succeeded")
        self.assertEqual(finished.error_summary, "")
        self.assertIsNotNone(finished.finished_at)
