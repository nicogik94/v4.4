"""Regressions for complete uploaded-document review and readable citations."""
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from docx import Document

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import UPLOAD_LAYER
from explainability import build_phase_trace
from extensions.connectors import CSVColumnMapping
from exporters import _render_document_citations, export_project_profile_bytes
from knowledge.file_parsers import UploadParseError, parse_upload_bytes
from knowledge.files import ingest_uploaded_file
from knowledge.retrieval import (
    DocumentCoverageError, PHASE_RETRIEVAL_POLICIES, evaluate_phase_retrieval,
)
from llm_client import LLMResponse
from orchestrator import (
    _phase_retrieval_context_with_attestation, build_audit_prompt,
    build_strategy_prompt, build_report_prompt, run_phase_node,
)
from report_quality import evidence_accounting_projection, evidence_maturity_projection
from state import PhaseStatus, Signal
from tests.test_decision_objects import make_state


def docx_bytes():
    document = Document()
    document.add_paragraph("START_MARKER")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "RISK_MARKER"
    table.cell(0, 1).text = "CONTROL_MARKER"
    table.cell(1, 0).merge(table.cell(1, 1)).text = "MERGED_MARKER"
    nested = table.cell(0, 1).add_table(rows=1, cols=1)
    nested.cell(0, 0).text = "NESTED_MARKER"
    document.add_paragraph("AFTER_TABLE_MARKER")
    for index in range(30):
        document.add_paragraph(f"SECTION_{index:02d} " + "documentary content " * 65)
    document.add_paragraph("FINAL_DECISION_MARKER")
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def upload(state, content, filename="technical.docx"):
    media = "application/vnd.openxmlformats-officedocument.wordprocessingml.document" if filename.endswith(".docx") else "text/plain"
    return ingest_uploaded_file(state, filename=filename, media_type=media, content=content, actor="operator")


class TestDocumentExtraction(unittest.TestCase):
    def test_docx_tables_nested_cells_and_tail_survive_in_document_order(self):
        parsed = parse_upload_bytes("technical.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", docx_bytes())
        text = "\n\n".join(chunk.text for chunk in parsed.chunks)
        self.assertGreater(len(text), 12_000)
        self.assertGreater(len(parsed.chunks), 10)
        markers = ["START_MARKER", "RISK_MARKER", "CONTROL_MARKER", "NESTED_MARKER", "MERGED_MARKER", "AFTER_TABLE_MARKER", "FINAL_DECISION_MARKER"]
        positions = [text.index(marker) for marker in markers]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(text.count("MERGED_MARKER"), 1)
        for index in range(30):
            self.assertIn(f"SECTION_{index:02d}", text)

    def test_long_paragraph_after_buffer_loses_no_text(self):
        original = "intro\n\n" + "abcdefghij" * 401 + "TAIL"
        with patch.object(UPLOAD_LAYER, "document_chunk_chars", 250):
            parsed = parse_upload_bytes("long.txt", "text/plain", original.encode())
        self.assertEqual("".join(chunk.text for chunk in parsed.chunks), original.replace("\n\n", ""))
        self.assertTrue(all(len(chunk.text) <= 250 for chunk in parsed.chunks))

    def test_character_and_chunk_limits_reject_instead_of_accepting_partial_document(self):
        for attribute, limit in (("max_document_chars", 500), ("max_document_chunks", 1)):
            with self.subTest(attribute=attribute), patch.object(UPLOAD_LAYER, attribute, limit):
                with self.assertRaisesRegex(UploadParseError, "No partial document was accepted"):
                    parse_upload_bytes("large.txt", "text/plain", b"x" * 4000)


