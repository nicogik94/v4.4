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
