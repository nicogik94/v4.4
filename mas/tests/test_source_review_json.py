"""Accept harmless JSON envelopes while retaining a fail-closed review gate."""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import source_fidelity as sf
from orchestrator import run_phase_node
from state import PhaseStatus
from tests.test_source_fidelity import protected, review
from tests.test_monitor_report_output_budget import response


class DecoderTests(unittest.TestCase):
    def test_only_formatting_changes_are_accepted(self):
        plain = review("candidate")
        for wrapped in (plain, "\ufeff" + plain, "```json\n" + plain + "\n```",
                        "```JSON\r\n" + plain + "\r\n```", "```\n" + plain + "\n```"):
            with self.subTest(prefix=wrapped[:10]):
                result, passed = sf.validate_review(wrapped, "candidate", {})
                self.assertTrue(passed)
                self.assertEqual(result, json.loads(plain))

    def test_truncated_ambiguous_or_extra_content_is_rejected(self):
        plain = review("candidate")
        for invalid in ("", "   ", "Here is the review:\n" + plain,
                        plain + "\nMore text", plain + plain,
                        "```json\n" + plain, "```json\n" + plain[:-2] + "\n```",
                        "```json\n" + plain + "\n```\n```json\n" + plain + "\n```",
                        "[" + plain + "]", "{broken: " + plain + "}"):
            with self.subTest(prefix=invalid[:20]):
                with self.assertRaises(ValueError):
                    sf.validate_review(invalid, "candidate", {})

    def test_duplicate_keys_and_nonstandard_constants_are_rejected(self):
        for payload in ('{"checks":{},"checks":{}}', '{"a":NaN}', '{"a":Infinity}'):
            with self.assertRaises(ValueError):
                sf.decode_review(payload)

    def test_code_fence_does_not_bypass_evidence_checks(self):
        payload = review("candidate", basis="source", source_ref="doc", source_quote="invented quotation")
        with self.assertRaises(ValueError):
            sf.validate_review("```json\n" + payload + "\n```", "candidate", {"doc": "actual source"})

    def test_code_fence_does_not_turn_a_failed_review_into_a_pass(self):
        payload = review("candidate", issue=True)
        _, passed = sf.validate_review("```json\n" + payload + "\n```", "candidate", {})
        self.assertFalse(passed)


class ReviewIntegration(unittest.IsolatedAsyncioTestCase):
    async def run_report(self, review_reply):
        state = protected("report")
        with patch("orchestrator.call_llm", new_callable=AsyncMock,
                   side_effect=[response("candidate"), review_reply]) as provider, patch("priors.get_prior_hint", new_callable=AsyncMock, return_value=""):
            await run_phase_node(state, "report")
        self.assertEqual(provider.await_count, 2)
        return state

    async def test_fenced_valid_review_completes_without_an_extra_call(self):
        state = await self.run_report(response("```json\n" + review("candidate") + "\n```"))
        self.assertEqual(state.phase_status["report"], PhaseStatus.COMPLETED)
        self.assertEqual(state.report, "candidate")

    async def test_unparseable_response_is_retained_only_as_diagnostic(self):
        text = "Cannot return a review."
        state = await self.run_report(response(text))
        record = state.source_fidelity_reviews["report"]
        self.assertIsNone(state.report)
        self.assertEqual(state.phase_status["report"], PhaseStatus.FAILED)
        self.assertEqual(record["diagnostic"]["review_response_text"], text)
        self.assertEqual(record["diagnostic"]["candidate_text"], "candidate")
        self.assertEqual(record["diagnostic"]["review_response_sha256"], sf.digest(text))
        self.assertEqual(record["status"], "unavailable")
        self.assertFalse(any(e["event_type"] == "report_generated" for e in state.policy_audit_log))
        self.assertNotIn(text, json.dumps(state.policy_audit_log))

    async def test_cutoff_still_fails_even_with_parseable_json(self):
        text = review("candidate")
        state = await self.run_report(response(text, "max_tokens"))
        self.assertIsNone(state.report)
        self.assertEqual(state.source_fidelity_reviews["report"]["diagnostic"]["review_response_text"], text)


if __name__ == "__main__":
    unittest.main()
