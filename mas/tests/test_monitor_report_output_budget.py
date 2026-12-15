"""Regression coverage for false completion after monitor/report token cutoffs."""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import MODEL_ROUTING
from llm_client import LLMResponse
from orchestrator import build_monitor_prompt, build_report_prompt, run_phase_node
from state import PhaseStatus
from tests.test_decision_objects import make_state


def state_for(phase):
    state = make_state("cutoff-regression")
    state.intake_sanitization_findings = {}
    for name in state.phase_status:
        state.phase_status[name] = PhaseStatus.COMPLETED
    state.phase_status[phase] = PhaseStatus.PENDING
    state.report = "Previously generated report"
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

    async def test_kill_switch_still_blocks_provider(self):
        state = state_for("report")
        state.kill_switch_active = True
        with patch("orchestrator.call_llm", new_callable=AsyncMock) as provider:
            await run_phase_node(state, "report")
        provider.assert_not_awaited()
        self.assertEqual(state.phase_status["report"], PhaseStatus.FAILED)


if __name__ == "__main__":
    unittest.main()
