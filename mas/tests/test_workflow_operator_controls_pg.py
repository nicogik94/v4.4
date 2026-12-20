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

    async def test_stale_full_write_rolls_back_without_losing_a_live_control(self):
        await store.save(self.state)
        stale = (await store.list_all())[0]
        other = await store.load(self.project)
        other.brief = "New input"
        await store.save(other)
        await api.kill_project(self.project, api.KillSwitchRequest(reason="Stop"))
        stale.brief = "Old write"
        with self.assertRaises(store.ProjectWriteConflict):
            await store.save(stale)
        _, current = await self.snapshot()
        self.assertTrue(current.kill_switch_active)
        self.assertEqual(current.brief, "New input")
        self.assertEqual(await self.observer.fetchval(
            "SELECT brief FROM projects WHERE id=$1::uuid", self.project
        ), current.brief)
        self.assertNotIn("_edit_revision", (await store.load(self.project)).model_dump())

    async def test_upload_reads_the_edit_committed_while_buffering(self):
        from tempfile import TemporaryDirectory
        from config import UPLOAD_LAYER

        await store.save(self.state)
        started, resume = asyncio.Event(), asyncio.Event()

        class Upload:
            filename, content_type = "notes.txt", "text/plain"

            async def read(self):
                started.set()
                await resume.wait()
                return b"Synthetic project context."

        with TemporaryDirectory() as folder, patch.object(UPLOAD_LAYER, "storage_dir", folder):
            async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
                upload = tasks.create_task(api.upload_project_file(
                    self.project, Upload(), "operator", "context", "knowledge", "", ""
                ))
                await started.wait()
                response = await api.patch_project_input(
                    self.project, api.PatchProjectInputRequest(brief="Edited")
                )
                self.assertEqual(response["status"], "updated")
                self.assertEqual((await self.snapshot())[1].brief, "Edited")
                resume.set()
            self.assertEqual(upload.result()["status"], "uploaded")
            _, saved = await self.snapshot()
            self.assertEqual(saved.brief, "Edited")
            self.assertEqual(len(saved.knowledge_layer.uploaded_files), 1)

    async def test_cross_process_edit_lock_blocks_writers_but_not_emergency_controls(self):
        await store.save(self.state)
        async with self.observer.transaction():
            await self.observer.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                "project-edit:" + self.project,
            )
            for request in (
                api.patch_project_input(self.project, api.PatchProjectInputRequest(brief="Stale")),
                api.run_single_phase_endpoint(self.project, api.RunPhaseRequest(phase="classify")),
                api.run_full_workflow(self.project, api.BackgroundTasks()),
            ):
                with self.assertRaises(api.HTTPException) as blocked:
                    await request
                self.assertEqual(blocked.exception.status_code, 409)
            await api.kill_project(self.project, api.KillSwitchRequest(reason="Stop"))
        _, saved = await self.snapshot()
        self.assertTrue(saved.kill_switch_active)
        self.assertEqual(saved.brief, self.state.brief)
        self.assertFalse(await run_state.has_active_project_run(self.project))

    async def test_manual_phase_excludes_other_writers_and_counts_each_call_once(self):
        from llm_client import LLMResponse

        await store.save(self.state)
        entered, resume = asyncio.Event(), asyncio.Event()

        async def fake(*args, before_attempt, **kwargs):
            self.assertIsNone(await before_attempt.check(None, 0, 0.05))
            entered.set()
            await resume.wait()
            return LLMResponse(
                ok=True, text='{"problem_type":"Complex","confidence":0.93}',
                input_tokens=800, output_tokens=120, cost_usd=0.05, attempt_count=1,
            )

        req = api.RunPhaseRequest(phase="classify")
        with (
            patch.object(orchestrator, "call_llm", side_effect=fake) as provider,
            patch("priors.get_prior_hint", new=AsyncMock(return_value="")),
        ):
            async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
                first = tasks.create_task(api.run_single_phase_endpoint(self.project, req))
                await entered.wait()
                self.assertTrue(await run_state.has_active_project_run(self.project))
                for request in (
                    api.run_single_phase_endpoint(self.project.upper(), req),
                    api.run_full_workflow(self.project, api.BackgroundTasks()),
                    api.patch_project_input(self.project, api.PatchProjectInputRequest(brief="Stale")),
                    api.delete_project(self.project),
                ):
                    with self.assertRaises(api.HTTPException) as blocked:
                        await request
                    self.assertEqual(blocked.exception.status_code, 409)
                self.assertEqual(provider.await_count, 1)
                await api.set_budget_caps(self.project, api.BudgetCapsRequest(max_total_cost_usd=1))
                resume.set()
            self.assertEqual(first.result()["status"], "completed")
            self.assertFalse(await run_state.has_active_project_run(self.project))
            second = await api.run_single_phase_endpoint(self.project, req)
            self.assertEqual(second["status"], "completed")
            self.assertEqual(provider.await_count, 2)

        _, saved = await self.snapshot()
        self.assertEqual(saved.brief, self.state.brief)
        self.assertEqual(saved.budget_caps["max_total_cost_usd"], 1)
        self.assertEqual(saved.budget_consumed["total_tokens"], 1840)
        self.assertEqual(saved.budget_consumed["llm_call_count"], 2)
        self.assertAlmostEqual(saved.budget_consumed["total_cost_usd"], 0.10)
        self.assertEqual(sum(e["event_type"] == "llm_route" for e in saved.policy_audit_log), 2)

    async def test_read_for_edit_waits_for_the_last_worker_commit(self):
        await store.save(self.state)
        run = (await run_state.create_workflow_run(self.project)).run
        worker = await store.load(self.project)
        policy.record_consumption_to_state(worker, 920, 0.05, True)
        check_active = run_state.has_active_project_run

        async def complete_before_check(project_id):
            async with run_state.workflow_owner(run.run_id, self.project):
                await store.save(worker)
            await run_state.mark_run_succeeded(run.run_id)
            return await check_active(project_id)

        with patch.object(run_state, "has_active_project_run", side_effect=complete_before_check):
            await api.patch_project_input(self.project, api.PatchProjectInputRequest(brief="Edited"))
        _, saved = await self.snapshot()
        self.assertEqual(saved.brief, "Edited")
        self.assertEqual(saved.budget_consumed["total_tokens"], 920)

    async def test_manual_phase_releases_reservation_on_error(self):
        await store.save(self.state)
        with patch.object(api, "run_phase_node", side_effect=RuntimeError("Interrupted")):
            with self.assertRaisesRegex(RuntimeError, "Interrupted"):
                await api.run_single_phase_endpoint(self.project, api.RunPhaseRequest(phase="classify"))
        self.assertFalse(await run_state.has_active_project_run(self.project))
        response = await api.patch_project_input(self.project, api.PatchProjectInputRequest(brief="Edited"))
        self.assertEqual(response["status"], "updated")

    async def test_reset_preserves_only_new_failures_after_a_success(self):
        self.state.budget_consumed["consecutive_failures"] = 2
        await store.save(self.state)
        worker = await store.load(self.project)
        policy.record_consumption_to_state(worker, 80, 0.01, True)
        await api.reset_breakers(self.project, api.ResetBreakersRequest())
        policy.record_consumption_to_state(worker, 20, 0.01, False)
        await store.save(worker)
        self.assertEqual((await self.snapshot())[1].budget_consumed["consecutive_failures"], 1)
        policy.record_consumption_to_state(worker, 10, 0.01, False)
        await api.reset_breakers(self.project, api.ResetBreakersRequest())
        await store.save(worker)
        _, saved = await self.snapshot()
        self.assertEqual(saved.budget_consumed["consecutive_failures"], 0)
        self.assertEqual(saved.budget_consumed["total_tokens"], 110)

    async def test_retry_after_failed_validation_only_promotes_the_checkpoint(self):
        from tests.test_workflow_runner import make_completed_state

        state = make_completed_state(self.project)
        await api._save_checkpoint(state, None)
        with patch.object(api.state_coherence, "validate_candidate", side_effect=TimeoutError()):
            with self.assertRaises(TimeoutError):
                await api._accept_completed_analysis(state, None)
        self.assertFalse((await store.load(self.project)).analysis_generation_id)
        await api.set_budget_caps(self.project, api.BudgetCapsRequest(max_total_cost_usd=0))
        background = api.BackgroundTasks()
        with patch.object(orchestrator, "call_llm", side_effect=AssertionError) as provider:
            first = await api.run_full_workflow(self.project, background)
            self.assertEqual(first["status"], "accepted")
            second = await api.run_full_workflow(self.project, background)
            self.assertEqual(second["status"], "already_complete")
            provider.assert_not_awaited()
        self.assertEqual(background.tasks, [])
        _, saved = await self.snapshot()
        self.assertTrue(saved.analysis_generation_id)
        self.assertEqual(saved.budget_caps["max_total_cost_usd"], 0)
        self.assertEqual(await self.observer.fetchval("SELECT count(*) FROM current_analysis_generations"), 1)

    async def test_rebind_after_committed_promotion_does_not_duplicate_generation(self):
        from tests.test_workflow_runner import make_completed_state

        state = make_completed_state(self.project)
        await api._save_checkpoint(state, None)
        # Reproduce the historical split transaction directly. New writes
        # cannot commit just the promotion and lose the working-copy binding.
        pool = await store._project_pool()
        candidate = await api.state_coherence.create_candidate(
            pool, state, workflow_identity=api.state_coherence.workflow_fingerprint(
                state, code_version=api.APP_VERSION
            ), expected_base_generation_id=None,
        )
        await api.state_coherence.validate_candidate(pool, candidate.generation_id)
        await api.state_coherence.promote_candidate(
            pool, candidate.generation_id, expected_base_generation_id=None,
        )
        self.assertFalse((await store.load(self.project)).analysis_generation_id)
        background = api.BackgroundTasks()
        result = await api.run_full_workflow(self.project, background)
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(background.tasks, [])
        self.assertEqual((await store.load(self.project)).analysis_generation_id, state.analysis_generation_id)
        self.assertEqual(await self.observer.fetchval("SELECT count(*) FROM analysis_generations"), 1)

    async def test_unverified_checkpoint_requires_review_instead_of_implicit_promotion(self):
        from tests.test_workflow_runner import make_completed_state

        await store.save(make_completed_state(self.project))
        background = api.BackgroundTasks()
        with self.assertRaises(api.HTTPException) as rejected:
            await api.run_full_workflow(self.project, background)
        self.assertEqual(rejected.exception.status_code, 409)
        self.assertEqual(background.tasks, [])
        self.assertEqual(await self.observer.fetchval("SELECT count(*) FROM analysis_generations"), 0)

    async def test_changed_input_cannot_promote_pending_analysis(self):
        from tests.test_workflow_runner import make_completed_state

        await api._save_checkpoint(make_completed_state(self.project), None)
        await api.set_risk_classification(
            self.project, api.RiskClassificationRequest(classification="high_risk", rationale="Recheck")
        )
        with self.assertRaises(api.HTTPException) as rejected:
            await api.run_full_workflow(self.project, api.BackgroundTasks())
        self.assertEqual(rejected.exception.status_code, 409)
        self.assertEqual(await self.observer.fetchval("SELECT count(*) FROM analysis_generations"), 0)

    async def test_risk_edit_cannot_relabel_output_at_any_acceptance_boundary(self):
        from tests.test_workflow_runner import make_completed_state

        for when in ("during_phase", "after_checkpoint", "after_validation", "change_back"):
            with self.subTest(when=when):
                pid = str(uuid4())
                state = make_completed_state(pid)
                state.report = None
                state.phase_status["report"] = PhaseStatus.PENDING
                await store.save(state)
                checkpoint, validate = api._save_checkpoint, api.state_coherence.validate_candidate

                async def change_risk():
                    await api.set_risk_classification(pid, api.RiskClassificationRequest(
                        classification="high_risk", rationale="Independent assessment"
                    ))

                async def simulate(s, phase):
                    policy.record_consumption_to_state(s, 920, 0.05, True)
                    s.phase_status[phase] = PhaseStatus.COMPLETED
                    s.report = "Written under earlier inputs."
                    if when in ("during_phase", "change_back"):
                        await change_risk()
                    if when == "change_back":
                        await api.set_risk_classification(pid, api.RiskClassificationRequest(
                            classification=state.risk_classification,
                            rationale=state.risk_classification_rationale,
                        ))
                    return s

                async def persist(s, base):
                    await checkpoint(s, base)
                    if when == "after_checkpoint":
                        await change_risk()

                async def check(pool, generation):
                    await validate(pool, generation)
                    if when == "after_validation":
                        await change_risk()

                with (
                    patch.object(api, "run_phase_node", simulate),
                    patch.object(api, "_save_checkpoint", persist),
                    patch.object(api.state_coherence, "validate_candidate", check),
                    self.assertRaises(store.ProjectWriteConflict),
                ):
                    await api.run_single_phase_endpoint(pid, api.RunPhaseRequest(phase="report"))

                final = await store.load(pid)
                self.assertFalse(final.analysis_generation_id)
                self.assertFalse(final._pending_acceptance)
                self.assertEqual(final.budget_consumed["total_tokens"], 920)
                self.assertEqual(final.budget_consumed["llm_call_count"], 1)
                self.assertFalse(await run_state.has_active_project_run(pid))
                self.assertIsNone(await api._current_generation_id(final))
                if when != "change_back":
                    self.assertEqual(final.risk_classification, "high_risk")
                if when in ("during_phase", "change_back"):
                    self.assertIsNone(final.report)
                else:
                    self.assertIsNone((await api.get_full_state(pid))["report"])
                    for request in (
                        api.get_report(pid), api.export_project(pid, "pdf"),
                        api.export_project_profile(pid, "report", "docx"),
                    ):
                        with self.assertRaises(api.HTTPException) as rejected:
                            await request
                        self.assertEqual(rejected.exception.status_code, 409)

    async def test_interrupted_promotion_rolls_back_and_retries_without_provider(self):
        from tests.test_workflow_runner import make_completed_state

        state = make_completed_state(self.project)
        await api._save_checkpoint(state, None)
        await api.set_budget_caps(self.project, api.BudgetCapsRequest(max_total_cost_usd=0))
        tasks = api.BackgroundTasks()
        write = store._write_snapshot

        async def interrupt(conn, working, **kwargs):
            await write(conn, working, **kwargs)
            # Within this transaction promotion and binding are present.
            self.assertTrue(await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM current_analysis_generations)"
            ))
            # No separate session can have observed half an acceptance.
            self.assertFalse(await self.observer.fetchval(
                "SELECT EXISTS (SELECT 1 FROM current_analysis_generations)"
            ))
            raise TimeoutError("synthetic interruption")

        with patch.object(orchestrator, "call_llm", side_effect=AssertionError) as provider:
            for _ in range(2):
                with patch.object(store, "_write_snapshot", interrupt), self.assertRaises(TimeoutError):
                    await api.run_full_workflow(self.project, tasks)
                pending = await store.load(self.project)
                self.assertTrue(pending._pending_acceptance)
                self.assertFalse(pending.analysis_generation_id)
                self.assertIsNone(await api._current_generation_id(pending))
            self.assertEqual((await api.run_full_workflow(self.project, tasks))["status"], "accepted")
            self.assertEqual((await api.run_full_workflow(self.project, tasks))["status"], "already_complete")
            provider.assert_not_awaited()
        self.assertEqual(tasks.tasks, [])
        saved = await store.load(self.project)
        self.assertEqual(saved.analysis_generation_id, await api._current_generation_id(saved))
        self.assertTrue(saved.analysis_generation_id)
        self.assertEqual(saved.budget_caps["max_total_cost_usd"], 0)
        self.assertEqual(await self.observer.fetchval(
            "SELECT count(*) FROM analysis_generations WHERE lifecycle_status='accepted'"
        ), 1)

    async def test_recover_old_split_after_budget_change_but_refuse_unrelated_report(self):
        from tests.test_workflow_runner import make_completed_state

        pool = await store._project_pool()
        for changed in (False, True):
            with self.subTest(changed=changed):
                pid = str(uuid4())
                await api._save_checkpoint(make_completed_state(pid), None)
                await api.set_budget_caps(pid, api.BudgetCapsRequest(max_total_cost_usd=0))
                retry = await store.load(pid)
                if changed:
                    retry.report = "Different report on the same input."
                candidate = await api.state_coherence.create_candidate(
                    pool, retry, workflow_identity=retry._pending_acceptance["workflow"],
                    expected_base_generation_id=None,
                )
                await api.state_coherence.validate_candidate(pool, candidate.generation_id)
                await api.state_coherence.promote_candidate(
                    pool, candidate.generation_id, expected_base_generation_id=None,
                )
                tasks = api.BackgroundTasks()
                if changed:
                    with self.assertRaises(api.HTTPException) as rejected:
                        await api.run_full_workflow(pid, tasks)
                    self.assertEqual(rejected.exception.status_code, 409)
                    self.assertFalse((await store.load(pid)).analysis_generation_id)
                else:
                    result = await api.run_full_workflow(pid, tasks)
                    self.assertEqual(result["status"], "accepted")
                    self.assertEqual((await store.load(pid)).analysis_generation_id, candidate.generation_id)
                self.assertEqual(tasks.tasks, [])

    async def assert_report_withheld(self, pid):
        response = await api.get_full_state(pid)
        self.assertIsNone(response["report"])
        self.assertTrue(response["report_awaiting_acceptance"])
        for endpoint, args in (
            (api.get_report, ()),
            (api.export_project, ("pdf",)),
            (api.export_project, ("docx",)),
            (api.export_project_profile, ("report", "pdf")),
            (api.export_project_profile, ("report", "docx")),
        ):
            with self.assertRaises(api.HTTPException) as error:
                await endpoint(pid, *args)
            self.assertEqual(error.exception.status_code, 409)

    async def test_acceptance_only_cannot_launch_phases_after_a_concurrent_edit(self):
        from tests.test_workflow_runner import make_completed_state

        for changed in (True, False):
            with self.subTest(changed=changed):
                pid = str(uuid4())
                await api._save_checkpoint(make_completed_state(pid), None)
                view = await api.get_full_state(pid)
                self.assertTrue(view["report_acceptance_retryable"])
                background = api.BackgroundTasks()
                with patch.object(api, "_acquire_project_run", side_effect=AssertionError) as reserve:
                    if changed:
                        await api.patch_project_input(pid, api.PatchProjectInputRequest(output_language="es-MX"))
                        self.assertFalse((await api.get_full_state(pid))["report_acceptance_retryable"])
                        with self.assertRaises(api.HTTPException) as rejected:
                            await api.run_full_workflow(pid, background, accept_only=True)
                        self.assertEqual(rejected.exception.status_code, 409)
                        await self.assert_report_withheld(pid)
                    else:
                        result = await api.run_full_workflow(pid, background, accept_only=True)
                        self.assertEqual(result["status"], "accepted")
                        self.assertTrue((await api.get_report(pid))["report"])
                    reserve.assert_not_called()
                self.assertEqual(background.tasks, [])

    async def test_delivery_requires_provenance_after_presentation_changes(self):
        from tests.test_workflow_runner import make_completed_state
        from state import REPORT_MODE_DECISION_MEMO_PILOT_PLAN

        for mode in ("pending", "revoked", "accepted_then_revoked", "accepted"):
            with self.subTest(mode=mode):
                pid = str(uuid4())
                original = make_completed_state(pid)
                original.report = "Synthetic report from the original input."
                await api._save_checkpoint(original, None)
                if mode.startswith("accepted"):
                    await api._accept_completed_analysis(original, None)
                if mode.endswith("revoked"):
                    await api.set_risk_classification(pid, api.RiskClassificationRequest(
                        classification="high_risk", rationale="Reassessed",
                    ))
                if mode != "accepted":
                    await self.assert_report_withheld(pid)
                for update in (
                    {"output_language": "es-MX"},
                    {"report_mode": REPORT_MODE_DECISION_MEMO_PILOT_PLAN},
                    {"output_language": "en", "report_mode": "standard"},
                ):
                    await api.patch_project_input(pid, api.PatchProjectInputRequest(**update))
                    await api.set_budget_caps(pid, api.BudgetCapsRequest(max_total_cost_usd=0))
                    saved = await store.load(pid)
                    self.assertEqual(saved.phase_status["report"], PhaseStatus.STALE)
                    self.assertEqual(saved.report, original.report)
                    self.assertNotIn("_accepted_history", saved.model_dump())
                    if mode == "accepted":
                        self.assertEqual((await api.get_report(pid))["report"], original.report)
                    else:
                        await self.assert_report_withheld(pid)
                if mode == "accepted":
                    # A real input change revokes even a historical view.
                    for risk in ("high_risk", original.risk_classification):
                        await api.set_risk_classification(pid, api.RiskClassificationRequest(
                            classification=risk, rationale=original.risk_classification_rationale,
                        ))
                        await self.assert_report_withheld(pid)

    async def test_detached_display_edit_cannot_restore_acceptance_after_risk_round_trip(self):
        from tests.test_workflow_runner import make_completed_state

        original = make_completed_state(self.project)
        await api._save_checkpoint(original, None)
        await api._accept_completed_analysis(original, None)
        stale = await store.load(self.project)
        self.assertTrue(stale.analysis_generation_id)
        for risk in ("high_risk", original.risk_classification):
            await api.set_risk_classification(self.project, api.RiskClassificationRequest(
                classification=risk, rationale=original.risk_classification_rationale,
            ))
        await self.assert_report_withheld(self.project)
        stale.project_name = "Renamed while controls were changing"
        await store.save(stale)
        self.assertFalse((await store.load(self.project)).analysis_generation_id)
        await self.assert_report_withheld(self.project)

    async def test_legacy_first_risk_edit_cannot_bootstrap_prior_text_with_new_risk(self):
        from tests.test_workflow_runner import make_completed_state

        for risk in ("high_risk", "minimal_risk"):
            with self.subTest(classification=risk):
                pid = str(uuid4())
                original = make_completed_state(pid)
                await store.save(original)
                await self.observer.execute(
                    "UPDATE state_snapshots SET state_json = state_json - 'effective_input_snapshot_id' "
                    "- 'analysis_generation_id' WHERE project_id = $1::uuid", pid,
                )
                await api.set_risk_classification(pid, api.RiskClassificationRequest(
                    classification=risk, rationale="Material rationale change",
                ))
                await store.list_all()
                saved = await store.load(pid)
                self.assertTrue(saved.effective_input_snapshot_id)
                self.assertFalse(saved.analysis_generation_id)
                self.assertEqual(saved.report, original.report)
                self.assertEqual(await self.observer.fetchval(
                    "SELECT count(*) FROM analysis_generations WHERE project_id = $1::uuid", pid
                ), 0)
                await self.assert_report_withheld(pid)

    async def test_recovery_settles_only_the_late_batch_and_never_replaces_the_new_owner(self):
        from tests.test_workflow_runner import make_completed_state

        for replace in (False, True):
            with self.subTest(replace=replace):
                pid = str(uuid4())
                await store.save(ProjectState(project_id=pid, project_name="Synthetic", brief="Original"))
                background = api.BackgroundTasks()
                result = await api.run_full_workflow(pid, background)
                pending, resume = asyncio.Event(), asyncio.Event()
                phases, acks = [], []
                receipt = {}
                settle = store.reconcile_usage

                async def simulate(s, phase):
                    phases.append(phase)
                    if len(phases) == 1:
                        s.classify = make_completed_state(pid).classify
                        policy.record_consumption_to_state(s, 100, 0.01, True)
                        s.phase_status[phase] = PhaseStatus.COMPLETED
                    else:
                        pending.set()
                        await resume.wait()
                        policy.record_consumption_to_state(s, 900, 0.05, False)
                        policy.record_consumption_to_state(s, 20, 0.01, True)
                        receipt.update(s._phase_usage)
                        s.brief = "Late output"
                        s.phase_status[phase] = PhaseStatus.COMPLETED
                    return s

                async def lose_ack(project, usage):
                    await settle(project, usage)
                    acks.append(dict(usage))
                    if len(acks) == 1:
                        raise TimeoutError("Lost settlement acknowledgement")

                with (
                    patch.object(orchestrator, "run_phase_node", simulate),
                    patch.object(store, "reconcile_usage", lose_ack),
                ):
                    async with asyncio.timeout(15), asyncio.TaskGroup() as workers:
                        workers.create_task(background())
                        await pending.wait()
                        await api.set_budget_caps(pid, api.BudgetCapsRequest(max_total_cost_usd=5))
                        await self.observer.execute(
                            "UPDATE workflow_runs SET heartbeat_at=NOW()-INTERVAL '2 hours' "
                            "WHERE run_id=$1::uuid", result["run_id"],
                        )
                        recovery = (
                            await run_state.recover_stale_active_runs() if replace
                            else await run_state.recover_stale_project_run(pid)
                        )
                        self.assertEqual(recovery.recovered_count, 1)
                        current = await store.load(pid)
                        self.assertEqual(current.phase_status[phases[-1]], PhaseStatus.FAILED)
                        self.assertEqual(current.budget_consumed["total_tokens"], 100)
                        if replace:
                            new = (await run_state.create_workflow_run(pid)).run
                            await run_state.mark_run_running(new.run_id, current_phase=phases[-1])
                            async with run_state.workflow_owner(new.run_id, pid):
                                current.phase_status[phases[-1]] = PhaseStatus.RUNNING
                                await store.save(current, checkpoint=True)
                        resume.set()

                self.assertEqual(len(phases), 2)
                self.assertEqual(acks, [receipt, receipt])
                self.assertEqual(receipt["total_tokens"], 920)
                await settle(pid, receipt)
                if replace:
                    # Loaded before settlement. The later checkpoint has to
                    # merge exactly one receipt without losing its own usage.
                    async with run_state.workflow_owner(new.run_id, pid):
                        policy.record_consumption_to_state(current, 80, 0.02, True)
                        await store.save(current, checkpoint=True)
                final = await store.load(pid)
                self.assertEqual(final.brief, "Original")
                self.assertEqual(final.budget_caps["max_total_cost_usd"], 5)
                self.assertEqual(final.budget_consumed["total_tokens"], 1100 if replace else 1020)
                self.assertEqual(final.budget_consumed["llm_call_count"], 4 if replace else 3)
                self.assertAlmostEqual(final.budget_consumed["total_cost_usd"], 0.09 if replace else 0.07)
                self.assertEqual(final.phase_status[phases[-1]], PhaseStatus.RUNNING if replace else PhaseStatus.FAILED)
                self.assertEqual(
                    [e["event_type"] for e in final.policy_audit_log if e["event_type"].startswith("workflow_usage")],
                    ["workflow_usage_saved", "workflow_usage_reconciled"],
                )

    async def test_lost_checkpoint_ack_does_not_charge_a_saved_workflow_batch_twice(self):
        await store.save(self.state)
        background = api.BackgroundTasks()
        run = await api.run_full_workflow(self.project, background)
        persist = api._save_checkpoint
        responses = []

        async def lose_ack(s, base):
            await persist(s, base)
            if responses:
                raise TimeoutError("Lost checkpoint acknowledgement")

        async def simulate(s, phase):
            responses.append(phase)
            policy.record_consumption_to_state(s, 920, 0.05, False)
            s.phase_status[phase] = PhaseStatus.FAILED
            return s

        with patch.object(api, "_save_checkpoint", lose_ack), patch.object(orchestrator, "run_phase_node", simulate):
            await background()
        final = await store.load(self.project)
        self.assertEqual(responses, ["classify"])
        self.assertEqual(final.budget_consumed["total_tokens"], 920)
        self.assertEqual(final.budget_consumed["llm_call_count"], 1)
        self.assertEqual((await run_state.get_workflow_run(run["run_id"])).status, "failed")
        self.assertEqual(
            [e["event_type"] for e in final.policy_audit_log if e["event_type"].startswith("workflow_usage")],
            ["workflow_usage_saved"],
        )

    async def test_reclaim_in_flight_manual_response_only_settles_usage_once(self):
        await store.save(self.state)
        receipt = {}

        async def lose_owner(s, phase):
            run = await run_state.get_active_project_run(self.project)
            await run_state.mark_run_failed(run.run_id, error="synthetic loss")
            async with run_state.workflow_owner(None, self.project):
                replacement = await store.load(self.project)
                replacement.brief = "New owner"
                await store.save(replacement)
            policy.record_consumption_to_state(s, 920, 0.05, True)
            receipt.update(s._phase_usage)
            s.brief = "Expired writer"
            s.phase_status[phase] = PhaseStatus.COMPLETED
            return s

        settle = store.reconcile_usage
        acknowledgements = []

        async def lose_first_ack(pid, usage):
            await settle(pid, usage)
            acknowledgements.append(pid)
            if len(acknowledgements) == 1:
                raise TimeoutError("Lost acknowledgement")

        with (
            patch.object(api, "run_phase_node", lose_owner),
            patch.object(store, "reconcile_usage", lose_first_ack),
            self.assertRaises(run_state.WorkflowRunStateError),
        ):
            await api.run_single_phase_endpoint(self.project, api.RunPhaseRequest(phase="classify"))
        self.assertEqual(acknowledgements, [self.project, self.project])
        # An ambiguous acknowledgement must never double the charge.
        await store.reconcile_usage(self.project, receipt)
        _, final = await self.snapshot()
        self.assertEqual(final.brief, "New owner")
        self.assertEqual(final.budget_consumed["total_tokens"], 920)
        self.assertEqual(final.budget_consumed["llm_call_count"], 1)
        self.assertAlmostEqual(final.budget_consumed["total_cost_usd"], 0.05)
        self.assertEqual(sum(e["event_type"] == "manual_usage_reconciled" for e in final.policy_audit_log), 1)
        self.assertNotIn(self.project, api.running)

    async def test_aged_manual_phase_keeps_its_reservation_and_emergency_stop(self):
        await store.save(self.state)

        async def simulate(s, phase):
            self.assertIn(self.project, api.running)
            await self.observer.execute(
                "UPDATE workflow_runs SET heartbeat_at = NOW() - INTERVAL '2 hours' WHERE project_id=$1",
                self.project,
            )
            # A different server has no access to api.running.
            posture = await run_state.get_run_state_posture(local_running_project_ids=())
            self.assertEqual(posture["recovered_count"], 0)
            self.assertTrue(await run_state.has_active_project_run(self.project))
            self.assertFalse((await run_state.create_workflow_run(self.project)).created)
            await api.kill_project(self.project, api.KillSwitchRequest(reason="Halt"))
            policy.record_consumption_to_state(s, 920, 0.05, True)
            s.phase_status[phase] = PhaseStatus.FAILED
            return s

        with patch.object(api, "run_phase_node", simulate):
            await api.run_single_phase_endpoint(self.project, api.RunPhaseRequest(phase="classify"))
        _, saved = await self.snapshot()
        self.assertTrue(saved.kill_switch_active)
        self.assertEqual(saved.budget_consumed["total_tokens"], 920)
        self.assertEqual(saved.budget_consumed["llm_call_count"], 1)
        self.assertNotIn(self.project, api.running)
        self.assertFalse(await run_state.has_active_project_run(self.project))
