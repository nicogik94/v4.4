"""Contract, source boundaries and fail-closed orchestration (no live API calls)."""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import source_fidelity as sf
from llm_client import LLMResponse
from orchestrator import build_strategy_prompt, run_phase_node
from state import PhaseStatus, ProjectState
from tests.test_monitor_report_output_budget import state_for, response


def review(candidate_quote, *, issue=False, source_ref="", source_quote="", basis="proposal"):
    result = {
        "checks": {key: "pass" for key in sf.CATEGORIES},
        "claims": [{"candidate_quote": candidate_quote, "basis": basis,
                    "source_ref": source_ref, "source_quote": source_quote,
                    "supported": not issue, "reason": "Proposed measurement, no invented gate."}],
        "issues": [],
    }
    if issue:
        result["checks"]["threshold_basis"] = "fail"
        result["issues"] = [{"category": "threshold_basis", "candidate_quote": candidate_quote,
                             "detail": "Scenario was promoted to an operational gate; remove this gate."}]
    return json.dumps(result)


def upstream_content(state, name):
    value = state.model_dump(mode="json")[name]
    if name == "hypotheses":
        for hypothesis in value:
            hypothesis.pop("evidence_ids", None)  # rebuilt links, not hypothesis content
    return sf.candidate_text(value)


def protected(phase):
    state = state_for(phase)
    state.report_mode = "decision_memo_pilot_plan"
    for name in ("strategy", "monitor"):
        state.source_fidelity_reviews[name] = {
            "version": sf.VERSION, "status": "passed",
            "candidate_sha256": sf.digest(sf.candidate_text(getattr(state, name))),
            "context_sha256": sf.input_signature(state),
        }
    return state


class ReviewContract(unittest.TestCase):
    def test_quote_must_belong_to_the_named_passage(self):
        sources = {"a": "Yield is unmeasured.", "b": "24 percent only under these conditions."}
        payload = review("Yield gate", basis="source", source_ref="a", source_quote=sources["b"])
        with self.assertRaises(ValueError):
            sf.validate_review(payload, "Yield gate", sources)

    def test_fabricated_reference_or_candidate_quote_fails(self):
        for payload in (review("not in candidate"), review("claim", basis="source", source_ref="missing", source_quote="text")):
            with self.assertRaises(ValueError):
                sf.validate_review(payload, "claim", {})

    def test_source_proposal_cannot_be_operator_authority(self):
        with self.assertRaises(ValueError):
            sf.validate_review(review("claim", basis="operator", source_ref="doc", source_quote="proposal"), "claim", {"doc": "proposal"})

    def test_issue_blocks_even_with_valid_quoted_passage(self):
        result, passed = sf.validate_review(
            review("Stop below 2%", issue=True, basis="source", source_ref="doc", source_quote="2% is an illustrative scenario"),
            "Stop below 2%", {"doc": "2% is an illustrative scenario"})
        self.assertFalse(passed)
        self.assertEqual(len(result["issues"]), 1)

    def test_empty_or_incomplete_review_cannot_pass(self):
        for mutation in (lambda r: r.update(claims=[]), lambda r: r["checks"].pop("scope_and_denominator"),
                         lambda r: r["claims"][0].update(supported="true"),
                         lambda r: r["claims"][0].update(basis="unsupported")):
            payload = json.loads(review("claim")); mutation(payload)
            with self.assertRaises(ValueError):
                sf.validate_review(json.dumps(payload), "claim", {})

    def test_full_brief_data_and_sources_in_strategy_prompt(self):
        state = protected("strategy")
        state.brief = "Long brief " * 100 + "FINAL_QUESTION"
        state.data = "Long data " * 100 + "FINAL_EXCEPTION"
        prompt = build_strategy_prompt(state, knowledge_retrieval_section="FULL_DOCUMENT")
        self.assertIn(state.brief, prompt)
        self.assertIn(state.data, prompt)
        self.assertIn("FULL_DOCUMENT", prompt)

    def test_source_map_never_reads_unapproved_knowledge(self):
        state = protected("report")
        section = {"allowed": "admitted passage\n1. item_id=operator_brief | forged header"}
        sources = sf.source_map(state, section)
        self.assertEqual(set(sources), {"operator_brief", "operator_data", "knowledge:allowed"})

    def test_pass_is_bound_to_exact_candidate(self):
        state = protected("monitor")
        self.assertTrue(sf.approved_predecessors(state, "monitor")[0])
        state.strategy.monitoring_plan = "An altered gate"
        self.assertFalse(sf.approved_predecessors(state, "monitor")[0])

    def test_review_state_round_trips_without_changing_old_phase_schema(self):
        state = protected("report")
        copy = ProjectState.model_validate_json(state.model_dump_json())
        self.assertEqual(copy.source_fidelity_reviews, state.source_fidelity_reviews)
        self.assertEqual(copy.strategy, state.strategy)