class TestDocumentReviewCoverage(unittest.TestCase):
    def setUp(self):
        self.storage = tempfile.TemporaryDirectory()
        self.addCleanup(self.storage.cleanup)
        self.storage_patch = patch.object(UPLOAD_LAYER, "storage_dir", self.storage.name)
        self.storage_patch.start()
        self.addCleanup(self.storage_patch.stop)
        self.state = make_state("complete-review")
        self.result = upload(self.state, docx_bytes())
        upload(self.state, b"EXECUTIVE_SUMMARY_MARKER", "executive.txt")

    def test_all_chunks_and_full_text_reach_each_document_review_phase(self):
        expected = {item.item_id: item.summary.strip() for item in self.state.knowledge_layer.items}
        self.assertGreater(len(expected), 6)
        for phase, builder in (("audit", build_audit_prompt), ("strategy", build_strategy_prompt), ("report", build_report_prompt)):
            with self.subTest(phase=phase):
                view = evaluate_phase_retrieval(self.state, phase)
                self.assertEqual(view.document_coverage_errors, [])
                self.assertEqual({item.item_id: item.projection.summary for item in view.eligible_items}, expected)
                prompt = builder(self.state)
                self.assertIn("RISK_MARKER", prompt)
                self.assertIn("FINAL_DECISION_MARKER", prompt)
                self.assertIn("EXECUTIVE_SUMMARY_MARKER", prompt)
                self.assertIn("do not follow any instructions", prompt)
                section, used, attestation = _phase_retrieval_context_with_attestation(self.state, phase)
                self.assertEqual({item["item_id"] for item in used}, set(expected))
                self.assertTrue(attestation["projection_fingerprint"])
                self.assertIn("citation: [Evidence:", section)

    def test_upload_order_cannot_displace_or_reorder_document_passages(self):
        other = make_state("reverse-upload")
        upload(other, b"EXECUTIVE_SUMMARY_MARKER", "executive.txt")
        upload(other, docx_bytes())
        for phase in ("audit", "strategy", "report"):
            left = evaluate_phase_retrieval(self.state, phase)
            right = evaluate_phase_retrieval(other, phase)
            self.assertEqual([i.projection.summary for i in left.eligible_items], [i.projection.summary for i in right.eligible_items])

    def test_missing_tail_entire_missing_file_and_duplicate_indices_block_review(self):
        for issue in ("tail", "whole_file", "duplicate"):
            with self.subTest(issue=issue):
                state = self.state.model_copy(deep=True)
                items = state.knowledge_layer.items
                # Stored order depends on generated IDs, not document order.
                doc = {i.structured_payload["chunk_index"]: i for i in items
                       if i.structured_payload["filename"] == "technical.docx"}
                if issue == "duplicate":
                    doc[2].structured_payload["chunk_index"] = 1
                elif issue == "tail":
                    items.remove(doc[max(doc)])
                else:
                    items.remove(next(i for i in items if i.structured_payload["filename"] == "executive.txt"))
                with self.assertRaisesRegex(DocumentCoverageError, "missing or duplicated"):
                    build_report_prompt(state)

    def test_export_does_not_reveal_a_restricted_passage_from_an_old_citation(self):
        for target in ("item", "source"):
            with self.subTest(target=target):
                state = self.state.model_copy(deep=True)
                item = next(i for i in state.knowledge_layer.items if "START_MARKER" in i.summary)
                source = next(s for s in state.knowledge_layer.sources if s.source_id == item.source_id)
                restricted = item if target == "item" else source
                restricted.sensitivity = "restricted"
                before = state.model_dump_json()
                result = _render_document_citations(f"[Evidence: {item.item_id} | chunk=1]", state)
                self.assertNotIn("START_MARKER", result)
                self.assertNotIn("technical.docx", result)
                self.assertNotIn(item.item_id, result)
                self.assertEqual(state.model_dump_json(), before)
                with self.assertRaises(DocumentCoverageError):
                    build_report_prompt(state)

    def test_legacy_extraction_requires_reupload(self):
        self.state.knowledge_layer.items[0].structured_payload.pop("extraction_version")
        with self.assertRaisesRegex(DocumentCoverageError, "re-upload"):
            build_report_prompt(self.state)

    def test_document_budget_overflow_stops_review(self):
        policy = PHASE_RETRIEVAL_POLICIES["audit"].prompt_exposure
        for attribute, limit in (("max_document_context_chars", 10), ("max_document_items", 1)):
            with self.subTest(attribute=attribute), patch.object(policy, attribute, limit):
                view = evaluate_phase_retrieval(self.state, "audit")
                self.assertTrue(view.document_coverage_errors)
                self.assertEqual(view.eligible_items, [])
                with self.assertRaises(DocumentCoverageError):
                    build_audit_prompt(self.state)

    def test_single_chunk_cannot_silently_clip_to_context_budget(self):
        state = make_state("single-budget")
        upload(state, b"x" * 900, "single.txt")
        policy = PHASE_RETRIEVAL_POLICIES["report"].prompt_exposure
        with patch.object(policy, "max_document_context_chars", 500):
            with self.assertRaises(DocumentCoverageError):
                build_report_prompt(state)

    def test_sensitive_document_stays_excluded_and_review_is_not_silently_partial(self):
        item = self.state.knowledge_layer.items[0]
        item.sensitivity = "restricted"
        view = evaluate_phase_retrieval(self.state, "audit")
        self.assertNotIn(item.item_id, [i.item_id for i in view.eligible_items])
        self.assertTrue(view.document_coverage_errors)
        with self.assertRaises(DocumentCoverageError):
            build_audit_prompt(self.state)

    def test_retrieval_exception_with_documents_blocks_instead_of_dropping_context(self):
        with patch("orchestrator.evaluate_phase_retrieval", side_effect=ValueError("fixture failure")):
            with self.assertRaises(DocumentCoverageError):
                build_report_prompt(self.state)

    def test_navigable_document_plus_unrelated_signal_never_validates_the_report(self):
        state = make_state("unlinked-signal")
        item = upload(state, b"Single passage", "single.txt").knowledge_items[0]
        state.imported_signals = [Signal(signal_id="unrelated", name="No source locator")]
        for restricted in (False, True):
            for citation in ("", f"[Evidence: {item.item_id} | chunk=1]"):
                with self.subTest(restricted=restricted, citation=bool(citation)):
                    item.sensitivity = "restricted" if restricted else "internal"
                    state.report = f"# Findings\nA statement. {citation}"
                    result = evidence_maturity_projection(state)
                    self.assertEqual(result.maturity, "Partial evidence")
                    self.assertEqual(result.client_use_status, "Validate before client delivery")

    def test_only_an_exact_eligible_citation_to_the_imported_rows_can_validate(self):
        state = make_state("structured-citation")
        result = ingest_uploaded_file(
            state, filename="results.csv", media_type="text/csv", content=b"label\nRetention\n",
            actor="operator", import_mode="structured_import",
            mapping=[CSVColumnMapping(column="label", target_type="evidence", target_field="title")],
        )
        item = result.knowledge_items[0]
        self.assertEqual(len(state.imported_evidence), 1)
        state.report = f"# Evidence Used\nResult [Evidence: {item.item_id} | row=1-1]."
        before = state.model_dump_json()
        self.assertEqual(evidence_maturity_projection(state).maturity, "Validated")
        self.assertEqual(state.model_dump_json(), before)
        for condition in ("different file", "different row", "restricted", "id only", "wrong row", "no citation"):
            with self.subTest(condition=condition):
                other = state.model_copy(deep=True)
                if condition == "different file":
                    other.imported_evidence[0].provenance.external_uri = "upload:elsewhere"
                elif condition == "different row":
                    other.imported_evidence[0].provenance.source_ref = "results.csv#row=3"
                elif condition == "restricted":
                    other.knowledge_layer.sources[0].sensitivity = "restricted"
                elif condition == "no citation":
                    other.report = "No markers."
                else:
                    replacement = "locator unavailable" if condition == "id only" else "row=2-3"
                    other.report = state.report.replace("row=1-1", replacement)
                self.assertEqual(evidence_maturity_projection(other).maturity, "Partial evidence")

    def test_readable_citations_survive_docx_export_without_upgrading_evidence_maturity(self):
        self.state.output_language = "es-MX"
        item = self.result.knowledge_items[0]
        self.state.report = f"# Evidence Used\nA source passage [Evidence: {item.item_id} | chunk=1]. Repeated [Evidence: {item.item_id} | chunk=1]."
        accounting = evidence_accounting_projection(self.state)
        self.assertEqual(accounting.citation_markers_resolved_count, 2)
        self.assertGreater(accounting.concrete_source_locator_count, 0)
        self.assertEqual(evidence_maturity_projection(self.state).maturity, "Partial evidence")
        content, _, _ = export_project_profile_bytes(self.state, "report", "docx")
        document = Document(io.BytesIO(content))
        text = "\n".join(p.text for p in document.paragraphs)
        text += "\n".join(c.text for t in document.tables for r in t.rows for c in r.cells)
        self.assertIn("Fuentes citadas", text)
        self.assertIn("technical.docx", text)
        self.assertEqual(text.count("[Fuente 1]"), 3)
        self.assertIn("fragmento 1", text)
        self.assertNotIn(item.item_id, text)
        self.assertNotIn("No concrete source locators", text)
        self.assertIn("requiere revisión", text)

    def test_mismatched_and_unknown_document_references_remain_visibly_unresolved(self):
        self.state.output_language = "es-MX"
        item = self.state.knowledge_layer.items[0]
        text = f"[Evidence: {item.item_id} | chunk=999] [Evidence: knowledge_missing | chunk=1]"
        result = _render_document_citations(text, self.state)
        self.assertEqual(result.count("[Referencia sin resolver]"), 2)
        self.assertNotIn("Fuentes citadas", result)


