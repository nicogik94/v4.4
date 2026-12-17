"""Client export regressions for uploaded documents and tabular citations."""
from io import BytesIO
from itertools import product
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from docx import Document
from openpyxl import Workbook
from pypdf import PdfReader

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import UPLOAD_LAYER
from exporters import _render_document_citations, export_project_profile_bytes
from extensions.connectors import CSVColumnMapping
from knowledge.files import ingest_uploaded_file
from knowledge.retrieval import PHASE_RETRIEVAL_POLICIES
from state import ProjectState, REPORT_MODE_DECISION_MEMO_PILOT_PLAN


PROFILES = ("report", "client_dossier", REPORT_MODE_DECISION_MEMO_PILOT_PLAN)


def export_text(state, profile, fmt):
    data, _, _ = export_project_profile_bytes(state, profile, fmt)
    if fmt == "docx":
        document = Document(BytesIO(data))
        lines = [p.text for p in document.paragraphs]
        lines.extend(cell.text for table in document.tables for row in table.rows for cell in row.cells)
    else:
        lines = [page.extract_text() for page in PdfReader(BytesIO(data)).pages]
    return " ".join(" ".join(lines).split())


class TestDocumentCitationExports(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        storage = patch.object(UPLOAD_LAYER, "storage_dir", folder.name)
        storage.start()
        self.addCleanup(storage.stop)
        self.state = ProjectState(
            project_id="citation-exports", brief="Review the supplied evidence.",
            output_language="es-MX", report_output_language="en",
            report_output_mode=REPORT_MODE_DECISION_MEMO_PILOT_PLAN,
        )

    def upload(self, text, filename="notes.txt"):
        result = ingest_uploaded_file(
            self.state, filename=filename, content=text.encode(), actor="operator",
            media_type="text/csv" if filename.endswith(".csv") else "text/plain",
        )
        return result.knowledge_items[0].item_id

    def test_mixed_sources_preserve_literal_text_and_generated_language(self):
        quote = "Hypothesis 5 concerns **retention** | Operator to define."
        doc = self.upload(quote)
        table = self.upload("team,rate\nblue,50\n", "rates.csv")
        self.state.report = (
            f"# Evidence Used\nFinding [Evidence: {doc} | chunk=1].\n\n"
            f"Rate [Evidence: {table} | row=1-1]. Also [Evidence: {doc} | chunk=1]."
        )
        for profile, fmt in product(PROFILES, ("docx", "pdf")):
            with self.subTest(profile=profile, fmt=fmt):
                text = export_text(self.state, profile, fmt)
                self.assertIn(f"[Source 1] notes.txt — chunk 1. «{quote}»", text)
                self.assertIn("[Source 2] rates.csv — rows 1-1.", text)
                self.assertEqual(text.count("[Source 1]"), 3)
                self.assertEqual(text.count("[Source 2]"), 2)
                self.assertEqual(text.count("Cited sources"), 1)
                self.assertNotIn("Unresolved reference", text)
                self.assertNotIn("Headers:", text)
                self.assertNotIn(doc, text)
                self.assertNotIn(table, text)

    def test_summary_excluded_by_projection_is_not_recovered_from_item_or_title(self):
        doc = self.upload("PRIVATE_PASSAGE")
        self.state.report = f"# Evidence Used\nFinding [Evidence: {doc} | chunk=1]."
        policy = PHASE_RETRIEVAL_POLICIES["report"].prompt_exposure
        with patch.object(policy, "allowed_text_fields", ["title"]):
            for profile, fmt in product(PROFILES, ("docx", "pdf")):
                with self.subTest(profile=profile, fmt=fmt):
                    text = export_text(self.state, profile, fmt)
                    self.assertIn("[Source 1] notes.txt — chunk 1.", text)
                    self.assertNotIn("PRIVATE_PASSAGE", text)

    def test_dossier_fallback_checks_current_permissions_without_markers(self):
        document = Document()
        document.add_paragraph("PrivateHeading")
        document.add_table(rows=1, cols=1).cell(0, 0).text = "PrivateCell"
        buf = BytesIO()
        document.save(buf)
        result = ingest_uploaded_file(
            self.state, filename="private.docx", content=buf.getvalue(), actor="operator",
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
        self.assertIn("PrivateCell", result.knowledge_items[0].summary)
        self.upload("VisiblePassage", "allowed.txt")
        for restriction, language, fmt in product(
            ("disabled", "source", "item"), ("es-MX", "en"), ("docx", "pdf"),
        ):
            with self.subTest(restriction=restriction, language=language, fmt=fmt):
                state = self.state.model_copy(deep=True)
                state.report_output_language = language
                heading = "Madurez de la evidencia" if language == "es-MX" else "Evidence maturity"
                state.report = f"# {heading}\nReview pending."
                source_id = result.knowledge_items[0].source_id
                source = next(s for s in state.knowledge_layer.sources if s.source_id == source_id)
                item = next(i for i in state.knowledge_layer.items if i.source_id == source_id)
                if restriction == "disabled":
                    source.enabled = False
                elif restriction == "source":
                    source.sensitivity = "restricted"
                else:
                    item.sensitivity = "restricted"
                before = state.model_dump_json()
                text = export_text(state, "client_dossier", fmt)
                self.assertEqual(state.model_dump_json(), before)
                for forbidden in ("PrivateCell", "PrivateHeading", "private.docx"):
                    self.assertNotIn(forbidden, text)
                self.assertIn("allowed.txt", text)
                self.assertIn("VisiblePassage", text)

    def test_fallback_does_not_recover_document_text_via_title_or_imported_rows(self):
        self.upload("HiddenFirstLine", "notes.txt")
        result = ingest_uploaded_file(
            self.state, filename="private.csv", media_type="text/csv", actor="operator",
            content=b"label\nHiddenImportedRow\n", import_mode="structured_import",
            mapping=[CSVColumnMapping(column="label", target_type="evidence", target_field="title")],
        )
        self.assertEqual(self.state.imported_evidence[0].title, "HiddenImportedRow")
        result.knowledge_items[0].sensitivity = "restricted"
        self.state.report = "# Decision\nReview pending."
        policy = PHASE_RETRIEVAL_POLICIES["report"].prompt_exposure
        with patch.object(policy, "allowed_text_fields", ["title"]):
            for fmt in ("docx", "pdf"):
                text = export_text(self.state, "client_dossier", fmt)
                self.assertIn("notes.txt", text)
                for forbidden in ("HiddenFirstLine", "HiddenImportedRow", "private.csv"):
                    self.assertNotIn(forbidden, text)

    def test_pricing_placeholder_never_uses_a_disabled_source(self):
        self.upload("Starter tier at $499/month", "pricing.txt")
        self.state.report = "# Evidence Used\nStarter tier at provisional planning estimate"
        source = self.state.knowledge_layer.sources[0]
        for enabled, fmt in product((True, False), ("docx", "pdf")):
            with self.subTest(enabled=enabled, fmt=fmt):
                source.enabled = enabled
                text = export_text(self.state, "client_dossier", fmt)
                self.assertEqual("$499/month" in text, enabled)

    def test_credential_excerpts_are_omitted_from_client_files_and_fallback(self):
        examples = (
            '{"password": "FakePassword here"}',
            '{"api_key":"FakeKey"}',
            "Authorization: Basic FakeAuthorization",
        )
        markers = []
        for number, content in enumerate(examples):
            item_id = self.upload(content, f"notes{number}.txt")
            markers.append(f"[Evidence: {item_id} | chunk=1]")
        safe = self.upload("PublicPassage", "safe.txt")
        markers.append(f"[Evidence: {safe} | chunk=1]")
        for profile, fmt in product(PROFILES, ("docx", "pdf")):
            with self.subTest(profile=profile, fmt=fmt):
                self.state.report = "# Evidence Used\nFindings " + " ".join(markers)
                text = export_text(self.state, profile, fmt)
                self.assertIn("«PublicPassage»", text)
                self.assertEqual(text.count("«"), 1)
                for number in range(len(examples)):
                    self.assertIn(f"notes{number}.txt — chunk 1.", text)
                self.assertNotIn("Fake", text)
        self.state.report = "# Decision\nReview pending."
        for fmt in ("docx", "pdf"):
            text = export_text(self.state, "client_dossier", fmt)
            self.assertIn("PublicPassage", text)
            self.assertNotIn("Fake", text)

    def test_split_credential_omits_the_entire_source_excerpt_but_keeps_the_locator(self):
        prefix, boundary = '{"notes":"', '","password":"'
        pad = "A" * (UPLOAD_LAYER.document_chunk_chars - len(prefix) - len(boundary))
        self.upload(prefix + pad + boundary + 'SyntheticSplitValue"}', "split.txt")
        second = next(i for i in self.state.knowledge_layer.items if i.structured_payload["chunk_index"] == 2)
        self.assertTrue(second.summary.startswith("SyntheticSplitValue"))
        marker = f"[Evidence: {second.item_id} | chunk=2]"
        for profile, fmt in product(PROFILES, ("docx", "pdf")):
            with self.subTest(profile=profile, fmt=fmt):
                self.state.report = f"# Evidence Used\nFinding {marker}."
                text = export_text(self.state, profile, fmt)
                self.assertNotIn("SyntheticSplitValue", text)
                self.assertIn("split.txt — chunk 2.", text)
        self.state.report = "# Decision\nReview pending."
        for fmt in ("docx", "pdf"):
            text = export_text(self.state, "client_dossier", fmt)
            self.assertNotIn("SyntheticSplitValue", text)
            self.assertIn("split.txt — chunk 2.", text)

    def test_safe_multichunk_quote_requires_complete_authorized_context(self):
        self.upload("A" * UPLOAD_LAYER.document_chunk_chars + "VisibleTail", "safe.txt")
        first, second = sorted(self.state.knowledge_layer.items, key=lambda i: i.structured_payload["chunk_index"])
        marker = f"[Evidence: {second.item_id} | chunk=2]"
        self.assertIn("«VisibleTail»", _render_document_citations(marker, self.state))
        first.sensitivity = "restricted"
        result = _render_document_citations(marker, self.state)
        self.assertNotIn("VisibleTail", result)
        self.assertIn("safe.txt — chunk 2.", result)

    def test_spreadsheet_citation_keeps_the_validated_sheet_and_row_range(self):
        workbook = Workbook()
        workbook.active.title = "Q1"
        workbook.active.append(["team", "rate"])
        workbook.active.append(["blue", 50])
        buf = BytesIO()
        workbook.save(buf)
        result = ingest_uploaded_file(
            self.state, filename="metrics.xlsx", content=buf.getvalue(), actor="operator",
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        table = result.knowledge_items[0].item_id
        self.state.report_output_language = "es-MX"
        marker = f"[Evidence: {table} | sheet=Q1;row=1-1]"
        self.assertIn(
            "[Fuente 1] metrics.xlsx — hoja Q1, filas 1-1.",
            _render_document_citations(marker, self.state),
        )
        self.assertEqual(
            _render_document_citations(marker.replace("Q1", "Q2"), self.state),
            "[Referencia sin resolver]",
        )

        for report in (f"# Evidence Used\nResult {marker}.", "# Decisión\nPor confirmar."):
            self.state.report = report
            for fmt in ("docx", "pdf"):
                with self.subTest(explicit_marker=marker in report, fmt=fmt):
                    text = export_text(self.state, "client_dossier", fmt)
                    self.assertIn("[Fuente 1] metrics.xlsx — hoja Q1, filas 1-1.", text)
                    self.assertNotIn("Headers:", text)

    def test_incorrect_or_restricted_table_citations_remain_unresolved(self):
        table = self.upload("team,rate\nblue,50\n", "rates.csv")
        for case in ("wrong locator", "restricted item", "restricted source"):
            with self.subTest(case=case):
                state = self.state.model_copy(deep=True)
                rows = "1-2" if case == "wrong locator" else "1-1"
                if case == "restricted item":
                    state.knowledge_layer.items[0].sensitivity = "restricted"
                if case == "restricted source":
                    state.knowledge_layer.sources[0].sensitivity = "restricted"
                marker = f"[Evidence: {table} | row={rows}]"
                self.assertEqual(_render_document_citations(marker, state), "[Unresolved reference]")

    def test_unsafe_excerpt_is_omitted_instead_of_rewritten_or_interpreted(self):
        cases = (
            "password=example", "hello@example.invalid", "/home/example/private",
            "[Evidence: knowledge_fake | chunk=1]",
        )
        for number, text in enumerate(cases):
            with self.subTest(number=number):
                doc = self.upload(text, f"notes-{number}.txt")
                marker = f"[Evidence: {doc} | chunk=1]"
                rendered = _render_document_citations(marker, self.state)
                self.assertIn(f"[Source 1] notes-{number}.txt — chunk 1.", rendered)
                self.assertNotIn("«", rendered)
                self.assertNotIn(text, rendered)
