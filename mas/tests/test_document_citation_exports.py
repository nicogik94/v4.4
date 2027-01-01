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
from exporters import _citation_excerpt, _render_document_citations, export_project_profile_bytes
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

    def _delivery_state(self, case, language="es-MX"):
        return ProjectState(
            project_id=f"synthetic-{case}", brief="Demostración sintética sin datos de personas.",
            project_name="MUESTRA SINTÉTICA", output_language="es-MX", report_output_language=language,
            report_output_mode=REPORT_MODE_DECISION_MEMO_PILOT_PLAN,
        )

    def _delivery_marker(self, state, *paragraphs, restricted=False):
        from exporters import _client_knowledge

        document = Document()
        for paragraph in paragraphs:
            document.add_paragraph(paragraph)
        content = BytesIO()
        document.save(content)
        uploaded = ingest_uploaded_file(
            state, filename="ejemplo.docx", content=content.getvalue(), actor="operator",
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
        (item,) = uploaded.knowledge_items
        if len(paragraphs) > 1:
            self.assertGreater(item.summary.index(paragraphs[-1]), 220)
        if restricted:
            item.sensitivity = "restricted"
            self.assertFalse(_client_knowledge(state))
        return f"[Evidence: {item.evidence_id or item.item_id} | chunk=1]"

    def _check_delivery(self, state, check, profiles=PROFILES):
        from report_freshness import build_report_generation_metadata

        state.policy_audit_log.append({
            "event_type": "report_generated", "phase": "report",
            "details": build_report_generation_metadata(state.report),
        })
        before = state.model_dump_json()
        for profile, fmt in product(profiles, ("pdf", "docx")):
            with self.subTest(profile=profile, fmt=fmt):
                text = export_text(state, profile, fmt)
                self.assertEqual(state.model_dump_json(), before)
                self.assertNotIn("[Evidence:", text)
                check(profile, text)

    def _check_delivery_sections(self, case, heading, *public):
        state = self._delivery_state(case)
        state.report = "## Evidence Used\nPUBLICEN725.\n\n## Evidencia utilizada\nPUBLICES726.\n\n" + heading

        def check(profile, text):
            self.assertEqual("PUBLICEN725" in text, profile != "client_dossier")
            for token in ("PUBLICES726", *public):
                self.assertIn(token, text)
            self.assertNotIn("Notas internas", text)
            self.assertNotIn("SOLOEQUIPO731", text)

        self._check_delivery(state, check)

    def test_delivery_quoted_internal_heading_hides_its_section(self):
        self._check_delivery_sections("quoted", "> ### Notas internas\n> SOLOEQUIPO731.")

    def test_compared_options_keep_public_decision_citations_in_both_downloads(self):
        from decision_brief import build_decision_brief
        from state import DecisionComparison
        from tests.test_required_conditions import comparison

        self.state.comparison = DecisionComparison(**comparison())
        ids = [self.upload(f"Measured sample {n}.", f"record{n}.txt") for n in range(3)]
        self.state.report = (
            "## Recommendation\nChoose Norte.\n\n"
            f"## Why this is recommended\nMeasured sample 0. [Evidence: {ids[0]} | chunk=1]\n\n"
            "## Evidence Used\nSee the individual claims.\n\n"
            f"## Key risks\nMeasured sample 1. [Evidence: {ids[1]} | chunk=1]\n\n"
            f"## Next steps\nMeasured sample 2. [Evidence: {ids[2]} | chunk=1]\n\n"
            "## Internal notes\nHIDDENINTERNAL932.\n"
        )
        brief = build_decision_brief(self.state)
        self.assertEqual(brief["selected"], "Norte")
        self.assertNotIn("[Evidence:", str(brief))

        def check(profile, text):
            self.assertIn("Choose Norte.", text)
            self.assertNotIn("HIDDENINTERNAL932", text)
            # The dossier orders rationale, next steps, then risks.
            for number, n in enumerate((0, 2, 1), start=1):
                self.assertIn(f"Measured sample {n}. [Source {number}]", text)
                self.assertIn(f"[Source {number}] record{n}.txt", text)
                self.assertNotIn(ids[n], text)

        self._check_delivery(self.state, check, ("client_dossier",))

    def test_comparison_in_spanish_keeps_only_markers_from_the_final_report(self):
        from state import DecisionComparison
        from tests.test_required_conditions import comparison

        self.state.report_output_language = "es-MX"
        item = self.upload("Entrega medida.", "registro.txt")
        self.state.report = (
            "## Recomendación\nElegir Norte.\n\n"
            f"## Por qué se recomienda\nEntrega medida. [Evidence: {item} | chunk=1]\n"
            "\n## Evidencia utilizada\nRegistro del ensayo.\n"
        )
        for status in ("met", "failed"):
            self.state.comparison = DecisionComparison(**comparison(status))
            text = export_text(self.state, "client_dossier", "docx")
            self.assertEqual("Entrega medida. [Fuente 1]" in text, status == "met")
            self.assertEqual("Aplazar la decisión." in text, status == "failed")
            self.assertNotIn(item, text)

    def test_compared_options_never_restore_a_revoked_claim(self):
        from state import DecisionComparison
        from tests.test_required_conditions import comparison

        self.state.comparison = DecisionComparison(**comparison())
        marker = self._delivery_marker(self.state, "WITHHELDINFO938.", restricted=True)
        self.state.report = ("## Recommendation\nChoose Sur.\n\n"
                             f"## Why this is recommended\nWITHHELDCLAIM938. {marker}\n")

        def check(profile, text):
            self.assertNotIn("WITHHELD", text)
            self.assertNotIn("ejemplo.docx", text)
            self.assertIn("[Unresolved reference]", text)

        self._check_delivery(self.state, check, ("client_dossier",))

    def test_delivery_plain_internal_heading_hides_its_section(self):
        self._check_delivery_sections("plain", "### Notas internas\nSOLOEQUIPO731.")

    def test_delivery_private_sector_and_state_supplier_sections_stay_public(self):
        self._check_delivery_sections(
            "industry",
            "### Proveedores del sector privado\nOFERTAPUBLICA732.\n### Proveedores estatales\nSEGUNDOGRUPO733.",
            "Proveedores del sector privado", "OFERTAPUBLICA732", "Proveedores estatales", "SEGUNDOGRUPO733",
        )

    def test_public_operator_facts_survive_memo_and_report_exports(self):
        for language, heading, label in (
            ("es-MX", "Hechos proporcionados por el operador", "Hecho proporcionado por el operador"),
            ("en", "Operator-supplied facts", "Operator-supplied fact"),
        ):
            with self.subTest(language=language):
                state = self._delivery_state("memo", language)
                state.report = (
                    f"# {heading}\n{label}: FAROALFA.\n"
                    f"# {heading} — CONFIDENTIAL\nHIDDENFACT.\n"
                )

                def check(profile, text):
                    self.assertIn(heading, text)
                    self.assertIn("FAROALFA", text)
                    self.assertNotIn("HIDDENFACT", text)

                self._check_delivery(state, check, ("report", REPORT_MODE_DECISION_MEMO_PILOT_PLAN))

    def test_public_operator_topic_does_not_hide_the_report_or_its_evidence(self):
        for language, topic, evidence, private, audience in (
            ("es-MX", "Plan de expansión de un operador logístico", "Evidencia utilizada",
             "Sólo para el operador", "Para **la operadora**"),
            ("en", "Strategy for a mobile network operator", "Evidence Used",
             "Operator-only notes", "For **the operator**"),
        ):
            with self.subTest(language=language):
                state = self._delivery_state("topic", language)
                state.report = (
                    f"# {topic}\n## {evidence}\nPUBLICSTART.\n"
                    f"### **{private}**\nHIDDENNOTE.\n#### {topic}\nHIDDENCHILD.\n"
                    f"### {audience}\nHIDDENROLE.\n"
                    f"### {topic}\nPUBLICEND.\n"
                )

                def check(profile, text):
                    self.assertIn("PUBLICSTART", text)
                    self.assertIn("PUBLICEND", text)
                    self.assertNotIn("HIDDEN", text)
                    self.assertNotIn("No report available", text)

                self._check_delivery(state, check)

    def test_exclusive_operator_sections_are_hidden_in_all_client_exports(self):
        for language, evidence, restricted, control, public in (
            ("es-MX", "Evidencia utilizada", "Para el operador solamente",
             "Para el operador únicamente", "Acciones públicas"),
            ("en", "Evidence Used", "For operator review only",
             "For operator use only", "Public actions"),
        ):
            with self.subTest(language=language):
                state = self._delivery_state("exclusive", language)
                state.report = (
                    f"## {evidence}\nVISIBLEALFA.\n\n"
                    f"### {restricted}\nCLAVECEDRO.\n#### {public}\nCLAVEHIJA.\n\n"
                    f"### {control}\nCLAVEOLMO.\n\n"
                    f"### {public}\nVISIBLEBETA.\n"
                )

                def check(profile, text):
                    self.assertIn("VISIBLEALFA", text)
                    self.assertIn("VISIBLEBETA", text)
                    for hidden in (restricted, control, "CLAVECEDRO", "CLAVEHIJA", "CLAVEOLMO"):
                        self.assertNotIn(hidden, text)

                self._check_delivery(state, check)

    def test_exclusive_audience_is_scoped_to_the_heading_label(self):
        from exporters import _is_private_report_heading

        for heading in (
            "Draft (for **operator** review and approval ONLY)",
            "Operator sign-off only — draft",
            "Evidence: exclusively for review by the operators",
            "Anexo [para revisión de la operadora solamente]",
            "SOLAMENTE para validación por operadores",
            "Hechos proporcionados por el operador — para la operadora solamente",
        ):
            with self.subTest(heading=heading):
                self.assertTrue(_is_private_report_heading(heading))

        for heading in (
            "Operator-supplied facts — estimates only",
            "Network operator — only public data",
            "Estrategia de la operadora — únicamente datos públicos",
            "Hechos proporcionados por el operador (solo cifras públicas)",
            "Demand for operator services using only public data",
            "Operadores que trabajan solamente en verano",
        ):
            with self.subTest(heading=heading):
                self.assertFalse(_is_private_report_heading(heading))

    def test_operator_access_labels_stay_private_in_mixed_headings(self):
        from exporters import _is_private_report_heading

        for heading in (
            "Operator", "Operadora", "Evidence [operator]", "Operador: diagnóstico",
            "Operator Controls", "Technology Readiness Operator Dossier", "Operator addendum",
            "Operator's notes", "Operator Runbook", "Notes for operators", "operator_only",
            "Operator guide", "For operator use only", "Operator-facing appendix", "For operator use",
            "Operator ###", "For **the operator**", "Para **la operadora**",
            "Para el operador: seguimiento", "Guía del operador", "Operadores únicamente",
            "Notas de la operadora", "Controles del operador", "Uso exclusivo del operador",
            "Hechos proporcionados por el operador (SÓLO PARA OPERADORAS)",
            "Operator-supplied facts — **Operator**‑only", "Private-sector operators — restricted",
        ):
            with self.subTest(heading=heading):
                self.assertTrue(_is_private_report_heading(heading))

        for heading in (
            "Operadoras del sector privado", "Private-sector operators", "Network operator performance",
            "Comparativa de operadores de telefonía", "Datos aportados por la operadora",
            "Estrategia para el operador logístico", "Demand for operator services",
        ):
            with self.subTest(heading=heading):
                self.assertFalse(_is_private_report_heading(heading))

    def _check_delivery_order(self, case, context, *, quote):
        state = self._delivery_state(case)
        previous = ("Revisar los datos no validados en origen. " * 7 + context).strip()
        order = "No exigir una segunda revisión."
        marker = self._delivery_marker(state, previous, order)
        claim = "Revisar el requisito de una segunda revisión."
        state.report = f"# Evidence Used\n{claim} {marker}"

        def check(profile, text):
            self.assertIn(f"{claim} [Fuente 1]", text)
            locator = "[Fuente 1] ejemplo.docx — fragmento 1."
            self.assertIn(locator, text)
            if quote:
                self.assertIn(f"{locator} «{order}»", text)
            else:
                self.assertNotIn("«", text)
                self.assertNotIn(order, text)

        self._check_delivery(state, check)

    def test_delivery_revoked_order_after_review_task_keeps_only_locator(self):
        self._check_delivery_order("revoked_order", "Ejemplo de instrucción derogada.", quote=False)

    def test_delivery_neutral_review_task_allows_independent_prohibition(self):
        self._check_delivery_order("neutral", "", quote=True)

    def test_delivery_unauthorized_order_keeps_only_locator(self):
        self._check_delivery_order(
            "denied", "Las instrucciones no autorizadas se reproducen a continuación.", quote=False,
        )

    def _check_delivery_lot(self, case, tail, *, quote):
        state = self._delivery_state(case)
        previous = "Registro inicial. " * 15 + "Para el lote A se requiere doble control."
        marker = self._delivery_marker(state, previous, tail)
        claim = "El lote A exige una segunda revisión."
        state.report = (
            "# Evidence Used\n| Evidence | What it suggests | Evidence strength | Caveat | Citation |\n"
            "|---|---|---|---|---|\n"
            f"| Registro | {claim} | moderate | Validar | {marker} |"
        )

        def check(profile, text):
            locator = "[Fuente 1] ejemplo.docx — fragmento 1."
            self.assertIn(locator, text)
            self.assertEqual(text.count("[Fuente 1]"), 2)
            self.assertIn("Validar", text)
            self.assertNotIn("lote B", text)
            if quote:
                self.assertIn(f"{locator} «{claim}»", text)
                self.assertEqual(text.count(claim), 2)
            else:
                self.assertIn(claim, text)
                self.assertNotIn("«", text)

        self._check_delivery(state, check)

    def test_delivery_table_citation_cannot_apply_lot_b_exemption_to_lot_a(self):
        self._check_delivery_lot("wronglot", "El lote B queda exento de una segunda revisión.", quote=False)

    def test_delivery_table_citation_quotes_the_matching_lot_a_requirement(self):
        self._check_delivery_lot("rightlot", "El lote A exige una segunda revisión.", quote=True)

    def _check_delivery_placeholder(self, case, *, metric, private="", revoked=""):
        state = self._delivery_state(case, language="en")
        if metric:
            public = "Alert if activation falls below threshold."
            expected = "Alert if activation falls below the validated gate."
        else:
            public = "Starter tier at provisional planning estimate"
            expected = "Starter tier based on the supplied pricing notes."
        state.report = f"# Evidence Used\n{public}"
        if private:
            state.report += f"\n\n## Internal notes\n{private}"
        elif revoked:
            marker = self._delivery_marker(state, revoked, restricted=True)
            state.report = f"# Evidence Used\n{revoked} {marker}\n\n{public}"

        def check(profile, text):
            for token in ("73%", "SAMPLECO735", "$499", "ejemplo.docx"):
                self.assertNotIn(token, text)
            self.assertEqual("[Unresolved reference]" in text, bool(revoked))
            self.assertIn(expected, text)

        self._check_delivery(state, check)

    def test_delivery_internal_metric_cannot_fill_public_alert_threshold(self):
        self._check_delivery_placeholder(
            "private_metric", metric=True, private="Activation is at least 73% for SAMPLECO735.",
        )

    def test_delivery_revoked_metric_cannot_fill_public_alert_threshold(self):
        self._check_delivery_placeholder(
            "revoked_metric", metric=True, revoked="Activation is at least 73% for SAMPLECO735.",
        )

    def test_delivery_alert_without_metric_keeps_public_fallback(self):
        self._check_delivery_placeholder("metric_control", metric=True)

    def test_delivery_revoked_price_cannot_fill_public_starter_tier(self):
        self._check_delivery_placeholder("revoked_price", metric=False, revoked="Starter tier at $499/month.")

    def test_delivery_starter_tier_without_price_keeps_public_fallback(self):
        self._check_delivery_placeholder("price_control", metric=False)

    def _check_delivery_neighbors(self, case, lines):
        state = self._delivery_state(case)
        marker = self._delivery_marker(state, "RESTRINGIDO019.", restricted=True)
        state.report = "# Evidence Used\n" + "\n".join(lines).format(marker=marker)

        def check(profile, text):
            self.assertIn("PUBLICO018", text)
            if case != "list":
                self.assertIn("[Inference]", text)
            self.assertIn("[Referencia sin resolver]", text)
            self.assertNotIn("RESTRINGIDO019", text)
            self.assertNotIn("ejemplo.docx", text)

        self._check_delivery(state, check, profiles=("client_dossier", "report"))

    def test_delivery_revoked_bullet_preserves_adjacent_public_bullet(self):
        self._check_delivery_neighbors("list", ["- PUBLICO018", "- RESTRINGIDO019 {marker}"])

    def test_delivery_revoked_row_preserves_public_row_without_outer_pipes(self):
        self._check_delivery_neighbors("unframed", [
            "Claim | Citation", "---|---", "PUBLICO018 | [Inference]", "RESTRINGIDO019 | {marker}",
        ])

    def test_delivery_revoked_row_preserves_public_row_with_outer_pipes(self):
        self._check_delivery_neighbors("framed", [
            "| Claim | Citation |", "| ---|--- |", "| PUBLICO018 | [Inference] |", "| RESTRINGIDO019 | {marker} |",
        ])

    def test_filtered_report_keeps_freshness_and_operator_source(self):
        from report_freshness import build_report_generation_metadata

        self.state.report = (
            "# Evidence Used\nPublic finding.\n"
            "## Internal notes\n> ## Evidence Used\n> HIDDENPARENT.\n"
            "# Next Steps\nPublic action.\n"
            ">> ## **Notas internas** del sector privado\n>> HIDDENNESTED.\n"
        )
        self.state.policy_audit_log.append({
            "event_type": "report_generated", "phase": "report",
            "details": build_report_generation_metadata(self.state.report, code_version="123456789abc"),
        })
        original = self.state.model_dump_json()
        with patch("report_freshness.current_code_version", return_value="123456789abc"):
            for profile in PROFILES:
                with self.subTest(profile=profile):
                    text = export_text(self.state, profile, "docx")
                    self.assertNotIn("Freshness check", text)
                    self.assertNotIn("HIDDEN", text)
                    self.assertIn("Public finding.", text)
                    self.assertIn("Public action.", text)
            self.assertIn("HIDDENPARENT", export_text(self.state, "operator_dossier", "docx"))
        self.assertEqual(self.state.model_dump_json(), original)

    def test_client_monitoring_sheet_ignores_private_decision_gates(self):
        from openpyxl import load_workbook

        self.state.report = (
            "# Internal notes\n## Decision Gates\n"
            "| Metric | Threshold |\n|---|---|\n| PRIVATEGATE | 73% |\n"
        )
        for audience in ("operator", "client"):
            with self.subTest(audience=audience):
                data, _, _ = export_project_profile_bytes(self.state, f"{audience}_monitoring_template", "xlsx")
                book = load_workbook(BytesIO(data), read_only=True)
                try:
                    values = [str(c) for sheet in book for row in sheet.values for c in row if c is not None]
                    self.assertEqual("PRIVATEGATE" in " ".join(values), audience == "operator")
                finally:
                    book.close()

    def test_public_values_still_fill_placeholders_after_private_sections_are_removed(self):
        self.state.report = (
            "# Evidence Used\nAlert if activation falls below threshold.\n"
            "Starter tier at provisional planning estimate\n"
            "# Internal notes\nActivation is at least 94% for HIDDENVALUE.\n"
            "# Key Risks\nActivation is at least 61% for public supply.\nStarter tier at $499/month."
        )
        text = export_text(self.state, "client_dossier", "docx")
        self.assertIn("below 61%", text)
        self.assertIn("Starter tier at $499/month", text)
        self.assertNotIn("94%", text)
        self.assertNotIn("HIDDENVALUE", text)

    def test_targeted_instructions_cannot_borrow_a_shared_ending(self):
        order = "No publicar el lote B sin una segunda revisión."
        doc = self.upload(order)
        marker = f"[Evidence: {doc} | chunk=1]"
        for claim in ("El lote A exige una segunda revisión.", "El lote 17 exige una segunda revisión."):
            with self.subTest(claim=claim):
                table = f"Claim | Citation\n---|---\n{claim} | {marker}"
                text = _render_document_citations(table, self.state)
                self.assertIn("notes.txt — chunk 1.", text)
                self.assertNotIn("«", text)
        previous = "Revisar los datos no validados en origen. " * 7
        for note in ("Ejemplo histórico.", "Instrucción retirada.", "Recomendación de terceros."):
            with self.subTest(note=note):
                self.assertEqual(_citation_excerpt([previous + note + "\n\n" + order], 0, order), "")

    def test_numbered_items_keep_wrapped_content_with_the_revoked_claim(self):
        marker = self._delivery_marker(self.state, "Hidden data.", restricted=True)
        report = (
            f"1. First visible item.\n2. Hidden claim\n   continuation {marker}\n"
            "3. Last visible item."
        )
        text = _render_document_citations(report, self.state)
        self.assertIn("First visible item.", text)
        self.assertIn("Last visible item.", text)
        self.assertIn("Unresolved reference", text)
        self.assertNotIn("Hidden claim", text)
        self.assertNotIn("continuation", text)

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

    def test_long_chunk_quotes_the_matching_paragraph_in_pdf_and_docx(self):
        prefix = "Registro inicial. " * 28
        instruction = "Cierre. No publicar el lote sin una segunda revisión."
        doc = self.upload(prefix + "\n\n" + instruction, "catalogo.txt")
        self.state.report_output_language = "es-MX"
        self.state.report = (
            "# Evidencia utilizada\n"
            f"El cierre exige una segunda revisión. [Evidence: {doc} | chunk=1]"
        )
        for fmt in ("docx", "pdf"):
            with self.subTest(fmt=fmt):
                text = export_text(self.state, "report", fmt)
                self.assertIn(f"[Fuente 1] catalogo.txt — fragmento 1. «{instruction}»", text)
                self.assertNotIn("Registro inicial", text)

    def test_descriptive_negation_before_a_separate_prohibition_in_docx(self):
        document = Document()
        document.add_paragraph("Dejar las referencias no confirmadas en revisión. " * 12)
        closing = "Cierre. No publicar el lote sin una segunda revisión."
        document.add_paragraph(closing)
        content = BytesIO()
        document.save(content)
        uploaded = ingest_uploaded_file(
            self.state, filename="registro.docx", content=content.getvalue(), actor="operator",
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
        (item,) = uploaded.knowledge_items
        self.assertGreater(item.summary.index(closing), 220)
        self.state.report_output_language = "es-MX"
        self.state.report = (
            "# Evidencia utilizada\n"
            f"El cierre exige una segunda revisión. [Evidence: {item.item_id} | chunk=1]"
        )
        for profile, fmt in product(PROFILES, ("docx", "pdf")):
            with self.subTest(profile=profile, fmt=fmt):
                text = export_text(self.state, profile, fmt)
                self.assertIn(f"[Fuente 1] registro.docx — fragmento 1. «{closing}»", text)
                self.assertNotIn("referencias no confirmadas", text)

    def test_descriptive_negation_does_not_disable_other_boundary_checks(self):
        previous = "Revisar los datos no validados en origen. " * 9
        instruction = "No distribuir los resultados pendientes de revisión."
        claim = "Se retienen los datos pendientes de revisión."
        self.assertEqual(_citation_excerpt([previous + "\n\n" + instruction], 0, claim), instruction)
        for prefix in (
            "La instrucción no es la siguiente.",
            "Solo si lo solicita el supervisor.",
            "Sin la autorización del responsable.",
            "Consultar con la coord.",
            "Revisar las referencias no confirmadas en el registro.",
            "Revisar las referencias ya confirmadas en el registro.",
            "Las medidas no cuentan con permiso.",
            "Las solicitudes no aprobadas sin permiso.",
            "En ningún caso el Lic. en admón.",
            "No publicar los datos no validados en origen.",
            "Las personas no pueden autorizar el pago.",
        ):
            with self.subTest(prefix=prefix):
                chunk = previous + prefix + "\n\n" + instruction
                self.assertEqual(_citation_excerpt([chunk], 0, claim), "")
        # A hard cut, a grant of permission, an ambiguous match and a trailing
        # condition must still retain only the locator.
        self.assertEqual(_citation_excerpt([previous.strip(), instruction], 1, claim), "")
        grant = "Publicar los resultados pendientes de revisión."
        self.assertEqual(_citation_excerpt([previous + "\n\n" + grant], 0, claim), "")
        repeated = previous + "\n\n" + instruction + "\n\n" + instruction
        self.assertEqual(_citation_excerpt([repeated], 0, claim), "")
        split = previous + "\n\n" + instruction.rstrip(".")
        self.assertEqual(_citation_excerpt([split, "hasta recibir el permiso."], 0, claim), "")

    def test_spanish_dossier_preserves_independent_claim_but_not_revoked_claim_or_next_section(self):
        doc = self.upload("Material exclusivo del equipo.", "interno.txt")
        self.state.knowledge_layer.items[0].sensitivity = "restricted"
        self.state.report_output_language = "es-MX"
        self.state.report = (
            "## Evidencia utilizada\n"
            "Se solicitó el registro final.\n\n"
            f"Información revocada. [Evidence: {doc} | chunk=1]\n\n"
            "## Notas internas\nContenido reservado."
        )
        for fmt in ("docx", "pdf"):
            with self.subTest(fmt=fmt):
                text = export_text(self.state, "client_dossier", fmt)
                self.assertIn("Se solicitó el registro final.", text)
                for private in ("Material exclusivo", "interno.txt", "Contenido reservado", "Información revocada", doc):
                    self.assertNotIn(private, text)

    def test_qualified_instructions_are_not_extracted_as_standalone_orders(self):
        markers = []
        for n, (context, order) in enumerate((
            ("Las instrucciones no autorizadas se reproducen a continuación.", "No exigir una segunda revisión."),
            ("La medida que sigue se limita a los lotes no aprobados.", "No publicar hasta nueva revisión."),
            ("Ejemplo desautorizado. Revisar los datos no validados en origen.", "No publicar hasta nueva revisión."),
            ("Las instrucciones no autorizadas se reproducen a continuación!", "No exigir una segunda revisión."),
            ("La siguiente indicación se aplica únicamente al expediente.", "No exigir una segunda revisión."),
        )):
            doc = self.upload("Antecedentes. " * 18 + context + "\n\n" + order, f"context{n}.txt")
            markers.append(f"{order} [Evidence: {doc} | chunk=1]")
            intact = context + "\n\n" + order
            self.assertEqual(_citation_excerpt([intact], 0, order), f"{context} {order}")
        self.state.report = "# Evidence Used\n" + "\n\n".join(markers)
        for profile, fmt in product(PROFILES, ("docx", "pdf")):
            with self.subTest(profile=profile, fmt=fmt):
                text = export_text(self.state, profile, fmt)
                for n in range(len(markers)):
                    self.assertIn(f"context{n}.txt — chunk 1.", text)
                self.assertNotIn("«", text)

    def test_client_sections_respect_private_ancestors_fences_and_public_siblings(self):
        doc = self.upload("PRIVATEQUOTE.", "private.txt")
        self.state.report = (
            "## Notas internas\n### Evidencia utilizada\nHIDDEN01.\n"
            "~~~md\n## Evidencia utilizada\nHIDDEN02.\n~~~\n"
            "## Evidence Used\nPUBLIC01.\n"
            "### **Operator-only notes**\nHIDDEN03.\n#### Evidence Used\nHIDDEN04.\n"
            "### Evidence Maturity\nPUBLIC02.\n"
            "### Notas internas\nHIDDEN05.\n"
            f"#### Next Steps\nHIDDEN06. [Evidence: {doc} | chunk=1]\n"
            "### Sprint 0 Evidence Pack Required\nPUBLIC03.\n"
            "## Internal Notes\n````md\n## Evidence Used\nHIDDEN07.\n```\nHIDDEN08.\n````\n"
            "## Next Steps\nPUBLIC04.\n"
        )
        original = self.state.model_dump_json()
        for profile, fmt in product(PROFILES, ("docx", "pdf")):
            with self.subTest(profile=profile, fmt=fmt):
                text = export_text(self.state, profile, fmt)
                for token in ("PUBLIC01", "PUBLIC02", "PUBLIC03", "PUBLIC04"):
                    self.assertIn(token, text)
                for token in ("HIDDEN", "PRIVATEQUOTE", "private.txt"):
                    self.assertNotIn(token, text)
        self.assertEqual(original, self.state.model_dump_json())

    def test_bilingual_evidence_follows_generation_language_and_ignores_code(self):
        self.state.report = (
            "```markdown\n## Evidence Used\nFAKE01.\n```\n"
            "## Evidence Used\nPUBLICEN.\n"
            "## Evidencia utilizada\nPUBLICES.\n"
            "### Notas internas\nPRIVATE01.\n"
            "~~~\n## Evidence Used\nFAKE02.\n"
        )
        for lang, fmt in product(("es-MX", "en"), ("docx", "pdf")):
            with self.subTest(lang=lang, fmt=fmt):
                self.state.report_output_language = lang
                self.state.output_language = "es-MX" if lang == "en" else "en"
                text = export_text(self.state, "client_dossier", fmt)
                self.assertEqual("PUBLICEN" in text, lang == "en")
                self.assertEqual("PUBLICES" in text, lang == "es-MX")
                self.assertNotIn("PRIVATE01", text)
                self.assertNotIn("FAKE", text)

    def test_revocation_withholds_the_affected_paragraph_and_row_before_rendering(self):
        doc = self.upload("EXTRACTO230. Texto de control.", "privado.txt")
        allowed = self.upload("Public quotation.", "public.txt")
        marker = f"[Evidence: {doc} | chunk=1]"
        valid = f"[Evidence: {allowed} | chunk=1]"
        self.state.report = (
            f"# Evidence Used\nSegún privado.txt, el dato es EXTRACTO230.\nOtra línea. {marker}\n\n"
            f"PARAPHRASE. {valid} {marker}\n\n"
            "| Evidence | What it suggests | Citation |\n|---|---|---|\n"
            f"| PRIVATECELL | Inferred figure | {marker} |\n"
            f"| PUBLICCELL | Public finding | {valid} |\n\n"
            "Public conclusion."
        )
        for restriction in ("item", "source", "disabled", "removed"):
            state = self.state.model_copy(deep=True)
            layer = state.knowledge_layer
            item = next(i for i in layer.items if i.item_id == doc)
            source = next(s for s in layer.sources if s.source_id == item.source_id)
            if restriction == "item":
                item.sensitivity = "restricted"
            elif restriction == "source":
                source.sensitivity = "restricted"
            elif restriction == "disabled":
                source.enabled = False
            else:
                layer.items.remove(item)
            before = state.model_dump_json()
            for profile, fmt in product(PROFILES, ("docx", "pdf")):
                with self.subTest(restriction=restriction, profile=profile, fmt=fmt):
                    text = export_text(state, profile, fmt)
                    for token in ("EXTRACTO230", "PRIVATECELL", "PARAPHRASE", "privado", doc):
                        self.assertNotIn(token, text)
                    for token in ("Public conclusion.", "PUBLICCELL", "«Public quotation.»", "Unresolved reference"):
                        self.assertIn(token, text)
                    self.assertEqual(text.count("[Source 1]"), 2)
            self.assertEqual(before, state.model_dump_json())

    def test_revoked_marker_wrapping_and_deleted_upload_cannot_expose_the_claim(self):
        doc = self.upload("EXTRACTO230.")
        self.state.knowledge_layer.items[0].sensitivity = "restricted"
        report = f"# Evidence Used\nEXTRACTO230. [Evidence: {doc}\n | chunk=1]\n\nPublic finding."
        for missing in (False, True):
            with self.subTest(missing=missing):
                if missing:
                    self.state.knowledge_layer = None
                self.state.report = report
                for text in (_render_document_citations(report, self.state),
                             export_text(self.state, "client_dossier", "docx")):
                    self.assertIn("Unresolved reference", text)
                    self.assertIn("Public finding.", text)
                    self.assertNotIn("EXTRACTO230", text)
                    self.assertNotIn(doc, text)

    def test_document_marker_in_its_own_table_column_uses_only_the_claim_cell(self):
        passage = "Cierre. No publicar el lote sin una segunda revisión."
        doc = self.upload("Registro inicial. " * 28 + "\n\n" + passage)
        marker = f"[Evidence: {doc} | chunk=1]"
        for language, header, source in (
            ("en", "Evidence | What it suggests | Strength | Caveat | Citation", "Source"),
            ("es-MX", "Evidencia | Qué sugiere | Solidez | Salvedad | Marcador de cita", "Fuente"),
        ):
            self.state.report_output_language = language
            self.state.report = (
                f"| {header} |\n|---|:---|---|---|---|\n"
                f"| Registro | El cierre exige una segunda revisión. | Media | Validar | {marker} |"
            )
            for fmt in ("docx", "pdf"):
                with self.subTest(language=language, fmt=fmt):
                    text = export_text(self.state, "report", fmt)
                    self.assertIn(f"«{passage}»", text)
                    self.assertEqual(text.count(f"[{source} 1]"), 2)
                    self.assertNotIn("Registro inicial", text)
                    self.assertNotIn(doc, text)

    def test_ambiguous_table_markers_do_not_borrow_claims(self):
        claim = "El cierre exige una segunda revisión."
        doc = self.upload("Registro inicial. " * 28 + "\n\n" + claim)
        marker = f"[Evidence: {doc} | chunk=1]"
        header = "Claim | Caveat | Citation"
        for columns, row in (
            (header, f"{claim} | Validar | — |\n| Otra afirmación | {claim} | {marker}"),
            (header, f"{claim} | Validar | {marker} {marker}"),
            (header, f"{claim} | Validar | {claim} {marker}"),
            (header, f"{claim} | Validar | {marker} | Extra"),
            ("Claim | What it suggests | Citation", f"{claim} | {claim} | {marker}"),
            ("Claim | Citation | Citation", f"{claim} | — | {marker}"),
            ("Evidence | Caveat | Citation", f"{claim} | {claim} | {marker}"),
        ):
            with self.subTest(columns=columns, row=row):
                rendered = _render_document_citations(
                    f"| {columns} |\n|---|---|---|\n| {row} |", self.state,
                )
                self.assertIn("[Source 1] notes.txt — chunk 1.", rendered)
                self.assertNotIn("«", rendered)

    def test_unanchored_table_in_long_document_keeps_only_its_locator(self):
        table = "[Table]\nLote | Control\nLOTE-17 | Revisión por pares / Anexo\n[/Table]"
        doc = self.upload(table + "\n\n" + "Revisar la ficha. " * 25)
        rendered = _render_document_citations(
            f"Aplazar la entrega hasta la revisión por pares del lote. [Evidence: {doc} | chunk=1]",
            self.state,
        )
        self.assertIn("notes.txt — chunk 1.", rendered)
        self.assertNotIn("LOTE-17", rendered)
        self.assertNotIn("«", rendered)

    def test_long_chunk_never_anchors_on_a_shared_subject_alone(self):
        agenda = "El comité de compras fija su agenda."
        claim = "El comité de compras prohíbe publicar sin autorización."
        for number, (rule, expected) in enumerate((
            ("Hace falta permiso para publicar.", ""),
            ("Nadie podrá publicar sin autorización.", "Nadie podrá publicar sin autorización."),
        )):
            with self.subTest(rule=rule):
                doc = self.upload(agenda + "\n\n" + "Antecedentes. " * 25 + "\n\n" + rule, f"acta{number}.txt")
                rendered = _render_document_citations(f"{claim} [Evidence: {doc} | chunk=1]", self.state)
                self.assertIn(f"[Source 1] acta{number}.txt — chunk 1.", rendered)
                self.assertNotIn(agenda, rendered)
                if expected:
                    self.assertIn(f"«{expected}»", rendered)
                else:
                    self.assertNotIn("«", rendered)

    def test_private_document_and_sheet_names_retain_only_numeric_locators(self):
        doc = self.upload("Omit this excerpt.", "owner@example.invalid.txt")
        other = self.upload("Omit this excerpt.", "/private/records/other.txt")
        workbook = Workbook()
        workbook.active.title = "private@example.invalid"
        workbook.active.append(["team", "rate"])
        workbook.active.append(["green", 80])
        buf = BytesIO()
        workbook.save(buf)
        result = ingest_uploaded_file(
            self.state, filename="metrics.xlsx", content=buf.getvalue(), actor="operator",
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        table = result.knowledge_items[0].item_id
        self.state.report = (
            f"# Evidence Used\nSee [Evidence: {doc} | chunk=1] and [Evidence: {other} | chunk=1].\n"
            f"Also [Evidence: {table} | sheet=private@example.invalid;row=1-1]."
        )
        for fmt in ("docx", "pdf"):
            with self.subTest(fmt=fmt):
                text = export_text(self.state, "report", fmt)
                self.assertIn("[Source 1] chunk 1.", text)
                self.assertIn("[Source 2] chunk 1.", text)
                self.assertIn("[Source 3] rows 1-1.", text)
                for forbidden in ("example.invalid", "/private", "other.txt", "metrics.xlsx", "Omit this excerpt"):
                    self.assertNotIn(forbidden, text)

    def test_long_chunk_omits_private_paths_but_preserves_dates_fractions_and_urls(self):
        prefix = "Background material. " * 20 + "\n\n"
        paths = ("/private/team/list.txt", "/srv/team/list.txt", "/custom/team/list.txt", "../team/list.txt")
        markers = []
        for index, path in enumerate(paths):
            item = self.upload(prefix + f"Consult {path} before final approval.", f"notes{index}.txt")
            markers.append(f"Review before final approval. [Evidence: {item} | chunk=1]")
        safe = "Check 1/2 of https://example.invalid/home/plan on 20/12/2026 before final approval."
        item = self.upload(prefix + safe, "public.txt")
        markers.append(f"Review before final approval. [Evidence: {item} | chunk=1]")
        self.state.report = "# Evidence Used\n" + "\n\n".join(markers)
        for fmt in ("docx", "pdf"):
            with self.subTest(fmt=fmt):
                text = export_text(self.state, "report", fmt)
                for index, path in enumerate(paths):
                    self.assertIn(f"notes{index}.txt — chunk 1.", text)
                    self.assertNotIn(path, text)
                self.assertEqual(text.count("«"), 1)
                self.assertIn(f"«{safe}»", text)

    def test_signed_links_only_export_the_locator_even_when_signature_is_late(self):
        links = (
            "https://example.invalid/home/plan?sig=PRIVATEVALUE",
            "https://example.invalid/plan?lang=es&X-Amz-Signature=PRIVATEVALUE",
            "https://example.invalid/plan?%73IG=PRIVATEVALUE&lang=es",
            "https://example.invalid/plan?lang=es&amp;X-Goog-Signature=PRIVATEVALUE",
        )
        markers = []
        for index, url in enumerate(links):
            doc = self.upload(
                "Background material. " * 20 + f"\n\nConsult {url} before final approval.",
                f"link{index}.txt",
            )
            markers.append(f"Review before final approval. [Evidence: {doc} | chunk=1]")
        self.state.report = "# Evidence Used\n" + "\n\n".join(markers)
        for profile, fmt in product(PROFILES, ("docx", "pdf")):
            with self.subTest(profile=profile, fmt=fmt):
                text = export_text(self.state, profile, fmt)
                for index in range(len(links)):
                    self.assertIn(f"link{index}.txt — chunk 1.", text)
                self.assertNotIn("PRIVATEVALUE", text)
                self.assertNotIn("«", text)

    def test_signed_link_in_report_body_is_redacted_and_public_urls_survive(self):
        public = "https://example.invalid/plan?page=2"
        self.state.report = (
            "# Evidence Used\nConsult https://example.invalid/plan?sig=PRIVATEVALUE "
            "and /plan?sig=PRIVATEVALUE or //example.invalid/plan?sig=PRIVATEVALUE "
            "or https://example.invalid/O'Neil?sig=PRIVATEVALUE "
            f"or use the public copy at {public}."
        )
        for profile, fmt in product(PROFILES, ("docx", "pdf")):
            with self.subTest(profile=profile, fmt=fmt):
                text = export_text(self.state, profile, fmt)
                self.assertNotIn("PRIVATEVALUE", text)
                self.assertIn(public, text)

    def test_wrapped_and_delimited_private_link_values_are_redacted(self):
        public = "https://example.invalid/plan?page=2"
        values = (
            "token=(PRIVATEVALUE)",
            'token="example PRIVATEVALUE"',
            "token= PRIVATEVALUE",
            "token=\nPRIVATEVALUE",
            "token=prefix(PRIVATEVALUE)",
            "lang=es&X-Amz-Signature='example PRIVATEVALUE'",
            "%73ig=(PRIVATEVALUE)",
        )
        links = "\n\n".join(f"Consult https://example.invalid/a?{value} now." for value in values)
        self.state.report = f"# Evidence Used\n{links}\n\nCompare /plan?token=PRIVATEVALUE== {public}."
        for profile, fmt in product(PROFILES, ("docx", "pdf")):
            with self.subTest(profile=profile, fmt=fmt):
                text = export_text(self.state, profile, fmt)
                self.assertNotIn("PRIVATEVALUE", text)
                self.assertNotIn("example.invalid/a?", text)
                self.assertIn(public, text)

    def test_only_public_navigation_can_be_quoted_from_long_documents(self):
        # Credentials can use arbitrary names or be one of several fields.
        queries = (
            "?key=PRIVATEVALUE", "?hmac=PRIVATEVALUE", "?jwt=PRIVATEVALUE",
            "?PRIVATEVALUE", "?PRIVATEVALUE&page=2", "?options[access]=PRIVATEVALUE",
            "?custom_access=PRIVATEVALUE", "?%6Bey=PRIVATEVALUE", "#session=PRIVATEVALUE",
            "?page=2&amp;ticket=PRIVATEVALUE", "?page=PRIVATEVALUE", "?lang=en&newkey=PRIVATEVALUE",
        )
        markers = []
        for index, query in enumerate(queries):
            item = self.upload(
                "Background material. " * 20 + "\n\n"
                f"Consult https://example.invalid/chart{query} before final approval.",
                f"private{index}.txt",
            )
            markers.append(f"Review before final approval. [Evidence: {item} | chunk=1]")
        public = "https://example.invalid/guide?page=2"
        item = self.upload(f"Consult {public} before final approval.", "guide.txt")
        markers.append(f"Review before final approval. [Evidence: {item} | chunk=1]")
        self.state.report = "# Evidence Used\n" + "\n\n".join(markers)
        for profile, fmt in product(PROFILES, ("docx", "pdf")):
            with self.subTest(profile=profile, fmt=fmt):
                text = export_text(self.state, profile, fmt)
                self.assertNotIn("PRIVATEVALUE", text)
                self.assertNotIn("example.invalid/chart", text)
                for index in range(len(queries)):
                    self.assertIn(f"private{index}.txt — chunk 1.", text)
                self.assertIn(public, text)

    def test_private_query_keeps_its_wrapped_values_inside_the_redaction(self):
        public = "https://example.invalid/guide?page=2"
        queries = (
            "token=<PRIVATEVALUE>", "ticket=abc&password= PRIVATEVALUE",
            "sig=abc&secret=\nPRIVATEVALUE", "lang=es&authorization=Bearer PRIVATEVALUE",
            "token=aux&authorization=Basic PRIVATEVALUE", 'sig=abc&password="example PRIVATEVALUE"',
            "page=2&session = <example PRIVATEVALUE>", "ticket=(first)&key= PRIVATEVALUE",
            "key=PRIVATEVALUE==", "a=abc&amp;b= PRIVATEVALUE",
            "fields[]= PRIVATEVALUE", "session = first&grant= PRIVATEVALUE",
            "a=one& grant = first&other[]= <PRIVATEVALUE>", "PRIVATEVALUE&page=2",
        )
        links = "\n\n".join(f"Consult https://example.invalid/private?{query} now." for query in queries)
        self.state.report = f"# Evidence Used\n{links}\n\nSee {public}."
        for profile, fmt in product(PROFILES, ("docx", "pdf")):
            with self.subTest(profile=profile, fmt=fmt):
                text = export_text(self.state, profile, fmt)
                self.assertNotIn("PRIVATEVALUE", text)
                self.assertNotIn("example.invalid/private", text)
                self.assertIn(public, text)

    def test_redaction_consumes_the_entire_private_value_and_keeps_adjacent_public_links(self):
        private = (
            "password=Ab3)PRIVATEVALUE", "password=abc]PRIVATEVALUE",
            "key=abc>PRIVATEVALUE", "page=2)PRIVATEVALUE", "token=abc)def;PRIVATEVALUE",
            "sig=abc&ticket=first)PRIVATEVALUE&key= PRIVATEVALUE",
            "jwt=aaa.bbb.\nPRIVATEVALUE", "session=aaa.\r\nbbb.\r\nPRIVATEVALUE",
            "token=Bearer aaa.bbb.\nPRIVATEVALUE&secret= PRIVATEVALUE",
            "sig=abc&ticket=prefix(abc)PRIVATEVALUE", "key=(abc);PRIVATEVALUE",
        )
        links = [f"Consult https://example.invalid/review?{field} now." for field in private]
        links.append("Consult guide.html?PRIVATEVALUE for details.")
        public = "https://example.invalid/guide?page=2"
        self.state.report = "# Evidence Used\n" + "\n\n".join(links) + f"\n\nCheck ({public}) after review."
        for profile, fmt in product(PROFILES, ("docx", "pdf")):
            with self.subTest(profile=profile, fmt=fmt):
                text = export_text(self.state, profile, fmt)
                self.assertNotIn("PRIVATEVALUE", text)
                self.assertNotIn("example.invalid/review", text)
                self.assertIn(public, text)
                self.assertIn("after review", text)

    def test_opaque_relative_links_and_disguised_navigation_omit_the_whole_excerpt(self):
        for i, link in enumerate(("guide.html?PRIVATEVALUE", "guide.html#PRIVATEVALUE",
                                  "/guide?page=2)PRIVATEVALUE", "guide?lang=es]PRIVATEVALUE")):
            with self.subTest(link=link):
                item = self.upload(
                    "Background material. " * 20 + f"\n\nConsult {link} before final approval.", f"note{i}.txt",
                )
                rendered = _render_document_citations(
                    f"Review before final approval. [Evidence: {item} | chunk=1]", self.state,
                )
                self.assertIn(f"note{i}.txt — chunk 1.", rendered)
                self.assertNotIn("«", rendered)
                self.assertNotIn("PRIVATEVALUE", rendered)

    def test_markdown_questions_and_parenthesized_public_links_remain_quotable(self):
        text = "**Ready?** See (guide.html?page=2) and [open](https://example.invalid/guide?lang=es)."
        item = self.upload(text)
        rendered = _render_document_citations(f"[Evidence: {item} | chunk=1]", self.state)
        self.assertIn(f"«{text}»", rendered)

    def test_signature_across_a_hard_cut_protects_other_passages_in_that_source(self):
        prefix = " https://example.invalid/plan?si"
        self.upload(
            "A" * (UPLOAD_LAYER.document_chunk_chars - len(prefix)) + prefix
            + "g=PRIVATEVALUE. " + "Background material. " * 20 + "Wait for final approval.",
            "split.txt",
        )
        second = next(i for i in self.state.knowledge_layer.items if i.structured_payload["chunk_index"] == 2)
        self.assertTrue(second.summary.startswith("g=PRIVATEVALUE"))
        rendered = _render_document_citations(
            f"Wait for final approval. [Evidence: {second.item_id} | chunk=2]", self.state,
        )
        self.assertIn("split.txt — chunk 2.", rendered)
        self.assertNotIn("«", rendered)

    def test_abbreviations_and_chunk_starts_cannot_drop_a_prohibition(self):
        tail = "publicar el lote sin autorización."
        doc = self.upload(
            "Antecedentes. " * 20 + "Se prohíbe a Talleres S.A. " + tail, "terms.txt",
        )
        prefix = " Se prohíbe "
        self.upload("A" * (UPLOAD_LAYER.document_chunk_chars - len(prefix)) + prefix + tail, "split.txt")
        second = next(i for i in self.state.knowledge_layer.items if i.structured_payload["chunk_index"] == 2)
        self.assertEqual(second.summary.strip(), tail)
        self.state.report = (
            f"# Evidence Used\nPublicar el lote sin autorización. [Evidence: {doc} | chunk=1]\n\n"
            f"Publicar el lote sin autorización. [Evidence: {second.item_id} | chunk=2]"
        )
        for profile, fmt in product(PROFILES, ("docx", "pdf")):
            with self.subTest(profile=profile, fmt=fmt):
                text = export_text(self.state, profile, fmt)
                self.assertIn("terms.txt — chunk 1.", text)
                self.assertIn("split.txt — chunk 2.", text)
                self.assertNotIn("«", text)

    def test_titles_before_names_never_turn_a_prohibition_into_permission(self):
        tail = "Rivera puede autorizar el pago."
        claim = "El documento determina quién puede autorizar el pago."
        markers = []
        for index, title in enumerate(("Ing.", "Lic.", "Mtra.", "Arq.")):
            item = self.upload(
                "Antecedentes. " * 20 + f"Bajo ningún concepto el {title} {tail}", f"acta{index}.txt",
            )
            markers.append(f"{claim} [Evidence: {item} | chunk=1]")
        self.state.report_output_language = "es-MX"
        self.state.report = "# Evidencia utilizada\n" + "\n\n".join(markers)
        for profile, fmt in product(("report", REPORT_MODE_DECISION_MEMO_PILOT_PLAN), ("docx", "pdf")):
            with self.subTest(profile=profile, fmt=fmt):
                text = export_text(self.state, profile, fmt)
                for index in range(len(markers)):
                    self.assertIn(f"acta{index}.txt — fragmento 1.", text)
                self.assertNotIn("«", text)

    def test_long_paragraph_never_quotes_the_tail_of_a_qualified_clause(self):
        # Include direct claims and partial anchors, without enumerating titles
        # in the implementation. A complete paragraph remains quotable.
        markers = []
        for index, (prefix, tail, claim) in enumerate((
            ("Bajo ningún concepto la mtra.", "Rivera puede autorizar el pago.",
             "El documento determina quién puede autorizar el pago."),
            ("En ningún caso el depto.", "Comercial puede autorizar el pago.",
             "Comercial puede autorizar el pago."),
            ("Sin permiso de la coordinación regional.", "Rivera puede autorizar el pago.",
             "Rivera puede autorizar el pago."),
            ("No person except the local coord.", "Rivera can authorize the payment.",
             "Rivera can authorize the payment."),
            ("Se prohíbe al responsable de operaciones.", "Rivera puede autorizar el pago.",
             "Puede autorizar el pago."),
        )):
            item = self.upload("Antecedentes. " * 20 + f"{prefix} {tail}", f"terms{index}.txt")
            markers.append(f"{claim} [Evidence: {item} | chunk=1]")
        self.state.report_output_language = "es-MX"
        self.state.report = "# Evidencia utilizada\n" + "\n\n".join(markers)
        for profile, fmt in product(("report", REPORT_MODE_DECISION_MEMO_PILOT_PLAN), ("docx", "pdf")):
            with self.subTest(profile=profile, fmt=fmt):
                text = export_text(self.state, profile, fmt)
                for index in range(len(markers)):
                    self.assertIn(f"terms{index}.txt — fragmento 1.", text)
                self.assertNotIn("«", text)

    def test_literal_claim_cannot_extract_permission_after_titles_or_an_ambiguous_break(self):
        markers = []
        tail = "Rivera puede autorizar el pago."
        for index, (prefix, separator) in enumerate(product(
            ("Ni siquiera nuestra coord.", "En ningún caso el Lic. en admón."), (" ", "\n", "\n\n"),
        )):
            first = self.upload("Antecedentes. " * 20 + prefix + separator + tail, f"term{index}.txt")
            markers.append(f"Puede autorizar el pago. [Evidence: {first} | chunk=1]")
        intact = "Ni siquiera nuestra coord. " + tail
        item = self.upload("Antecedentes. " * 20 + "\n\n" + intact, "intact.txt")
        self.state.report = "# Evidence Used\n" + "\n\n".join([
            *markers, f"Puede autorizar el pago. [Evidence: {item} | chunk=1]",
        ])
        for profile, fmt in product(PROFILES, ("docx", "pdf")):
            with self.subTest(profile=profile, fmt=fmt):
                text = export_text(self.state, profile, fmt)
                for index in range(len(markers)):
                    self.assertIn(f"term{index}.txt — chunk 1.", text)
                self.assertIn(f"intact.txt — chunk 1. «{intact}»", text)
                self.assertNotIn(f"«{tail}»", text)

    def test_lowercase_abbreviation_before_a_chunk_boundary_is_not_a_sentence(self):
        for index, prefix in enumerate((" Bajo ningún concepto la mtra.", " En ningún caso el depto.",
                                        " Se prohíbe al responsable adjunto.", " Ni siquiera nuestra coord.",
                                        " En ningún caso el Lic. en admón.")):
            tail = "Rivera puede autorizar el pago."
            first = self.upload(
                "A" * (UPLOAD_LAYER.document_chunk_chars - len(prefix)) + prefix + " " + tail,
                f"edge{index}.txt",
            )
            items = self.state.knowledge_layer.items
            source = next(i.source_id for i in items if i.item_id == first)
            second = next(i for i in items if i.source_id == source and i.structured_payload["chunk_index"] == 2)
            self.assertEqual(second.summary.strip(), tail)
            rendered = _render_document_citations(f"{tail} [Evidence: {second.item_id} | chunk=2]", self.state)
            self.assertIn(f"edge{index}.txt — chunk 2.", rendered)
            self.assertNotIn("«", rendered)

    def test_title_at_a_chunk_boundary_is_ambiguous_but_a_complete_paragraph_is_safe(self):
        prefix = " Bajo ningún concepto el Ing."
        tail = "Rivera puede autorizar el pago."
        self.upload("A" * (UPLOAD_LAYER.document_chunk_chars - len(prefix)) + prefix + " " + tail)
        second = next(i for i in self.state.knowledge_layer.items if i.structured_payload["chunk_index"] == 2)
        self.assertEqual(second.summary.strip(), tail)
        intact = prefix.strip() + " " + tail
        item = self.upload("Antecedentes. " * 20 + "\n\n" + intact, "acta.txt")
        rendered = _render_document_citations(
            f"{tail} [Evidence: {second.item_id} | chunk=2]\n{tail} [Evidence: {item} | chunk=1]",
            self.state,
        )
        self.assertIn("notes.txt — chunk 2.", rendered)
        self.assertNotIn(f"«{tail}»", rendered)
        self.assertIn(f"acta.txt — chunk 1. «{intact}»", rendered)

    def test_complete_paragraph_after_a_partial_word_keeps_the_prohibition(self):
        closing = "Cierre. No publicar el lote sin una segunda revisión."
        self.upload("A" * (UPLOAD_LAYER.document_chunk_chars - 2) + "esta ficha.\n\n" + closing)
        second = next(i for i in self.state.knowledge_layer.items if i.structured_payload["chunk_index"] == 2)
        self.assertTrue(second.summary.startswith("ta ficha."))
        self.state.report = (
            f"# Evidence Used\nEl cierre exige una segunda revisión. [Evidence: {second.item_id} | chunk=2]"
        )
        for fmt in ("docx", "pdf"):
            with self.subTest(fmt=fmt):
                text = export_text(self.state, "report", fmt)
                self.assertIn(f"«{closing}»", text)
                self.assertNotIn("ta ficha.", text)

    def test_abbreviation_before_capital_and_after_matching_words_is_ambiguous(self):
        for index, claim in enumerate(("Do not authorize Example Inc.", "Publish the final draft.")):
            doc = self.upload(
                "Background material. " * 20 + "Do not authorize Example Inc. Publish the final draft.",
                f"terms{index}.txt",
            )
            rendered = _render_document_citations(f"{claim} [Evidence: {doc} | chunk=1]", self.state)
            self.assertIn(f"terms{index}.txt — chunk 1.", rendered)
            self.assertNotIn("«", rendered)

    def test_private_label_does_not_create_distinct_references_for_withheld_passages(self):
        item = self.upload(
            "Approve the first draft. " + "Background material. " * 20 + "Review the final draft.",
            "@internal.txt",
        )
        marker = f"[Evidence: {item} | chunk=1]"
        rendered = _render_document_citations(
            f"Approve the first draft. {marker}\nReview the final draft. {marker}", self.state,
        )
        self.assertEqual(rendered.count("[Source 1]"), 3)
        self.assertIn("[Source 1] chunk 1.", rendered)
        for forbidden in ("@internal", "[Source 2]", "«"):
            self.assertNotIn(forbidden, rendered)

    def test_long_chunk_must_not_quote_an_instruction_cut_before_its_condition(self):
        sentence = "Publish the report"
        padding = "A" * (UPLOAD_LAYER.document_chunk_chars - len(sentence) - 2)
        self.upload(padding + ". " + sentence + " only after approval.")
        first = next(i for i in self.state.knowledge_layer.items if i.structured_payload["chunk_index"] == 1)
        self.assertTrue(first.summary.endswith(sentence))
        rendered = _render_document_citations(
            f"{sentence}. [Evidence: {first.item_id} | chunk=1]", self.state,
        )
        self.assertIn("notes.txt — chunk 1.", rendered)
        self.assertNotIn("«", rendered)

    def test_distinct_passages_in_one_chunk_keep_their_own_reference(self):
        first = "The committee must approve the initial plan."
        second = "Do not distribute the final draft without consent."
        background = "Background material. " * 25
        # Punctuation alone cannot establish where a long paragraph may be
        # cut. Both claims must still resolve to their common locator.
        flat = self.upload(first + " " + background + second, "flat.txt")
        flat_marker = f"[Evidence: {flat} | chunk=1]"
        withheld = _render_document_citations(
            f"Approve the initial plan. {flat_marker}\n\nDistribute the final draft. {flat_marker}", self.state,
        )
        self.assertEqual(withheld.count("[Source 1]"), 3)
        self.assertIn("flat.txt — chunk 1.", withheld)
        self.assertNotIn("«", withheld)
        # Distinct complete paragraphs in the very same chunk stay quotable.
        doc = self.upload("\n\n".join((first, background, second)))
        marker = f"[Evidence: {doc} | chunk=1]"
        rendered = _render_document_citations(
            f"Approve the initial plan. {marker}\n\nDistribute the final draft. {marker}\n\n"
            f"Approve the initial plan. {marker}", self.state,
        )
        self.assertIn(f"[Source 1] notes.txt — chunk 1. «{first}»", rendered)
        self.assertIn(f"[Source 2] notes.txt — chunk 1. «{second}»", rendered)
        self.assertEqual(rendered.count("[Source 1]"), 3)
        self.assertEqual(rendered.count("[Source 2]"), 2)
        self.assertNotIn("Background material", rendered)

    def test_long_chunk_keeps_only_locator_when_no_passage_is_unambiguous_and_safe(self):
        prefix = "Background material. " * 20
        instruction = "Require a second review before publication."
        for reason, text, claim in (
            ("no anchor", instruction, "Other findings."),
            ("different sentence", instruction, "Require a second review. Other findings."),
            ("different line", instruction, "Require a second review\nOther findings."),
            ("ambiguous", instruction + "\n\nCancel a second review.", "A second review."),
            ("overlong", "Require a second review " + "with approval " * 20, "A second review."),
            ("credential elsewhere", "password=synthetic\n\n" + instruction, "A second review."),
        ):
            with self.subTest(reason=reason):
                doc = self.upload(prefix + "\n\n" + text, f"notes-{reason}.txt")
                rendered = _render_document_citations(
                    f"{claim} [Evidence: {doc} | chunk=1]", self.state,
                )
                self.assertIn("— chunk 1.", rendered)
                self.assertNotIn("«", rendered)
                self.assertNotIn("synthetic", rendered)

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
            "https://example.invalid/plan?sig=FakeSignature",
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

    def test_hard_cut_inside_a_word_is_not_a_safe_sentence_break(self):
        self.upload("A" * UPLOAD_LAYER.document_chunk_chars + "VisibleTail", "split.txt")
        second = next(i for i in self.state.knowledge_layer.items if i.structured_payload["chunk_index"] == 2)
        rendered = _render_document_citations(f"[Evidence: {second.item_id} | chunk=2]", self.state)
        self.assertIn("split.txt — chunk 2.", rendered)
        self.assertNotIn("VisibleTail", rendered)

    def test_safe_multichunk_quote_requires_complete_authorized_context(self):
        suffix = " Complete sentence. "
        self.upload("A" * (UPLOAD_LAYER.document_chunk_chars - len(suffix)) + suffix + "VisibleTail", "safe.txt")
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
