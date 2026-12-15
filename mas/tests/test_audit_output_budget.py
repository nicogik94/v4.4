"""Audit output exhaustion must have a compact, bounded recovery path."""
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
from orchestrator import build_audit_prompt, run_phase_node
from state import PhaseStatus
from tests.test_audit_retrieval_integration import make_audit_state, make_audit_payload


def response(text, reason="end_turn"):
    return LLMResponse(text=text, ok=True, stop_reason=reason, model_used="test", input_tokens=1, output_tokens=1, cost_usd=0)


class TestAuditOutputBudget(unittest.TestCase):
    def test_thinking_budget_leaves_declared_visible_output_reservation(self):
        config = MODEL_ROUTING["audit"]
        self.assertEqual(config.max_tokens, 12000)
        self.assertGreaterEqual(config.min_response_tokens, 9000)
        self.assertGreaterEqual(config.max_tokens - config.thinking_budget, config.min_response_tokens)

    def test_output_limits_do_not_clip_documentary_input_or_treat_it_as_measured_data(self):
        context = "DOCUMENT_START " + "source evidence " * 10000 + " DOCUMENT_END"
        prompt = build_audit_prompt(make_audit_state(), knowledge_retrieval_section=context)
        self.assertIn(context, prompt)
        self.assertIn("at most 8 FMEA rows", prompt)
        self.assertIn("including safety", prompt)
        self.assertIn("Label new numeric thresholds as system proposals", prompt)
        self.assertNotIn("REAL DATA PROVIDED", prompt)


class TestAuditCompactRecovery(unittest.IsolatedAsyncioTestCase):
    async def test_cutoff_requests_one_shorter_answer_and_accepts_valid_schema(self):
        state = make_audit_state("compact-recovery")
        truncated = response('{"data_based":true,"fmea":[{"component":"cut off', "max_tokens")
        valid = response(json.dumps(make_audit_payload()))
        with patch("orchestrator.call_llm", new_callable=AsyncMock, side_effect=[truncated, valid]) as provider, patch("priors.get_prior_hint", new_callable=AsyncMock, return_value=""):
            await run_phase_node(state, "audit")
        self.assertEqual(provider.await_count, 2)
        repair_prompt = provider.await_args_list[1].args[2]
        self.assertIn("REGENERATE a shorter audit", repair_prompt)
        self.assertIn("at most 6 FMEA rows", repair_prompt)
        self.assertIn("at most 1500 words", repair_prompt)
        self.assertEqual(state.phase_status["audit"], PhaseStatus.COMPLETED)
        self.assertTrue(state.audit.fmea)
        self.assertNotIn("audit", state.phase_failure_details)

    async def test_repeated_cutoff_stops_with_specific_diagnostic_and_preserves_raw_text(self):
        state = make_audit_state("compact-cutoff")
        text = '{"fmea":[{"component":"incomplete'
        with patch("orchestrator.call_llm", new_callable=AsyncMock, return_value=response(text, "max_tokens")) as provider, patch("priors.get_prior_hint", new_callable=AsyncMock, return_value=""):
            await run_phase_node(state, "audit")
        self.assertEqual(provider.await_count, 2)
        self.assertEqual(state.phase_status["audit"], PhaseStatus.FAILED)
        self.assertIsNone(state.audit)
        self.assertEqual(state.audit_raw, text)
        self.assertEqual(state.phase_failure_details["audit"].category, "output_truncated")

    async def test_invalid_json_without_cutoff_keeps_parse_diagnostic(self):
        state = make_audit_state("bad-json")
        with patch("orchestrator.call_llm", new_callable=AsyncMock, return_value=response("not JSON")) as provider, patch("priors.get_prior_hint", new_callable=AsyncMock, return_value=""):
            await run_phase_node(state, "audit")
        self.assertEqual(provider.await_count, 2)
        self.assertEqual(state.phase_failure_details["audit"].category, "json_parse")