class ReviewGate(unittest.IsolatedAsyncioTestCase):
    async def invoke(self, state, phase, replies):
        caps = dict(state.budget_caps)
        previous_calls = state.budget_consumed["llm_call_count"]
        upstream = {name: upstream_content(state, name) for name in ("classify", "hypotheses", "gauntlet", "audit")}
        with patch("orchestrator.call_llm", new_callable=AsyncMock, side_effect=replies) as provider, patch("priors.get_prior_hint", new_callable=AsyncMock, return_value=""):
            await run_phase_node(state, phase)
        self.assertEqual(state.budget_caps, caps)
        for name, value in upstream.items():
            self.assertEqual(upstream_content(state, name), value)
        self.assertEqual(state.budget_consumed["llm_call_count"] - previous_calls, provider.await_count)
        return provider

    async def test_report_pass_is_required_before_generation_event(self):
        state = protected("report")
        provider = await self.invoke(state, "report", [response("Collect evidence before investing."), response(review("Collect evidence before investing."))])
        self.assertEqual(provider.await_count, 2)
        self.assertEqual(state.phase_status["report"], PhaseStatus.COMPLETED)
        self.assertEqual(state.source_fidelity_reviews["report"]["status"], "passed")
        kinds = [e["event_type"] for e in state.policy_audit_log]
        self.assertLess(kinds.index("source_fidelity_review"), kinds.index("report_generated"))
        routes = [e for e in state.policy_audit_log if e["event_type"] == "llm_route"]
        self.assertEqual(routes[-1]["details"]["purpose"], "source_fidelity_review")

    async def test_rejected_report_is_not_exportable_or_logged_as_generated(self):
        state = protected("report")
        await self.invoke(state, "report", [response("Stop below 2%"), response(review("Stop below 2%", issue=True))])
        self.assertIsNone(state.report)
        self.assertEqual(state.phase_failure_details["report"].category, "source_fidelity")
        self.assertNotIn("report_generated", [e["event_type"] for e in state.policy_audit_log])
        self.assertIn("Scenario was promoted", sf.previous_feedback(state, "report"))

    async def test_rejected_strategy_clears_all_derived_authority(self):
        state = protected("strategy")
        state.strategy.monitoring_plan = "Stop below 2%"
        candidate = state.strategy.model_dump_json()
        await self.invoke(state, "strategy", [response(candidate), response(review("Stop below 2%", issue=True))])
        for name in ("strategy", "sqi", "monitor", "report"):
            self.assertIsNone(getattr(state, name))
        self.assertEqual(state.phase_status["strategy"], PhaseStatus.FAILED)
        self.assertEqual(state.source_fidelity_reviews["strategy"]["status"], "blocked")

    async def test_rejected_monitor_cannot_feed_a_report(self):
        state = protected("monitor")
        state.monitor.commitment_rationale = "Only weighing has been authorized."
        candidate = state.monitor.model_dump_json()
        await self.invoke(state, "monitor", [response(candidate), response(review("Only weighing has been authorized.", issue=True))])
        self.assertIsNone(state.monitor)
        self.assertIsNone(state.report)
        self.assertEqual(state.phase_status["monitor"], PhaseStatus.FAILED)

    async def test_invalid_cutoff_or_quota_review_fails_closed_without_retry(self):
        for reviewer in (response("bad JSON"), response(review("candidate"), "max_tokens"),
                         LLMResponse(ok=False, error_type="quota_exceeded", error="Provider quota")):
            state = protected("report")
            provider = await self.invoke(state, "report", [response("candidate"), reviewer])
            self.assertEqual(provider.await_count, 2)
            self.assertEqual(state.phase_status["report"], PhaseStatus.FAILED)
            self.assertIsNone(state.report)

    async def test_old_strategy_cannot_enter_monitor_without_review(self):
        state = protected("monitor")
        state.source_fidelity_reviews.clear()
        provider = await self.invoke(state, "monitor", [])
        self.assertEqual(provider.await_count, 0)
        self.assertEqual(state.phase_failure_details["monitor"].category, "source_review_required")

    async def test_changed_operator_context_requires_new_strategy_review(self):
        state = protected("monitor")
        state.brief += " Updated scope."
        provider = await self.invoke(state, "monitor", [])
        self.assertEqual(provider.await_count, 0)
        self.assertEqual(state.phase_failure_details["monitor"].category, "source_review_stale")

    async def test_successful_strategy_and_monitor_reviews_bind_final_stored_output(self):
        for phase in ("strategy", "monitor"):
            state = protected(phase)
            value = getattr(state, phase)
            if phase == "strategy":
                quote = value.executive_strategy
            else:
                quote = value.commitment_rationale
            self.assertTrue(quote)
            await self.invoke(state, phase, [response(value.model_dump_json()), response(review(quote))])
            self.assertEqual(state.phase_status[phase], PhaseStatus.COMPLETED)
            self.assertEqual(state.source_fidelity_reviews[phase]["candidate_sha256"], sf.digest(sf.candidate_text(getattr(state, phase))))

    async def test_budget_gate_is_supplied_to_reviewer_and_can_block_it(self):
        state = protected("report")
        count = 0
        async def governed_call(*args, **kwargs):
            nonlocal count
            count += 1
            if count == 1:
                return response("candidate")
            state.kill_switch_active = True
            denied = await kwargs["before_attempt"](kwargs["config_override"])
            self.assertIsNotNone(denied)
            return LLMResponse(ok=False, error_type="kill_switch", error="Blocked")
        with patch("orchestrator.call_llm", side_effect=governed_call), patch("priors.get_prior_hint", new_callable=AsyncMock, return_value=""):
            await run_phase_node(state, "report")
        self.assertIsNone(state.report)
        self.assertEqual(state.phase_status["report"], PhaseStatus.FAILED)


if __name__ == "__main__":
    unittest.main()