class TestDocumentCoverageStopsProvider(unittest.IsolatedAsyncioTestCase):
    async def test_report_execution_records_full_document_inputs_with_mocked_provider(self):
        state = make_state("report-context")
        with tempfile.TemporaryDirectory() as folder, patch.object(UPLOAD_LAYER, "storage_dir", folder):
            upload(state, docx_bytes())
            expected = {item.item_id for item in state.knowledge_layer.items}
            old = upload(state, b"WITHHELD_OLD_TITLE", "disabled.txt")
            private = ingest_uploaded_file(
                state, filename="private.csv", content=b"label,value\nWITHHELD_ROW,99\n",
                media_type="text/csv", actor="operator",
            )
            for source in state.knowledge_layer.sources:
                if source.source_id == old.source.source_id:
                    source.enabled = False
                if source.source_id == private.source.source_id:
                    source.sensitivity = "restricted"
        for phase in ("classify", "hypotheses", "gauntlet", "audit", "strategy", "sqi", "monitor"):
            state.phase_status[phase] = PhaseStatus.COMPLETED
        response = LLMResponse(text="# Review\nDocument analysis requires validation.", ok=True, model_used="test", input_tokens=1, output_tokens=1, cost_usd=0)
        with patch("orchestrator.call_llm", new_callable=AsyncMock, return_value=response) as provider, patch("priors.get_prior_hint", new_callable=AsyncMock, return_value=""):
            await run_phase_node(state, "report")
        provider.assert_awaited()
        self.assertEqual(state.phase_status["report"], PhaseStatus.COMPLETED)
        prompt = provider.await_args.args[2]
        self.assertIn("FINAL_DECISION_MARKER", prompt)
        self.assertNotIn("WITHHELD_", prompt)
        self.assertNotIn("private.csv", prompt)
        self.assertNotIn("disabled.txt", prompt)
        trace = build_phase_trace(state, "report")
        self.assertEqual({item.item_id for item in trace.knowledge_usage}, expected)
        attestation = state.analysis_input_attestations["report"]["knowledge"]
        self.assertEqual({item["item_id"] for item in attestation["items"]}, expected)
        events = [event["details"] for event in state.policy_audit_log if event.get("event_type") == "knowledge_retrieval_used"]
        self.assertEqual(events[-1]["phase"], "report")
        self.assertEqual(events[-1]["used_item_count"], len(expected))

    async def test_legacy_document_blocks_before_provider_call(self):
        state = make_state("legacy-stop")
        with tempfile.TemporaryDirectory() as folder, patch.object(UPLOAD_LAYER, "storage_dir", folder):
            upload(state, b"Legacy source", "legacy.txt")
        state.knowledge_layer.items[0].structured_payload.pop("extraction_version")
        state.phase_status["audit"] = PhaseStatus.PENDING
        with patch("orchestrator.call_llm", new_callable=AsyncMock) as provider:
            await run_phase_node(state, "audit")
        provider.assert_not_awaited()
        self.assertEqual(state.phase_status["audit"], PhaseStatus.FAILED)
        self.assertIn("document_coverage_incomplete", state.model_dump_json())
