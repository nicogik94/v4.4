"""Focused tests for derived retrieval visibility in workspace/trace/explain surfaces."""
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import UPLOAD_LAYER  # noqa: E402
from explainability import build_explainability_report, build_phase_trace  # noqa: E402
from knowledge.files import ingest_uploaded_file  # noqa: E402
from knowledge.registry import ensure_knowledge_layer, upsert_source_entry  # noqa: E402
from knowledge.retrieval import evaluate_phase_retrieval  # noqa: E402
from knowledge.sync import sync_offline_source  # noqa: E402
from state import SourceRegistryEntry  # noqa: E402
from tests.test_decision_objects import make_state  # noqa: E402
from workspace import build_workspace_summary  # noqa: E402


def make_visibility_state(project_id: str = "retrieval-visibility"):
    now = datetime.now()
    state = make_state(project_id)
    ensure_knowledge_layer(state)
    upsert_source_entry(
        state,
        SourceRegistryEntry(
            source_id="src-visibility",
            name="Visibility fixture",
            source_kind="offline_fixture",
            connector_type="offline_fixture",
            owner="operator",
            access_mode="manual",
            sensitivity="internal",
            trust_tier="operator_curated",
        ),
    )
    sync_offline_source(
        state,
        "src-visibility",
        [
            {
                "source_ref": "fixture://visibility/eligible",
                "title": "Fresh visibility note",
                "summary": "Current signal supports closer audit and strategy review.",
                "observed_at": now.isoformat(),
                "structured_payload": {"region": "mx", "score": 0.81},
            }
        ],
        actor="operator",
        requested_at=now,
    )
    blocked = state.knowledge_layer.items[0].model_copy(
        update={
            "item_id": "visibility-blocked",
            "source_ref": "fixture://visibility/blocked",
            "title": "Blocked visibility note",
            "sensitivity": "restricted",
        }
    )
    state.knowledge_layer.items.append(blocked)

    used_item = {
        "item_id": state.knowledge_layer.items[0].item_id,
        "source_id": "src-visibility",
        "source_name": "Visibility fixture",
        "title": "Fresh visibility note",
        "observed_at": now.isoformat(),
        "freshness_status": "fresh",
        "trust_tier": "operator_curated",
        "sensitivity": "internal",
        "fact_keys": ["region", "score"],
    }
    state.policy_audit_log.append(
        {
            "ts": now.timestamp(),
            "event_type": "knowledge_retrieval_used",
            "phase": "audit",
            "details": {
                "phase": "audit",
                "used_item_count": 1,
                "used_item_ids": [used_item["item_id"]],
                "used_items": [used_item],
            },
        }
    )
    state.policy_audit_log.append(
        {
            "ts": now.timestamp() + 1,
            "event_type": "knowledge_retrieval_used",
            "phase": "strategy",
            "details": {
                "phase": "strategy",
                "used_item_count": 1,
                "used_item_ids": [used_item["item_id"]],
                "used_items": [used_item],
            },
        }
    )
    return state


