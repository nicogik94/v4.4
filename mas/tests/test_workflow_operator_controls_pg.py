"""Committed operator decisions survive a checkpoint from a busy workflow."""
import asyncio
from functools import partial
import os
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import api
import orchestrator
import policy
from runtime import run_state, work_queue
from state import PhaseStatus, ProjectState
import store


SQL = Path(__file__).resolve().parents[1] / "sql"


@unittest.skipUnless(os.getenv("TEST_EVIDENCE_PG_DSN"), "Requires disposable PostgreSQL")
class TestWorkflowOperatorControlsPostgres(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import asyncpg

        # The observer must see committed writes, independently of the pool
        # used by the endpoints and the worker. Neither session sees public.
        schema = "workflow_controls_" + uuid4().hex
        dsn = os.environ["TEST_EVIDENCE_PG_DSN"]
        options = dict(
            server_settings={"search_path": schema, "lock_timeout": "8s"},
            timeout=10,
            command_timeout=15,
        )
        self.observer = await asyncpg.connect(dsn, **options)
        self.addAsyncCleanup(self.observer.close, timeout=5)
        await self.observer.execute(f'CREATE SCHEMA "{schema}"')

        async def drop_schema():
            await self.observer.execute(f'DROP SCHEMA "{schema}" CASCADE')

        self.addAsyncCleanup(drop_schema)
        self.enterContext(patch.object(store, "_mem", {}))
        self.enterContext(patch.object(store, "_pool", None))
        self.enterContext(patch.object(store, "DATABASE_URL", dsn))
        self.enterContext(patch.object(run_state, "_schema_ready_for_pool", set()))
        self.enterContext(patch.object(work_queue, "_schema_ready_for_pool", set()))
        self.addAsyncCleanup(store.close)
        # Exercise the store's own state_snapshots initialization.
        with patch.object(asyncpg, "create_pool", partial(asyncpg.create_pool, **options)):
            pool = await store._get_pool()
        self.assertIsNotNone(pool)
        async with pool.acquire() as conn:
            for script in ("init.sql", "v64_decision_state_coherence_foundation.sql"):
                await conn.execute((SQL / script).read_text(encoding="utf-8"))

        self.project = str(uuid4())
        self.state = ProjectState(
            project_id=self.project, project_name="Synthetic", brief="Review the example."
        )

    async def snapshot(self):
        row = await self.observer.fetchrow(
            "SELECT version, state_json FROM state_snapshots WHERE project_id = $1::uuid",
            self.project,
        )
        return row["version"], ProjectState.model_validate_json(row["state_json"])

    async def checkpoint_after(self, endpoint, request, event):
        await store.save(self.state)
        run = (await run_state.create_workflow_run(self.project)).run
        await work_queue.enqueue_workflow_job(run.run_id, self.project)
        job = await work_queue.claim_next_workflow_job()
        self.assertEqual(job.run_id, run.run_id)
        in_phase, resume = asyncio.Event(), asyncio.Event()

        async def simulated_phase(state, phase):
            policy.log_policy_event(state, "synthetic_phase_event", {})
            in_phase.set()
            await resume.wait()
            state.phase_status[phase] = PhaseStatus.FAILED
            return state

        # Start the worker in its own task so the endpoint does not inherit
        # workflow ownership. Give the operator a separate, cold cache as if
        # the request had reached a different API process.
        with patch.object(orchestrator, "run_phase_node", simulated_phase):
            async with asyncio.timeout(25), asyncio.TaskGroup() as tasks:
                tasks.create_task(api._execute_workflow_job(job))
                await in_phase.wait()
                with patch.object(store, "_mem", {}):
                    response = await endpoint(self.project, request)
                self.assertEqual(response["project_id"], self.project)
                version, acknowledged = await self.snapshot()
                resume.set()

        final_version, saved = await self.snapshot()
        # The test must not pass simply because the checkpoint was dropped.
        self.assertGreater(final_version, version)
        self.assertEqual(saved.phase_status[acknowledged.current_phase], PhaseStatus.FAILED)
        self.assertEqual((await work_queue.get_workflow_job(job.job_id)).status, "failed")

        def events(state, name):
            return [item for item in state.policy_audit_log if item["event_type"] == name]

        self.assertEqual(len(events(acknowledged, event)), 1)
        self.assertEqual(events(saved, event), events(acknowledged, event))
        self.assertEqual(events(acknowledged, "synthetic_phase_event"), [])
        self.assertEqual(len(events(saved, "synthetic_phase_event")), 1)
        return acknowledged, saved

    def assert_blocked(self, state, category):
        decision = policy.policy_gate(
            state, "classify", policy.Reversibility.REVERSIBLE_INTERNAL,
            incremental_cost_usd=0.01,
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.breach_category, category)

    async def test_kill_remains_armed(self):
        for state in await self.checkpoint_after(
            api.kill_project, api.KillSwitchRequest(reason="Stop"), "kill_switch_triggered"
        ):
            self.assertTrue(state.kill_switch_active)
            self.assertEqual(state.kill_switch_reason, "Stop")
            self.assert_blocked(state, "kill_switch")

    async def test_lower_cost_cap_still_blocks_spending(self):
        for state in await self.checkpoint_after(
            api.set_budget_caps, api.BudgetCapsRequest(max_total_cost_usd=0), "budget_caps_updated"
        ):
            self.assertEqual(state.budget_caps["max_total_cost_usd"], 0)
            self.assert_blocked(state, "budget")

    async def test_risk_classification_survives(self):
        for state in await self.checkpoint_after(
            api.set_risk_classification,
            api.RiskClassificationRequest(classification="high_risk", rationale="Review"),
            "risk_classification_set",
        ):
            self.assertEqual(state.risk_classification, "high_risk")
            self.assertEqual(state.risk_classification_rationale, "Review")

    async def test_approval_survives(self):
        for state in await self.checkpoint_after(
            api.grant_approval, api.ApprovalRequest(action="report"), "approval_granted"
        ):
            self.assertEqual(state.approvals_granted["report"]["approved_by"], "operator")

    async def test_breaker_reset_survives(self):
        self.state.phase_breakers["report"] = {"state": "open", "failure_count": 3}
        self.state.budget_consumed["consecutive_failures"] = 2
        for state in await self.checkpoint_after(
            api.reset_breakers, api.ResetBreakersRequest(phase="report"), "circuit_breaker_reset"
        ):
            self.assertEqual(state.phase_breakers["report"]["state"], "closed")
            self.assertEqual(state.phase_breakers["report"]["failure_count"], 0)
            self.assertEqual(state.budget_consumed["consecutive_failures"], 0)

    async def test_retry_reads_concurrent_controls_and_preserves_prior_usage(self):
        from llm_client import LLMResponse

        await store.save(self.state)
        worker = await store.load(self.project)
        decisions = []

        async def route(*args, before_attempt, **kwargs):
            decisions.append(await before_attempt.check(None, 0, 0.01))
            # Two requests targeting different fields must serialize on the
            # project, even while a provider response is outstanding.
            await asyncio.gather(
                api.set_budget_caps(self.project, api.BudgetCapsRequest(max_total_cost_usd=0.01)),
                api.kill_project(self.project, api.KillSwitchRequest(reason="Stop")),
            )
            decisions.append(await before_attempt.check(None, 50, 0.01))
            return LLMResponse(
                ok=False, error="Stopped", error_type="kill_switch",
                input_tokens=50, cost_usd=0.01, attempt_count=1,
            )

        with (
            patch.object(orchestrator, "call_llm", side_effect=route),
            patch("priors.get_prior_hint", new=AsyncMock(return_value="")),
        ):
            await orchestrator.run_phase_node(worker, "classify")
        self.assertIsNone(decisions[0])
        self.assertEqual(decisions[1]["category"], "kill_switch")
        await store.save(worker)
        _, saved = await self.snapshot()
        self.assertTrue(saved.kill_switch_active)
        self.assertEqual(saved.budget_caps["max_total_cost_usd"], 0.01)
        self.assertEqual(saved.budget_consumed["total_cost_usd"], 0.01)
        self.assertEqual(saved.budget_consumed["total_tokens"], 50)
        kinds = [event["event_type"] for event in saved.policy_audit_log]
        for event in ("kill_switch_triggered", "budget_caps_updated", "llm_route"):
            self.assertEqual(kinds.count(event), 1)

    async def test_readers_cannot_accept_a_checkpoint_awaiting_promotion(self):
        from tests.test_workflow_runner import make_completed_state

        state = make_completed_state(self.project)
        await store.save(state)
        self.assertTrue(state.effective_input_snapshot_id)
        self.assertFalse(state.analysis_generation_id)
        await store.load(self.project)
        await store.list_all()
        self.assertEqual(await self.observer.fetchval("SELECT count(*) FROM analysis_generations"), 0)
        await api._accept_completed_analysis(state, None)
        self.assertTrue(state.analysis_generation_id)
        self.assertEqual((await store.load(self.project)).analysis_generation_id, state.analysis_generation_id)

    async def test_edit_preserves_bootstrap_for_a_completed_legacy_project(self):
        from tests.test_workflow_runner import make_completed_state

        state = make_completed_state(self.project)
        await store.save(state)
        await self.observer.execute(
            "UPDATE state_snapshots SET state_json = state_json - 'effective_input_snapshot_id' "
            "- 'analysis_generation_id' WHERE project_id = $1::uuid", self.project
        )
        await api.kill_project(self.project, api.KillSwitchRequest(reason="Stop"))
        loaded = await store.load(self.project)
        self.assertTrue(loaded.kill_switch_active)
        self.assertTrue(loaded.analysis_generation_id)
        self.assertEqual(await self.observer.fetchval("SELECT count(*) FROM analysis_generations"), 1)
