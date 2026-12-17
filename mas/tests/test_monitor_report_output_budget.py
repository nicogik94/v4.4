"""Regression coverage for false completion after monitor/report token cutoffs."""
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import MODEL_ROUTING
from knowledge.files import ingest_uploaded_file
from llm_client import LLMResponse, _unusable_output_response
from orchestrator import build_monitor_prompt, build_report_prompt, run_phase_node
from report_freshness import assess_report_freshness, build_report_generation_metadata
from state import PhaseStatus
from tests.test_decision_objects import make_state


def state_for(phase):
    state = make_state("cutoff-regression")
    state.intake_sanitization_findings = {}
    for name in state.phase_status:
        state.phase_status[name] = PhaseStatus.COMPLETED
    state.phase_status[phase] = PhaseStatus.PENDING
    state.report = "Previously generated report"
    state.report_output_mode = state.report_mode
    state.report_output_language = state.output_language
    for name in ("audit", "strategy", "monitor", "report"):
        state.phase_summaries[name] = "Previous summary"
        state.phase_run_completed_at[name] = "2026-01-01T00:00:00"
        if name != "monitor":
            state.analysis_input_attestations[name] = {"knowledge": {"status": "used"}}
    return state


def response(text, reason="end_turn"):
    return LLMResponse(text=text, ok=True, stop_reason=reason,
                       input_tokens=20, output_tokens=10, cost_usd=0.01)


class TestOutputContract(unittest.TestCase):
    def test_response_reservation_is_possible(self):
        c = MODEL_ROUTING["report"]
        self.assertGreaterEqual(c.max_tokens - c.thinking_budget, c.min_response_tokens)
        self.assertGreaterEqual(c.min_response_tokens, 10000)

    def test_full_operator_question_and_context_survive_into_both_prompts(self):
        state = state_for("report")
        state.brief = "brief " * 300 + "FINAL_DECISION_QUESTION"
        state.data = "Operator context with conditional threshold"
        context = "START_DOCUMENT " + "document text " * 15000 + " END_DOCUMENT"
        report = build_report_prompt(state, knowledge_retrieval_section=context)
        monitor = build_monitor_prompt(state)
        for prompt in (report, monitor):
            self.assertIn(state.brief, prompt)
            self.assertIn(state.data, prompt)
        self.assertIn(context, report)
        self.assertIn("1800 words", report)
        self.assertIn("1000 words", monitor)
        self.assertNotIn("Proposed experimental thresholds may appear only when explicitly labeled Proposed operator threshold", report)