class TestRetrievalVisibility(unittest.TestCase):
    def test_workspace_summary_exposes_retrieval_visibility(self):
        state = make_visibility_state("retrieval-workspace")

        workspace = build_workspace_summary(state)

        self.assertEqual([item.phase for item in workspace.retrieval_visibility], ["audit", "strategy", "report"])
        self.assertFalse(workspace.retrieval_visibility[2].retrieval_used)
        audit_summary = next(item for item in workspace.retrieval_visibility if item.phase == "audit")
        strategy_summary = next(item for item in workspace.retrieval_visibility if item.phase == "strategy")
        self.assertTrue(audit_summary.retrieval_used)
        self.assertEqual(audit_summary.eligible_count, 1)
        self.assertEqual(audit_summary.blocked_count, 1)
        self.assertEqual(audit_summary.used_item_count, 1)
        self.assertEqual(audit_summary.used_items[0].title, "Fresh visibility note")
        self.assertIn("sensitivity disallowed x1", audit_summary.blocked_reason_summary)
        self.assertTrue(strategy_summary.retrieval_used)

    def test_phase_trace_exposes_retrieval_impact_and_usage(self):
        state = make_visibility_state("retrieval-trace")

        audit_trace = build_phase_trace(state, "audit")
        strategy_trace = build_phase_trace(state, "strategy")

        self.assertIsNotNone(audit_trace.retrieval_impact)
        self.assertEqual(audit_trace.retrieval_impact.eligible_count, 1)
        self.assertEqual(audit_trace.retrieval_impact.blocked_count, 1)
        self.assertIn("sensitivity disallowed x1", audit_trace.retrieval_impact.blocked_reason_summary)
        self.assertEqual(audit_trace.knowledge_usage[0].title, "Fresh visibility note")
        self.assertTrue(
            any("Audit prompt used retrieval-approved knowledge item" in item for item in audit_trace.logic_separation.knowledge_inputs)
        )
        self.assertEqual(strategy_trace.knowledge_usage[0].title, "Fresh visibility note")

    def test_report_trace_distinguishes_eligible_items_from_recorded_usage(self):
        state = make_visibility_state("retrieval-report")
        trace = build_phase_trace(state, "report")
        self.assertEqual(trace.retrieval_impact.eligible_count, 1)
        self.assertFalse(trace.retrieval_impact.retrieval_used)
        self.assertEqual(trace.knowledge_usage, [])

        event = state.policy_audit_log[-1]
        state.policy_audit_log.append({
            **event, "phase": "report", "details": {**event["details"], "phase": "report"},
        })
        trace = build_phase_trace(state, "report")
        self.assertTrue(trace.retrieval_impact.retrieval_used)
        self.assertEqual(trace.knowledge_usage[0].title, "Fresh visibility note")
        self.assertIn("Report prompt used retrieval-approved knowledge", trace.logic_separation.knowledge_inputs[0])
        report = build_explainability_report(state)
        self.assertIn("Report used 1 retrieval-approved knowledge item(s)", report.overview)
        self.assertTrue(any("Report used retrieval-approved knowledge" in item for item in report.logic_separation.knowledge_inputs))
        self.assertIsNone(build_phase_trace(state, "monitor").retrieval_impact)

    def test_empty_or_blocked_rerun_does_not_reuse_historical_usage(self):
        for status in ("empty", "blocked"):
            with self.subTest(status=status):
                state = make_visibility_state("retrieval-rerun")
                if status == "empty":
                    state.analysis_input_attestations["audit"] = {"knowledge": {"status": "empty"}}
                else:
                    state.policy_audit_log.append({
                        "event_type": "knowledge_retrieval_blocked", "details": {"phase": "audit"},
                    })
                trace = build_phase_trace(state, "audit")
                self.assertFalse(trace.retrieval_impact.retrieval_used)
                self.assertEqual(trace.knowledge_usage, [])
                self.assertTrue(build_phase_trace(state, "strategy").retrieval_impact.retrieval_used)

    def test_explainability_overview_and_logic_include_retrieval_visibility(self):
        state = make_visibility_state("retrieval-explain")

        report = build_explainability_report(state)

        self.assertIn("Audit used 1 retrieval-approved knowledge item(s)", report.overview)
        self.assertIn("Strategy used 1 retrieval-approved knowledge item(s)", report.overview)
        self.assertTrue(
            any("Audit used retrieval-approved knowledge item" in item for item in report.logic_separation.knowledge_inputs)
        )
        self.assertTrue(
            any("Strategy used retrieval-approved knowledge item" in item for item in report.logic_separation.knowledge_inputs)
        )


class TestRetrievalPolicy(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.enterContext(patch.object(UPLOAD_LAYER, "storage_dir", folder.name))
        self.state = make_state("retrieval-policy")

    def _upload(self, filename="source.txt"):
        return ingest_uploaded_file(
            self.state, filename=filename,
            media_type="text/csv" if filename.endswith(".csv") else "text/plain",
            content=b"metric,value\nexample,1\n", actor="operator",
        )

    def test_table_and_fixture_require_approved_source_and_item_sensitivities(self):
        self._upload("source.csv")
        for state in (self.state, make_visibility_state()):
            source = state.knowledge_layer.sources[0]
            item = state.knowledge_layer.items[0]
            for target in ("source", "item", "both"):
                with self.subTest(kind=source.source_kind, target=target):
                    item.sensitivity = "internal" if target == "source" else "restricted"
                    sensitivity = "internal" if target == "item" else "restricted"
                    upsert_source_entry(state, source.model_copy(update={"sensitivity": sensitivity}))
                    for phase in ("audit", "strategy", "report"):
                        view = evaluate_phase_retrieval(state, phase)
                        self.assertEqual(view.eligible_items, [])
                        blocked = next(record for record in view.blocked_items if record.item_id == item.item_id)
                        self.assertEqual(blocked.blocked_reasons.count("sensitivity_disallowed"), 1)

    def test_reupload_preserves_old_source_until_operator_disables_it(self):
        original = self._upload()
        self.state.knowledge_layer.items[0].structured_payload.pop("extraction_version")
        replacement = self._upload()
        old_id = original.source.source_id
        for issue in ("earlier extraction", "missing or duplicated"):
            with self.subTest(issue=issue):
                if issue == "missing or duplicated":
                    layer = self.state.knowledge_layer
                    layer.items = [item for item in layer.items if item.source_id != old_id]
                errors = evaluate_phase_retrieval(self.state, "report").document_coverage_errors
                self.assertEqual(len(errors), 1)
                self.assertIn(issue, errors[0])
                self.assertIn(f"Disable the old source ({old_id}) and re-upload", errors[0])
                self.assertTrue(all(source.enabled for source in self.state.knowledge_layer.sources))

        upsert_source_entry(self.state, original.source.model_copy(update={"enabled": False}))
        for phase in ("audit", "strategy", "report"):
            view = evaluate_phase_retrieval(self.state, phase)
            self.assertEqual(view.document_coverage_errors, [])
            self.assertEqual([item.source_id for item in view.eligible_items], [replacement.source.source_id])
        self.assertEqual(len(self.state.knowledge_layer.uploaded_files), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