class TestCompletionGuard(unittest.IsolatedAsyncioTestCase):
    async def invoke(self, phase, responses):
        state = state_for(phase)
        audit = state.audit.model_dump()
        strategy = state.strategy.model_dump()
        with patch("orchestrator.call_llm", new_callable=AsyncMock, side_effect=responses) as provider, patch("priors.get_prior_hint", new_callable=AsyncMock, return_value=""):
            await run_phase_node(state, phase)
        self.assertEqual(state.audit.model_dump(), audit)
        self.assertEqual(state.strategy.model_dump(), strategy)
        self.assertEqual(state.budget_consumed["llm_call_count"], provider.await_count)
        return state, provider

    async def test_cut_report_is_not_completed_or_logged_as_generated(self):
        state, provider = await self.invoke("report", [response("# Appendix\nA sentence cut at", "max_tokens")])
        self.assertEqual(provider.await_count, 1)
        self.assertEqual(state.phase_status["report"], PhaseStatus.FAILED)
        self.assertIsNone(state.report)
        self.assertEqual(state.phase_failure_details["report"].category, "output_truncated")
        self.assertFalse(any(x["event_type"] == "report_generated" for x in state.policy_audit_log))

    async def test_monitor_cutoff_cannot_be_salvaged_into_defaults(self):
        text = '{"ooda_schedule":{"daily":[]},"circuit_breakers":[],"canaries":[],"chaos_drills":[],"commitment_rationale":"cut'
        state, provider = await self.invoke("monitor", [response(text, "max_tokens")])
        self.assertEqual(provider.await_count, 1)
        self.assertEqual(state.phase_status["monitor"], PhaseStatus.FAILED)
        self.assertIsNone(state.monitor)
        self.assertIsNone(state.report)
        self.assertEqual(state.phase_failure_details["monitor"].category, "output_truncated")

    async def test_even_parseable_monitor_with_cutoff_is_rejected(self):
        payload = state_for("monitor").monitor.model_dump_json()
        state, _ = await self.invoke("monitor", [response(payload, "max_tokens")])
        self.assertEqual(state.phase_status["monitor"], PhaseStatus.FAILED)

    async def test_existing_json_repair_retry_also_checks_stop_reason(self):
        payload = state_for("monitor").monitor.model_dump_json()
        state, provider = await self.invoke("monitor", [response("not JSON"), response(payload, "max_tokens")])
        self.assertEqual(provider.await_count, 2)
        self.assertEqual(state.phase_failure_details["monitor"].category, "output_truncated")

    async def test_normal_monitor_still_completes(self):
        payload = state_for("monitor").monitor.model_dump_json()
        state, _ = await self.invoke("monitor", [response(payload)])
        self.assertEqual(state.phase_status["monitor"], PhaseStatus.COMPLETED)
        self.assertEqual(state.monitor.commitment_score, 81)

    async def test_normal_report_still_completes(self):
        text = "# Decision\nCollect evidence before investing."
        state, _ = await self.invoke("report", [response(text)])
        self.assertEqual(state.phase_status["report"], PhaseStatus.COMPLETED)
        self.assertEqual(state.report, text)

    async def test_empty_report_fails(self):
        state, _ = await self.invoke("report", [response("  ")])
        self.assertEqual(state.phase_failure_details["report"].category, "empty_output")

    def assert_output_cleared(self, state, phase):
        self.assertIsNone(getattr(state, phase))
        self.assertNotIn(phase, state.phase_summaries)
        self.assertNotIn(phase, state.phase_run_completed_at)
        self.assertNotIn(phase, state.analysis_input_attestations)
        if phase == "report":
            self.assertIsNone(state.report_output_language)
            self.assertIsNone(state.report_output_mode)

    async def test_empty_adapter_failures_invalidate_outputs_on_first_call_and_repair(self):
        for phase, repair in (("report", False), ("monitor", False), ("monitor", True)):
            for reason, category in (("end_turn", "empty_output"), ("max_tokens", "output_truncated")):
                with self.subTest(phase=phase, repair=repair, reason=reason):
                    failure = _unusable_output_response(
                        provider="anthropic", model="test", text="  ", stop_reason=reason,
                        input_tokens=10, output_tokens=5, cache_read_tokens=0, latency_ms=1,
                    )
                    self.assertFalse(failure.ok)
                    responses = [response("bad JSON"), failure] if repair else [failure]
                    state, provider = await self.invoke(phase, responses)
                    self.assertEqual(provider.await_count, len(responses))
                    self.assertEqual(state.phase_failure_details[phase].category, category)
                    self.assertEqual(state.phase_status[phase], PhaseStatus.FAILED)
                    self.assert_output_cleared(state, phase)
                    if phase == "monitor":
                        self.assertEqual(state.phase_status["report"], PhaseStatus.STALE)
                        self.assert_output_cleared(state, "report")
                    self.assertIn("strategy", state.analysis_input_attestations)

    async def test_incomplete_document_coverage_revokes_previous_report_and_metadata(self):
        for phase in ("audit", "strategy", "report"):
            with self.subTest(phase=phase):
                state = state_for(phase)
                state.policy_audit_log.append({
                    "event_type": "report_generated",
                    "details": build_report_generation_metadata(state.report, code_version="test-build"),
                })
                with patch("knowledge.files._store_upload_bytes", return_value="in-memory"):
                    ingest_uploaded_file(
                        state, filename="legacy.txt", media_type="text/plain",
                        content=b"Legacy source", actor="operator",
                    )
                state.knowledge_layer.items[0].structured_payload.pop("extraction_version")
                with (
                    patch("orchestrator.call_llm", new_callable=AsyncMock) as provider,
                    patch("prediction_ledger.withdraw_predictions", new_callable=AsyncMock),
                ):
                    await run_phase_node(state, phase)
                provider.assert_not_awaited()
                self.assertEqual(state.phase_status[phase], PhaseStatus.FAILED)
                self.assertEqual(state.phase_failure_details[phase].category, "document_coverage_incomplete")
                self.assert_output_cleared(state, phase)
                self.assert_output_cleared(state, "report")
                self.assertEqual(assess_report_freshness(state, current_version="test-build").status, "no_report")
                self.assertTrue(any(e["event_type"] == "report_generated" for e in state.policy_audit_log))

    async def test_blocked_replacement_revokes_current_report_and_preserves_generation_history(self):
        import api

        for phase in ("audit", "monitor", "report"):
            for block in ("kill_switch", "budget"):
                with self.subTest(phase=phase, block=block):
                    state = state_for(phase)
                    event = {
                        "event_type": "report_generated",
                        "details": build_report_generation_metadata(state.report, code_version="test-build"),
                    }
                    state.policy_audit_log.append(event)
                    self.assertTrue(assess_report_freshness(state, current_version="test-build").is_fresh)
                    if block == "kill_switch":
                        state.kill_switch_active = True
                    else:
                        state.budget_consumed["llm_call_count"] = state.budget_caps["max_llm_calls"]
                    with patch("orchestrator.call_llm", new_callable=AsyncMock) as provider:
                        await run_phase_node(state, phase)
                    provider.assert_not_awaited()
                    self.assertEqual(state.phase_status[phase], PhaseStatus.FAILED)
                    self.assertEqual(state.phase_failure_details[phase].category, "policy_blocked")
                    self.assert_output_cleared(state, phase)
                    self.assert_output_cleared(state, "report")
                    if phase != "report":
                        self.assertEqual(state.phase_status["report"], PhaseStatus.STALE)
                    self.assertEqual(assess_report_freshness(state, current_version="test-build").status, "no_report")
                    self.assertIn(event, state.policy_audit_log)
                    with patch.object(api.store, "load", new_callable=AsyncMock, return_value=state):
                        with self.assertRaises(api.HTTPException) as missing:
                            await api.get_report(state.project_id)
                    self.assertEqual(missing.exception.status_code, 404)

    async def test_prerequisite_rejection_clears_previous_report_attestation(self):
        state = state_for("report")
        state.phase_status["monitor"] = PhaseStatus.FAILED
        with patch("orchestrator.call_llm", new_callable=AsyncMock) as provider:
            await run_phase_node(state, "report")
        provider.assert_not_awaited()
        self.assertEqual(state.phase_failure_details["report"].category, "prerequisite_failed")
        self.assert_output_cleared(state, "report")

    async def test_report_rejects_partial_text_with_non_completion_stop(self):
        for reason in ("refusal", "content_filter", "pause_turn", "tool_use", "stop_sequence", "unknown-reason"):
            with self.subTest(reason=reason):
                partial = response("Visible fragment from provider", reason)
                state, provider = await self.invoke("report", [partial])
                self.assertEqual(provider.await_count, 1)
                self.assertEqual(state.phase_status["report"], PhaseStatus.FAILED)
                detail = state.phase_failure_details["report"]
                self.assertEqual(detail.category, "incomplete_output")
                self.assertIn(partial.stop_reason, detail.message)
                self.assertNotIn(partial.text, detail.message)
                self.assertNotIn("unknown-reason", detail.message)
                self.assert_output_cleared(state, "report")
                self.assertFalse(any(e["event_type"] == "report_generated" for e in state.policy_audit_log))

    async def test_monitor_rejects_valid_json_on_refusal_even_during_repair(self):
        payload = state_for("monitor").monitor.model_dump_json()
        for repair in (False, True):
            with self.subTest(repair=repair):
                attempts = [response("bad JSON")] if repair else []
                attempts.append(response(payload, "refusal"))
                state, provider = await self.invoke("monitor", attempts)
                self.assertEqual(provider.await_count, len(attempts))
                self.assertEqual(state.phase_failure_details["monitor"].category, "incomplete_output")
                self.assert_output_cleared(state, "monitor")
                self.assert_output_cleared(state, "report")


if __name__ == "__main__":
    unittest.main()
