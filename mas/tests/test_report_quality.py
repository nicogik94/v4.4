"""Regression tests for deterministic report quality helpers."""
import json
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import report_quality  # noqa: E402
from report_quality import (  # noqa: E402
    CLIENT_BF_CONFIDENCE_CAVEAT,
    EVIDENCE_CATEGORY_COVERAGE_WARNING,
    PROVISIONAL_CLARIFICATION_CAVEAT,
    PROVISIONAL_CLARIFICATION_NEXT_ACTION,
    RISK_CLASSIFICATION_WARNING,
    SPARSE_CONFIDENCE_RULE,
    THRESHOLD_CONFLICT_UNKNOWN_WARNING,
    UNSUPPORTED_EVIDENCE_FILES_WARNING,
    assess_decision_memo_pilot_plan_quality,
    assess_risk_classification_gate,
    assess_report_quality_context,
    client_simplify_text,
    constraint_adherence_projection,
    constraint_adherence_warnings,
    evidence_accounting_projection,
    evidence_maturity_projection,
    guard_client_bf_confidence,
    normalize_export_text,
    suppress_client_raw_evidence_ids,
    threshold_consistency_warnings,
    threshold_section_classification,
)
from clarifications import (  # noqa: E402
    ClarificationAnswer,
    ClarificationCycle,
    ClarificationPriority,
    ClarificationQuestion,
    ClarificationStatus,
)
from state import (  # noqa: E402
    AuditOutput,
    ClassifyOutput,
    DecisionObjects,
    FileParseStatus,
    FileParseSummary,
    FMEAItem,
    GauntletOutput,
    GauntletResult,
    KnowledgeItem,
    KnowledgeLayerState,
    MonitorCanary,
    MonitorOutput,
    ProjectState,
    REPORT_MODE_DECISION_MEMO_PILOT_PLAN,
    Risk,
    STPAItem,
    StrategyAction,
    StrategyOutput,
    UploadedFileManifest,
)


FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"


def _question(question_id: str, priority=ClarificationPriority.CRITICAL, status=ClarificationStatus.OPEN):
    return ClarificationQuestion(
        question_id=question_id,
        text=f"Question {question_id}?",
        why_it_matters="It affects delivery readiness.",
        priority=priority,
        affected_phase="strategy",
        source_gap="test_gap",
        status=status,
    )


CONSTRAINED_STRATEGY_BRIEF = (
    "Limited capacity this month. Only one focused initiative plus one small experiment. "
    "No major engineering project this month. Budget is limited to one small experiment. "
    "Avoid broad growth spend until the cause is clearer."
)


def _constrained_strategy_state(project_id: str, generated_text: str) -> ProjectState:
    state = ProjectState(
        project_id=project_id,
        project_name="Constrained strategy",
        brief=CONSTRAINED_STRATEGY_BRIEF,
        report=generated_text,
    )
    state.strategy = StrategyOutput(
        executive_strategy=generated_text,
        strategies=[
            StrategyAction(
                priority="CRITICAL",
                action=generated_text,
                justification="Generated recommendation text under review.",
            )
        ],
        implementation_sequence=generated_text,
    )
    return state


def _cacofonico_fixture_state() -> ProjectState:
    fixture = json.loads((FIXTURE_DIR / "cacofonico_decision_memo_redacted.json").read_text(encoding="utf-8"))
    source = fixture["sources"][0]
    state = ProjectState(
        project_id=fixture["project_id"],
        project_name=fixture["project_name"],
        brief=fixture["brief"],
        output_language=fixture["output_language"],
        report_mode=fixture["report_mode"],
        report_output_language=fixture["output_language"],
        report_output_mode=fixture["report_mode"],
        report=fixture["report"],
    )
    state.knowledge_layer = KnowledgeLayerState(
        items=[
            KnowledgeItem(
                item_id=source["evidence_id"],
                evidence_id=source["evidence_id"],
                title=source["title"],
                source_ref=source["filename"],
                locator=source["locator"],
            )
        ]
    )
    state.monitor = MonitorOutput(
        canaries=[
            MonitorCanary(
                signal=fixture["visible_monitoring_rows"][0]["metric_signal"],
                direction="up",
                window=fixture["visible_monitoring_rows"][0]["cadence"],
                meaning=fixture["visible_monitoring_rows"][0]["decision_or_hypothesis"],
            )
        ]
    )
    return state


def _english_decision_memo_report(*, facts: str = "", why: str = "", thresholds: str = "") -> str:
    return f"""# Decision
Inference: Decide whether to run a bounded pilot before scale-up.

# Recommendation
Inference: Run a monitored pilot before making a broader commitment.

# Why this is recommended
{why or "Inference: The sequence keeps the decision reversible while evidence matures."}

# Operator-supplied facts
{facts or "Unknown / not supplied: Operator numeric facts were not supplied."}

# Hypotheses and proposed assumptions
Proposed operator assumption: The pilot can validate the main operating constraint.

# Unknowns / not supplied
Unknown / not supplied: Final budget approval is not supplied.

# Evidence maturity
Inference: Evidence maturity is partial and requires operator review.

# Next actions
Inference: Assign an owner and run the pilot review.

# Monitoring signals
Inference: Monitor pilot completion and review quality.

# Change-course thresholds
{thresholds or "Proposed operator threshold: Change course if the owner cannot review pilot evidence."}

# Appendix: Technical Analysis
Technical mechanics stay separated from the main memo.
"""


def _english_decision_memo_state(report: str) -> ProjectState:
    return ProjectState(
        project_id="decision-memo-qa",
        project_name="Decision memo QA",
        brief="Decide whether to run a pilot.",
        output_language="en",
        report_mode=REPORT_MODE_DECISION_MEMO_PILOT_PLAN,
        report_output_language="en",
        report_output_mode=REPORT_MODE_DECISION_MEMO_PILOT_PLAN,
        report=report,
    )


class TestReportQualityHelpers(unittest.TestCase):
    def test_decision_memo_quality_accepts_redacted_es_mx_fixture(self):
        state = _cacofonico_fixture_state()

        result = assess_decision_memo_pilot_plan_quality(state)

        self.assertTrue(result.checked)
        self.assertEqual(result.output_language, "es-MX")
        self.assertEqual(result.report_mode, "decision_memo_pilot_plan")
        self.assertEqual(result.findings, ())

    def test_decision_memo_quality_reports_required_advisory_findings(self):
        state = _cacofonico_fixture_state()
        state.report = state.report.replace("# Apéndice: Análisis técnico", "# Apéndice técnico")
        state.report += "\n# Recomendación\n"
        state.report = state.report.replace(
            "Afirmación respaldada por fuente: el resumen operativo redactado identifica restricciones de capacidad",
            "Afirmación respaldada por fuente: el resumen operativo redactado confirma 73% de probabilidad",
        )
        state.report = state.report.replace(" Resumen operativo redactado [Evidence: ev-pilot-summary | chunk=2]", "")

        result = assess_decision_memo_pilot_plan_quality(state)
        rule_names = {finding.rule_name for finding in result.findings}

        self.assertIn("required_memo_section_missing", rule_names)
        self.assertIn("appendix_missing_or_unseparated", rule_names)
        self.assertIn("duplicate_heading", rule_names)
        self.assertIn("empty_heading", rule_names)
        self.assertIn("unsupported_numeric_claim", rule_names)
        self.assertIn("source_supported_without_concrete_locator", rule_names)

    def test_decision_memo_numeric_qa_allows_ordinary_roadmap_dates(self):
        state = _english_decision_memo_state(
            _english_decision_memo_report(
                why=(
                    "Inference: Roadmap checkpoints are 2026-07-07 and 2026-07-07T075847Z.\n"
                    "Inference: Days 1 to 7 are setup, Days 31 to 60 are review, then a 90-day pilot.\n"
                    "Inference: Review 7, 30, 60, and 90 days as ordinary roadmap timing."
                )
            )
        )

        result = assess_decision_memo_pilot_plan_quality(state)
        rule_names = {finding.rule_name for finding in result.findings}

        self.assertTrue(result.checked)
        self.assertNotIn("unsupported_numeric_claim", rule_names)

    def test_decision_memo_numeric_qa_still_flags_unsupported_precision(self):
        state = _english_decision_memo_state(
            _english_decision_memo_report(
                why=(
                    "Inference: P=60% confirms the option.\n"
                    "Inference: rho = 0.72 and RPN 168 are acceptable.\n"
                    "Inference: BF > 10 and H_norm < 0.15 prove readiness.\n"
                    "Inference: MXN $15K is the expected price."
                )
            )
        )

        result = assess_decision_memo_pilot_plan_quality(state)
        rule_names = {finding.rule_name for finding in result.findings}

        self.assertIn("unsupported_numeric_claim", rule_names)

    def test_decision_memo_numeric_qa_allows_operator_supplied_numbers_only_when_labeled(self):
        operator_state = _english_decision_memo_state(
            _english_decision_memo_report(
                facts=(
                    "Operator-supplied fact: The pilot window is 90 days.\n"
                    "Operator-supplied fact: The operator listed 25 contacts."
                )
            )
        )
        unsupported_state = _english_decision_memo_state(
            _english_decision_memo_report(
                why="Inference: P=25% supports scaling."
            )
        )

        operator_result = assess_decision_memo_pilot_plan_quality(operator_state)
        unsupported_result = assess_decision_memo_pilot_plan_quality(unsupported_state)

        self.assertNotIn(
            "unsupported_numeric_claim",
            {finding.rule_name for finding in operator_result.findings},
        )
        self.assertIn(
            "unsupported_numeric_claim",
            {finding.rule_name for finding in unsupported_result.findings},
        )

    def test_decision_memo_flags_payback_claim_without_calculation_result(self):
        state = _english_decision_memo_state(
            _english_decision_memo_report(
                why="Inference: The automation reaches payback in 8 months."
            )
        )

        result = assess_decision_memo_pilot_plan_quality(state)
        rule_names = {finding.rule_name for finding in result.findings}

        self.assertTrue(result.checked)
        self.assertIn("derived_financial_claim_without_calculation_result", rule_names)

    def test_decision_memo_flags_break_even_and_recovery_period_claims(self):
        for claim in (
            "Inference: Break-even arrives at month 14.",
            "Inference: The breakeven point is 14 months out.",
            "Inference: The recovery period is 9 months.",
        ):
            with self.subTest(claim=claim):
                state = _english_decision_memo_state(
                    _english_decision_memo_report(why=claim)
                )

                result = assess_decision_memo_pilot_plan_quality(state)
                rule_names = {finding.rule_name for finding in result.findings}

                self.assertIn("derived_financial_claim_without_calculation_result", rule_names)

    def test_decision_memo_operator_fact_label_does_not_excuse_a_derived_period(self):
        # The operator supplies inputs; the calculation produces the period.
        # Labelling a derived number as operator-supplied is the fabrication
        # this rule exists to catch, so the label must not exempt it.
        state = _english_decision_memo_state(
            _english_decision_memo_report(
                facts="Operator-supplied fact: Payback period is 8 months."
            )
        )

        result = assess_decision_memo_pilot_plan_quality(state)
        rule_names = {finding.rule_name for finding in result.findings}

        self.assertIn("derived_financial_claim_without_calculation_result", rule_names)

    def test_decision_memo_self_asserted_calculation_citation_does_not_exempt(self):
        # Nothing here can resolve the identifier, so an invented citation would
        # otherwise buy silence exactly like a real one.
        for citation in (
            "(calculation_result: fake-1)",
            "(calculation_result: 3f9a1c22-9c1e-4f0b-8a77-0d2f1c5b6e41)",
            "per calculation result roi-2026-04",
            "A calculation result is pending",
        ):
            with self.subTest(citation=citation):
                state = _english_decision_memo_state(
                    _english_decision_memo_report(
                        why=f"Inference: Payback is 8 months {citation}."
                    )
                )

                result = assess_decision_memo_pilot_plan_quality(state)
                rule_names = {finding.rule_name for finding in result.findings}

                self.assertIn(
                    "derived_financial_claim_without_calculation_result", rule_names
                )

    def test_decision_memo_requires_a_period_value_beside_the_financial_term(self):
        for claim in (
            "Inference: Payback is 6.4 months.",
            "Inference: A 12-month payback is expected.",
            "Inference: Break-even occurs in 8 months.",
            "Inference: Break-even arrives at month 14.",
            "Inference: The recovery period is 9 months.",
        ):
            with self.subTest(claim=claim):
                state = _english_decision_memo_state(
                    _english_decision_memo_report(why=claim)
                )

                result = assess_decision_memo_pilot_plan_quality(state)
                rule_names = {finding.rule_name for finding in result.findings}

                self.assertIn("derived_financial_claim_without_calculation_result", rule_names)

    def test_decision_memo_binds_periods_through_markdown_delimiters(self):
        # Emphasis and table pipes are formatting, not content, and a decision
        # memo routinely writes claims this way.
        for claim in (
            "**Payback:** 8 months",
            "*Break-even* is 8 months",
            "| Payback | 8 months |",
            "| Recovery period | 9 months |",
            "**Payback** is 6.4 months",
        ):
            with self.subTest(claim=claim):
                state = _english_decision_memo_state(
                    _english_decision_memo_report(why=claim)
                )

                result = assess_decision_memo_pilot_plan_quality(state)
                rule_names = {finding.rule_name for finding in result.findings}

                self.assertIn("derived_financial_claim_without_calculation_result", rule_names)

    def test_decision_memo_markdown_delimiters_do_not_bridge_content_words(self):
        # Admitting delimiters must not turn an unrelated duration into a claim.
        for line in (
            "| Payback | analysis | 2 weeks |",
            "**Payback analysis** takes 2 weeks",
        ):
            with self.subTest(line=line):
                state = _english_decision_memo_state(
                    _english_decision_memo_report(why=line)
                )

                result = assess_decision_memo_pilot_plan_quality(state)
                rule_names = {finding.rule_name for finding in result.findings}

                self.assertNotIn(
                    "derived_financial_claim_without_calculation_result", rule_names
                )

    def test_decision_memo_ignores_digits_that_state_no_period(self):
        for line in (
            "Inference: Survey 20 customers about payback.",
            "Inference: Recovery-period analysis requires 3 inputs.",
            "Inference: Recovery-period analysis requires 3 inputs and 2 weeks of work.",
            "Inference: Break-even analysis needs 6 data sources.",
            "Inference: Payback analysis takes 2 weeks.",
            "Inference: Break-even modeling takes 3 days.",
            "Inference: The payback review is scheduled for 2 weeks from now.",
        ):
            with self.subTest(line=line):
                state = _english_decision_memo_state(
                    _english_decision_memo_report(why=line)
                )

                result = assess_decision_memo_pilot_plan_quality(state)
                rule_names = {finding.rule_name for finding in result.findings}

                self.assertTrue(result.checked)
                self.assertNotIn(
                    "derived_financial_claim_without_calculation_result", rule_names
                )

    def test_decision_memo_spanish_period_forms_match_and_bare_counts_do_not(self):
        flagged = _cacofonico_fixture_state()
        flagged.report = flagged.report.replace(
            "# Siguientes acciones",
            "# Siguientes acciones\nInferencia: el punto de equilibrio llega en 14 meses.",
        )
        ignored = _cacofonico_fixture_state()
        ignored.report = ignored.report.replace(
            "# Siguientes acciones",
            "# Siguientes acciones\nInferencia: el análisis del periodo de recuperación requiere 3 insumos.",
        )

        flagged_rules = {
            finding.rule_name
            for finding in assess_decision_memo_pilot_plan_quality(flagged).findings
        }
        ignored_rules = {
            finding.rule_name
            for finding in assess_decision_memo_pilot_plan_quality(ignored).findings
        }

        self.assertIn("derived_financial_claim_without_calculation_result", flagged_rules)
        self.assertNotIn("derived_financial_claim_without_calculation_result", ignored_rules)

    def test_decision_memo_threshold_exemption_is_scoped_to_its_own_clause(self):
        # A label governs the clause it heads. These are the common ways a memo
        # puts a labelled threshold and a separate claim on one line.
        for separator, thresholds in (
            ("semicolon", "Proposed operator threshold: stop above 12 months; current payback is 8 months."),
            ("comma", "Proposed operator threshold: stop above 12 months, current payback is 8 months."),
            ("em dash", "Proposed operator threshold: stop above 12 months — current payback is 8 months."),
            (
                "table cells",
                "| Proposed operator threshold | stop above 12 months | current payback is 8 months |",
            ),
        ):
            with self.subTest(separator=separator):
                state = _english_decision_memo_state(
                    _english_decision_memo_report(thresholds=thresholds)
                )

                result = assess_decision_memo_pilot_plan_quality(state)
                findings = [
                    finding
                    for finding in result.findings
                    if finding.rule_name
                    == "derived_financial_claim_without_calculation_result"
                ]

                self.assertTrue(findings)
                self.assertIn("current payback is 8 months", findings[0].excerpt)

    def test_decision_memo_clause_split_preserves_digit_internal_separators(self):
        # A decimal comma (es-MX) or a thousands separator is not a clause
        # boundary. Splitting one severs the claim from its value, and the
        # exemption fallback then swallows a finding detection had already made.
        line = (
            "Umbral propuesto por el operador: detener arriba de 12 meses; "
            "el período de recuperación es de 6,4 meses"
        )

        clauses = report_quality._decision_memo_claim_clauses(line)
        findings: list = []
        report_quality._decision_memo_check_derived_financial_claims(
            findings, line, "es-MX"
        )

        self.assertIn("el período de recuperación es de 6,4 meses", clauses)
        self.assertTrue(findings)
        self.assertIn("6,4 meses", findings[0].excerpt)

    def test_system_threshold_label_exempts_only_its_own_claim(self):
        for language, label, threshold, claim in (
            ("en", "System-proposed threshold, pending validation",
             "payback is 12 months", "current payback is 8 months"),
            ("es-MX", "Umbral propuesto por el sistema, pendiente de validación",
             "el período de recuperación es de 12 meses", "el período de recuperación es de 8 meses"),
        ):
            with self.subTest(language=language):
                line = f"{label}: {threshold}"
                findings = []
                report_quality._decision_memo_check_unsupported_numeric_claims(findings, line, set(), language)
                report_quality._decision_memo_check_derived_financial_claims(findings, line, language)
                self.assertEqual(findings, [])
                report_quality._decision_memo_check_derived_financial_claims(
                    findings, f"{line}, {claim}.", language
                )
                self.assertEqual(len(findings), 1)
                self.assertIn(claim, findings[0].excerpt)

    def test_threshold_does_not_exempt_a_nearby_unsupported_probability(self):
        marker = "[Evidence: metric | sheet=Q3;row=1-3]"
        for language, label, claim in (
            ("en", report_quality.SYSTEM_THRESHOLD_LABEL_EN, "Probability is 90%"),
            ("es-MX", report_quality.SYSTEM_THRESHOLD_LABEL_ES, "La probabilidad es 90%"),
            ("es-MX", report_quality.SYSTEM_THRESHOLD_LABEL_ES, "La conversión fue del 73%"),
        ):
            threshold = f"{label}: 0.25"
            for line in (f"{claim}; {threshold}", f"{threshold}, {claim}", f"{threshold}. {claim}"):
                with self.subTest(line=line):
                    findings = []
                    report_quality._decision_memo_check_unsupported_numeric_claims(findings, line, set(), language)
                    self.assertEqual([f.excerpt for f in findings], [claim])
            findings = []
            report_quality._decision_memo_check_unsupported_numeric_claims(
                findings, f"{threshold}, {claim} {marker}", {marker}, language,
            )
            self.assertEqual(findings, [])

    def test_conjunction_separates_observed_figures_from_a_proposed_threshold(self):
        marker = "[Evidence: metric | sheet=Research and Design;row=1-3]"
        for language, label, join, fact, claim in (
            ("es-MX", report_quality.SYSTEM_THRESHOLD_LABEL_ES, "y",
             "Hecho proporcionado por el operador", "la conversión fue del 73%"),
            ("en", report_quality.SYSTEM_THRESHOLD_LABEL_EN, "and",
             "Operator-supplied fact", "conversion was 73%"),
            ("es-MX", "Umbral propuesto por el operador", "pero",
             "Hecho proporcionado por el operador", "la conversión fue del 73,5%"),
            ("en", "Proposed operator threshold", "while",
             "Operator-supplied fact", "conversion was 73.5%"),
        ):
            threshold = f"{label}: 20%"
            for line in (f"{threshold} {join} {claim}", f"{claim} {join} {threshold}"):
                with self.subTest(line=line):
                    findings = []
                    report_quality._decision_memo_check_unsupported_numeric_claims(findings, line, set(), language)
                    self.assertEqual([f.excerpt for f in findings], [claim])
            for supported in (f"{fact}: {claim}", f"{claim} {marker}"):
                line = f"{threshold} {join} {supported}"
                with self.subTest(line=line):
                    findings = []
                    report_quality._decision_memo_check_unsupported_numeric_claims(findings, line, {marker}, language)
                    self.assertEqual(findings, [])

    def test_conjunction_preserves_ranges_lists_and_shared_support(self):
        for language, line in (
            ("es-MX", f"{report_quality.SYSTEM_THRESHOLD_LABEL_ES}: entre 10,5% y 20,5%"),
            ("es-MX", f"{report_quality.SYSTEM_THRESHOLD_LABEL_ES}: entre el 10% y el 20%"),
            ("en", f"{report_quality.SYSTEM_THRESHOLD_LABEL_EN}: between -20% and -10%"),
            ("en", f"{report_quality.SYSTEM_THRESHOLD_LABEL_EN}: between $1,200 and $2,400"),
            ("es-MX", "Umbral propuesto por el operador: más de 10% y menos de 20%"),
            ("en", "Proposed operator threshold: at least 20% and at most 30%"),
            ("en", "Proposed operator threshold: conversion and retention above 20%"),
            ("en", "Proposed operator threshold: 20% for A and 30% for B"),
            ("en", "Proposed operator threshold: 20% and Operator-supplied fact: conversion 73% and retention 50%"),
        ):
            with self.subTest(line=line):
                findings = []
                report_quality._decision_memo_check_unsupported_numeric_claims(findings, line, set(), language)
                self.assertEqual(findings, [])

    def test_joined_derived_period_is_not_covered_by_the_threshold(self):
        for language, line, claim in (
            ("es-MX", "Umbral propuesto por el operador: 20% y ", "el período de recuperación es de 6,4 meses"),
            ("en", "Proposed operator threshold: 20% but ", "current payback is 8 months"),
        ):
            with self.subTest(claim=claim):
                findings = []
                report_quality._decision_memo_check_derived_financial_claims(findings, line + claim, language)
                self.assertEqual([f.excerpt for f in findings], [claim])

    def test_decision_memo_threshold_label_still_exempts_its_own_period(self):
        state = _english_decision_memo_state(
            _english_decision_memo_report(
                thresholds="Proposed operator threshold: payback is 12 months."
            )
        )

        result = assess_decision_memo_pilot_plan_quality(state)
        rule_names = {finding.rule_name for finding in result.findings}

        self.assertNotIn("derived_financial_claim_without_calculation_result", rule_names)

    def test_decision_memo_leading_schedule_duration_is_not_a_derived_period(self):
        for line in (
            "Inference: In 8 months, payback analysis begins.",
            "Inference: In 8 months payback analysis begins.",
            "Inference: Within 6 months, the payback review starts.",
        ):
            with self.subTest(line=line):
                state = _english_decision_memo_state(
                    _english_decision_memo_report(why=line)
                )

                result = assess_decision_memo_pilot_plan_quality(state)
                rule_names = {finding.rule_name for finding in result.findings}

                self.assertNotIn(
                    "derived_financial_claim_without_calculation_result", rule_names
                )

    def test_decision_memo_leading_duration_still_binds_when_adjectival(self):
        for claim in (
            "Inference: A 12-month payback is expected.",
            "Inference: | 8 months | Payback |",
        ):
            with self.subTest(claim=claim):
                state = _english_decision_memo_state(
                    _english_decision_memo_report(why=claim)
                )

                result = assess_decision_memo_pilot_plan_quality(state)
                rule_names = {finding.rule_name for finding in result.findings}

                self.assertIn("derived_financial_claim_without_calculation_result", rule_names)

    def test_decision_memo_allows_proposed_payback_threshold_and_unquantified_mention(self):
        state = _english_decision_memo_state(
            _english_decision_memo_report(
                why="Inference: The pilot should measure payback before scale-up.",
                thresholds=(
                    "Proposed operator threshold: Change course if payback exceeds 12 months."
                ),
            )
        )

        result = assess_decision_memo_pilot_plan_quality(state)
        rule_names = {finding.rule_name for finding in result.findings}

        self.assertTrue(result.checked)
        self.assertNotIn("derived_financial_claim_without_calculation_result", rule_names)

    def test_decision_memo_flags_spanish_recovery_period_claim(self):
        state = _cacofonico_fixture_state()
        state.report = state.report.replace(
            "# Siguientes acciones",
            "# Siguientes acciones\nInferencia: el periodo de recuperación es de 8 meses.",
        )

        result = assess_decision_memo_pilot_plan_quality(state)
        rule_names = {finding.rule_name for finding in result.findings}

        self.assertIn("derived_financial_claim_without_calculation_result", rule_names)

    def test_generic_growth_ignores_generated_seo_terms_for_domain(self):
        state = ProjectState(
            project_id="growth-generated-seo",
            project_name="Growth performance",
            brief="Improve growth performance across revenue operations, retention, and pipeline.",
            data="No direct evidence yet.",
        )
        state.report = "Generated report mentions Search Console, GA4, crawl, CMS, and editorial evidence."
        state.strategy = StrategyOutput(
            executive_strategy="Generated phase text says use SEO Lead and Web/CMS Owner."
        )

        quality = assess_report_quality_context(state)

        self.assertEqual(quality.decision_domain, "growth")
        self.assertIn("Growth Lead", quality.owner_roles)
        self.assertIn("cohort retention", quality.evidence_categories)
        forbidden = {"Search Console", "GA4", "CMS/schema capability"}
        self.assertTrue(forbidden.isdisjoint(set(quality.evidence_categories)))
        self.assertNotIn("Web/CMS Owner", quality.owner_roles)

    def test_seo_operator_input_enables_seo_evidence_categories(self):
        state = ProjectState(
            project_id="seo-growth",
            project_name="SEO growth",
            brief="Improve website traffic with SEO content, Search Console, GA4, crawl, and CMS review.",
        )

        quality = assess_report_quality_context(state)

        self.assertEqual(quality.decision_domain, "seo_content_editorial")
        self.assertIn("Search Console", quality.evidence_categories)
        self.assertIn("GA4", quality.evidence_categories)
        self.assertIn("Web/CMS Owner", quality.owner_roles)

    def test_productization_excludes_cms_without_operator_cms_context(self):
        state = ProjectState(
            project_id="productization-no-cms",
            project_name="Productization direction",
            brief="Choose the productization direction for template abstraction, ROI engine, and pilot users.",
        )

        quality = assess_report_quality_context(state)

        self.assertEqual(quality.decision_domain, "productization")
        self.assertIn("template schema / field registry validation", quality.evidence_categories)
        self.assertNotIn("CMS/schema capability", quality.evidence_categories)

    def test_sparse_confidence_rule_is_available(self):
        self.assertIn("Moderate confidence in the need for Sprint 0 evidence collection", SPARSE_CONFIDENCE_RULE)
        self.assertIn("low confidence in any specific root cause", SPARSE_CONFIDENCE_RULE)
        self.assertNotIn("High confidence only that evidence collection is required", SPARSE_CONFIDENCE_RULE)

    def test_constraint_warning_for_parallel_critical_tracks(self):
        state = _constrained_strategy_state(
            "constraint-parallel-tracks",
            "Recommended path: execute three parallel critical-priority tracks this month.",
        )

        warnings = constraint_adherence_warnings(state)
        projection = constraint_adherence_projection(state)

        self.assertTrue(projection.warning_applies)
        self.assertTrue(warnings)
        self.assertIn("limited capacity", warnings[0])
        self.assertIn("multiple parallel critical tracks", warnings[0])

    def test_constraint_warning_for_major_engineering_contradiction(self):
        state = _constrained_strategy_state(
            "constraint-major-engineering",
            "Recommended path: launch a major engineering project this month.",
        )

        warnings = constraint_adherence_warnings(state)

        self.assertTrue(warnings)
        self.assertIn("major engineering", warnings[0])
        self.assertIn("no-major-engineering", warnings[0])

    def test_constraint_warning_for_broad_paid_acquisition_spend(self):
        state = _constrained_strategy_state(
            "constraint-paid-acquisition",
            "Recommended path: increase paid acquisition spend and scale growth spend immediately.",
        )

        warnings = constraint_adherence_warnings(state)

        self.assertTrue(warnings)
        self.assertIn("growth spend", warnings[0])
        self.assertIn("spend constraint", warnings[0])

    def test_constraint_warning_for_affirmative_paid_campaign_or_scale_recommendation(self):
        for generated_text in (
            "Recommended path: Launch new paid campaigns this month.",
            "Recommended path: Scale paid acquisition before diagnosis.",
            "Recommended path: Expand broad growth spend.",
        ):
            with self.subTest(generated_text=generated_text):
                state = _constrained_strategy_state("constraint-paid-campaign-scale", generated_text)

                warnings = constraint_adherence_warnings(state)

                self.assertTrue(warnings)
                self.assertIn("growth spend", warnings[0])
                self.assertIn("spend constraint", warnings[0])

    def test_constraint_warning_absent_for_compliant_constrained_plan(self):
        state = _constrained_strategy_state(
            "constraint-compliant",
            (
                "Recommended path: run one focused retention initiative and one small onboarding "
                "experiment. Defer major engineering work and broad growth spend until the cause is clearer."
            ),
        )

        self.assertEqual(constraint_adherence_warnings(state), [])

    def test_constraint_warning_absent_for_negated_forbidden_actions(self):
        state = _constrained_strategy_state(
            "constraint-negated",
            (
                "Do not run three critical tracks in parallel. Defer the major engineering project. "
                "Avoid increased paid acquisition spend this month."
            ),
        )

        self.assertEqual(constraint_adherence_warnings(state), [])

    def test_constraint_warning_absent_for_paused_deferred_blocked_do_not_do_items(self):
        state = _constrained_strategy_state(
            "constraint-paused-do-not-do",
            (
                "Recommended path: run one focused retention initiative and one small onboarding experiment.\n"
                "What not to do this month: no major engineering work; no broad growth spend; "
                "do not increase paid acquisition spend; do not launch a full onboarding redesign.\n"
                "All growth spend and major engineering are paused until the cause is clearer.\n"
                "Deferred / blocked / do not do: broad paid acquisition spend remains out of scope."
            ),
        )

        projection = constraint_adherence_projection(state)

        self.assertFalse(projection.warning_applies)
        self.assertEqual(projection.contradiction_signals, ())
        self.assertEqual(constraint_adherence_warnings(state), [])

    def test_constraint_warning_absent_for_smoke_style_paid_spend_safe_contexts(self):
        state = _constrained_strategy_state(
            "constraint-smoke-paid-spend-safe",
            (
                "Recommended path: run one focused retention initiative and one small onboarding experiment.\n"
                "All growth spend and major engineering are paused pending measurement clarity.\n"
                "What not to do this month: Increase paid acquisition spend.\n"
                "Do not increase paid acquisition spend.\n"
                "Freeze paid acquisition budgets at current levels for 30 days; do not launch new paid campaigns.\n"
                "If rate drops below 10%, consider pausing all paid acquisition spend.\n"
                "Paid acquisition mix continues shifting during the sprint, worsening the cohort being measured.\n"
                "Risk if paid spend increases: the measured cohort becomes harder to interpret.\n"
                "If paid spend increased and H1 is confirmed, continue diagnosis before any scale-up."
            ),
        )

        projection = constraint_adherence_projection(state)

        self.assertFalse(projection.warning_applies)
        self.assertEqual(projection.contradiction_signals, ())
        self.assertEqual(constraint_adherence_warnings(state), [])

    def test_constraint_warning_absent_for_persisted_paid_spend_table_safe_contexts(self):
        state = _constrained_strategy_state(
            "constraint-persisted-paid-spend-safe",
            (
                "Recommended path: run one focused initiative and one small experiment.\n"
                "Increase paid acquisition spend | More trials in pipeline | Compounds lead-quality problem "
                "if paid mix is already degrading conversion; wastes budget | Only if organic channels are "
                "saturated and lead quality from paid is confirmed healthy | **Do not do this month** |\n"
                "| Acting on wrong hypothesis before root cause is confirmed | Wastes limited capacity; may "
                "worsen conversion if, for example, paid spend increases but lead quality is the problem | "
                "Focused initiative produces data showing a different primary cause than assumed | Gate all "
                "implementation decisions on Sprint 0 findings; enforce stop condition | Executive Sponsor |\n"
                "Operator hard constraint: 'Do not recommend broad growth spend until the cause is clearer.'"
            ),
        )

        projection = constraint_adherence_projection(state)

        self.assertFalse(projection.warning_applies)
        self.assertEqual(projection.contradiction_signals, ())
        self.assertEqual(constraint_adherence_warnings(state), [])

    def test_constraint_adherence_helper_does_not_mutate_state(self):
        state = _constrained_strategy_state(
            "constraint-no-mutation",
            "Recommended path: execute three parallel critical tracks.",
        )
        before = state.model_dump(mode="json")

        constraint_adherence_projection(state)
        constraint_adherence_warnings(state)

        self.assertEqual(state.model_dump(mode="json"), before)

    def test_risk_classification_gate_warns_for_minimal_with_structured_high_or_critical_risks(self):
        state = ProjectState(project_id="risk-gate-high", project_name="Risk gate")
        state.risk_classification = "minimal_risk"
        state.decision_objects = DecisionObjects(
            risks=[
                Risk(
                    risk_id="risk-critical",
                    title="Legal exposure",
                    summary="Launch may trigger compliance review.",
                    severity="critical",
                    source_phase="audit",
                )
            ]
        )
        state.audit = AuditOutput(
            fmea=[FMEAItem(component="Billing", failure_mode="Chargeback exposure", rpn=140)],
            stpa=[STPAItem(control_action="Launch automation", hazard="Unsafe escalation")],
        )
        state.gauntlet = GauntletOutput(
            results=[GauntletResult(id="H1", risk_rank=1, crux="Escalation path may fail.")]
        )

        assessment = assess_risk_classification_gate(state)

        self.assertTrue(assessment.warning_applies)
        self.assertEqual(assessment.warning_text, RISK_CLASSIFICATION_WARNING)
        self.assertEqual(assessment.highest_generated_risk_severity, "critical")
        self.assertEqual(assessment.high_or_critical_risk_count, 4)
        self.assertIn("decision_objects.audit", assessment.source_counts)
        self.assertIn("audit.fmea", assessment.source_counts)
        self.assertIn("audit.stpa", assessment.source_counts)
        self.assertIn("gauntlet", assessment.source_counts)
        self.assertIn("Legal exposure", str(assessment.diagnostics))

    def test_risk_classification_gate_ignores_low_and_medium_generated_risks(self):
        state = ProjectState(project_id="risk-gate-medium", project_name="Risk gate")
        state.risk_classification = "minimal_risk"
        state.audit = AuditOutput(
            fmea=[
                FMEAItem(component="Ops", failure_mode="Minor handoff delay", rpn=59),
                FMEAItem(component="Metrics", failure_mode="Partial lag", rpn=119),
            ],
        )
        state.gauntlet = GauntletOutput(
            results=[GauntletResult(id="H2", risk_rank=2, crux="Medium ranked uncertainty.")]
        )

        assessment = assess_risk_classification_gate(state)

        self.assertFalse(assessment.warning_applies)
        self.assertEqual(assessment.warning_text, "")
        self.assertEqual(assessment.highest_generated_risk_severity, "medium")
        self.assertEqual(assessment.high_or_critical_risk_count, 0)

    def test_risk_classification_gate_does_not_warn_for_non_low_classifications(self):
        for classification in ("limited_risk", "high_risk", "prohibited"):
            with self.subTest(classification=classification):
                state = ProjectState(project_id=f"risk-gate-{classification}", project_name="Risk gate")
                state.risk_classification = classification
                state.audit = AuditOutput(
                    fmea=[FMEAItem(component="Launch", failure_mode="Regulatory escalation", rpn=240)]
                )

                assessment = assess_risk_classification_gate(state)

                self.assertFalse(assessment.warning_applies)
                self.assertEqual(assessment.highest_generated_risk_severity, "critical")
                self.assertEqual(assessment.high_or_critical_risk_count, 1)

    def test_risk_classification_gate_treats_low_aliases_as_minimal(self):
        for classification in ("low", "low_risk"):
            with self.subTest(classification=classification):
                state = ProjectState(project_id=f"risk-gate-{classification}", project_name="Risk gate")
                state.risk_classification = classification
                state.audit = AuditOutput(
                    fmea=[FMEAItem(component="Launch", failure_mode="Severe rollback risk", rpn=120)]
                )

                assessment = assess_risk_classification_gate(state)

                self.assertTrue(assessment.warning_applies)
                self.assertEqual(assessment.normalized_classification, classification)

    def test_risk_classification_gate_ignores_report_keyword_matches(self):
        state = ProjectState(project_id="risk-gate-keywords", project_name="Risk gate")
        state.risk_classification = "minimal_risk"
        state.report = "This prose says high risk, critical risk, circuit breaker, legal, and escalate."

        assessment = assess_risk_classification_gate(state)

        self.assertFalse(assessment.warning_applies)
        self.assertEqual(assessment.high_or_critical_risk_count, 0)
        self.assertEqual(assessment.highest_generated_risk_severity, "")

    def test_risk_classification_gate_does_not_mutate_selected_classification(self):
        state = ProjectState(project_id="risk-gate-readonly", project_name="Risk gate")
        state.risk_classification = " low_risk "
        state.audit = AuditOutput(
            fmea=[FMEAItem(component="Launch", failure_mode="High severity issue", rpn=120)]
        )
        before = state.risk_classification

        assessment = assess_risk_classification_gate(state)

        self.assertTrue(assessment.warning_applies)
        self.assertEqual(state.risk_classification, before)

    def test_client_simplification_covers_residual_jargon(self):
        text = (
            "H1 probability 70%; H2 failure probability 0.70; H3 has Jaccard index 0.42, "
            "Brier score 0.20, ECE 0.12, FMEA RPN 336, rho 0.45, correlation=0.44, "
            "BF=42, DQ=70, scenario_probability: 0.91, structural probability=0.73. "
            "The proposed planning gate is more than 15% activation."
        )

        simplified = client_simplify_text(text, sparse_evidence=True)

        for forbidden in (
            "H1",
            "H2",
            "H3",
            "Jaccard",
            "Brier score",
            "ECE",
            "FMEA",
            "RPN",
            "rho",
            "correlation=0.44",
            "BF=42",
            "DQ=70",
            "scenario_probability: 0.91",
            "structural probability=0.73",
        ):
            self.assertNotIn(forbidden, simplified)
        for expected in (
            "hypothesis 1",
            "hypothesis 2",
            "hypothesis 3",
            "schema overlap score",
            "forecast accuracy check",
            "calibration check",
            "risk priority score",
            "related-hypothesis risk",
            "structural prior",
            "high provisional failure risk",
            "proposed planning gate is more than 15% activation",
        ):
            self.assertIn(expected, simplified)
        self.assertNotIn("model-generated prior", simplified)
        self.assertNotIn("structured risk priority", simplified)

    def test_client_simplification_fixes_missing_space_artifacts(self):
        text = (
            "BF values changed; BF progress stalled; DQ baseline absent. "
            "internal confidence diagnosticinternal confidence diagnostic stalled. "
            "evidence quality diagnosticevidence quality diagnosticbaseline."
        )

        simplified = client_simplify_text(text, sparse_evidence=True)

        for forbidden in (
            "diagnosticvalues",
            "diagnosticprogress",
            "diagnosticstalled",
            "diagnosticbaseline",
            "diagnosticinternal",
        ):
            self.assertNotIn(forbidden, simplified)
        self.assertIn("structural confidence signal values", simplified)
        self.assertIn("structural confidence signal progress", simplified)
        self.assertIn("structural confidence signal stalled", simplified)
        self.assertIn("decision quality indicator baseline", simplified)
        self.assertNotIn("evidence quality signal", simplified)

    def test_normalize_export_text_client_cleans_artifacts_and_comparators(self):
        text = (
            "DQ greater than 70, BF greater than 10, r greater than 0.4, 2. 1, 0. 68, 70. 0. "
            "operator-confirmed threshold required prior probability; structured risk priority; "
            "model-generated prior; greater than greater than 70."
        )

        normalized = normalize_export_text(text, audience="client")

        self.assertIn("DQ >70", normalized)
        self.assertIn("BF >10", normalized)
        self.assertIn("r >0.4", normalized)
        self.assertIn("2.1", normalized)
        self.assertIn("0.68", normalized)
        self.assertIn("70.0", normalized)
        self.assertIn("structural prior", normalized)
        self.assertIn("risk priority score", normalized)
        for forbidden in (
            "operator-confirmed threshold required",
            "model-generated prior",
            "structured risk priority",
            "greater than greater than",
            "2. 1",
            "0. 68",
        ):
            self.assertNotIn(forbidden, normalized)

    def test_normalize_export_text_operator_keeps_traceability_terms(self):
        text = (
            "model-generated prior; internal confidence diagnostic; evidence quality diagnostic; "
            "operator-confirmed threshold required prior probability; BF greater than 10."
        )

        normalized = normalize_export_text(text, audience="operator")

        self.assertIn("model-generated prior", normalized)
        self.assertIn("internal confidence diagnostic", normalized)
        self.assertIn("evidence quality diagnostic", normalized)
        self.assertIn("unconfirmed model-generated prior probability", normalized)
        self.assertIn("BF >10", normalized)

    def test_normalize_export_text_protects_urls_paths_code_and_json(self):
        text = (
            "See https://example.com/a. 1 and C:\\data\\2. 1\\file.txt\n"
            "```json\n{\"value\":\"2. 1\",\"rule\":\"DQ greater than 70\"}\n```\n"
            "{\"value\":\"0. 68\"}\n"
            "Outside value 0. 68 and DQ greater than 70."
        )

        normalized = normalize_export_text(text, audience="client")

        self.assertIn("https://example.com/a. 1", normalized)
        self.assertIn("C:\\data\\2. 1\\file.txt", normalized)
        self.assertIn("{\"value\":\"2. 1\",\"rule\":\"DQ greater than 70\"}", normalized)
        self.assertIn("{\"value\":\"0. 68\"}", normalized)
        self.assertIn("Outside value 0.68 and DQ >70", normalized)

    def test_evidence_maturity_sparse_projects_are_hypothesis_only(self):
        state = ProjectState(project_id="hypothesis-only", brief="Improve growth performance.")

        projection = evidence_maturity_projection(state)

        self.assertEqual(projection.maturity, "Hypothesis-only")
        self.assertEqual(projection.client_use_status, "Internal planning only")
        self.assertEqual(projection.validation_required, "Sprint 0 evidence pack")

    def test_uploaded_chunks_without_imported_evidence_are_partial_not_validated(self):
        state = ProjectState(
            project_id="partial-uploaded",
            brief="Improve growth performance with cohort retention evidence.",
            report="# Evidence Used\nUploaded notes support the direction [Evidence: ev1 | chunk=1].",
            knowledge_layer=KnowledgeLayerState(
                items=[
                    KnowledgeItem(
                        item_id="ev1",
                        evidence_id="ev1",
                        title="Uploaded note",
                        source_ref="upload:file-1:metrics.md#chunk=1",
                        structured_payload={"locator": "chunk=1"},
                    )
                ],
                uploaded_files=[
                    UploadedFileManifest(
                        file_id="file-1",
                        filename="metrics.md",
                        parse_summary=FileParseSummary(
                            status=FileParseStatus.COMPLETED,
                            knowledge_item_count=1,
                            chunk_count=1,
                        ),
                    )
                ],
            ),
        )

        projection = evidence_maturity_projection(state)
        accounting = evidence_accounting_projection(state)

        self.assertEqual(projection.maturity, "Partial evidence")
        self.assertEqual(accounting.citation_marker_count, 1)
        self.assertEqual(accounting.citation_markers_resolved_count, 1)
        self.assertTrue(accounting.citation_markers_resolved)
        self.assertEqual(accounting.concrete_source_locator_count, 1)
        self.assertTrue(accounting.concrete_source_locators_available)
        self.assertEqual(accounting.uploaded_file_count, 1)
        self.assertEqual(accounting.parsed_file_count, 1)
        self.assertEqual(accounting.imported_evidence_count, 0)
        self.assertFalse(accounting.imported_evidence_available)

    def test_explicit_missing_filename_triggers_file_level_warning(self):
        state = ProjectState(
            project_id="explicit-missing-file",
            brief="Expected evidence files: 02_cohort_retention_snapshot.json and metrics.md.",
            knowledge_layer=KnowledgeLayerState(
                uploaded_files=[
                    UploadedFileManifest(
                        file_id="file-1",
                        filename="metrics.md",
                        parse_summary=FileParseSummary(status=FileParseStatus.COMPLETED),
                    )
                ]
            ),
        )

        accounting = evidence_accounting_projection(state)

        self.assertEqual(accounting.rejected_or_unsupported_file_count, 1)
        self.assertIn("02_cohort_retention_snapshot.json", accounting.rejected_file_display_names)
        self.assertEqual(accounting.unsupported_or_missing_warning, UNSUPPORTED_EVIDENCE_FILES_WARNING)

    def test_generic_evidence_categories_do_not_trigger_file_level_warning(self):
        state = ProjectState(
            project_id="generic-category-gap",
            brief="Improve growth using cohort retention and channel performance evidence.",
            knowledge_layer=KnowledgeLayerState(
                uploaded_files=[
                    UploadedFileManifest(
                        file_id="file-1",
                        filename="metrics.md",
                        parse_summary=FileParseSummary(status=FileParseStatus.COMPLETED),
                    )
                ]
            ),
        )

        accounting = evidence_accounting_projection(state)

        self.assertEqual(accounting.rejected_or_unsupported_file_count, 0)
        self.assertEqual(accounting.unsupported_or_missing_warning, "")
        self.assertEqual(accounting.category_coverage_warning, EVIDENCE_CATEGORY_COVERAGE_WARNING)

    def test_no_generated_clarifications_do_not_trigger_provisional_warning(self):
        state = ProjectState(project_id="no-generated-clarifications", brief="Improve growth performance.")
        state.clarification_cycles = []
        state.clarification_answers = []

        quality = assess_report_quality_context(state)

        self.assertFalse(quality.provisional_report)
        self.assertFalse(quality.required_clarifications_open)

    def test_missing_clarification_state_does_not_trigger_provisional_warning(self):
        state = ProjectState(project_id="missing-clarifications", brief="Improve growth performance.")
        state.clarification_cycles = None
        state.clarification_answers = None

        quality = assess_report_quality_context(state)

        self.assertFalse(quality.provisional_report)
        self.assertFalse(quality.required_clarifications_open)

    def test_provisional_warning_tracks_open_required_clarifications(self):
        state = ProjectState(project_id="open-critical", brief="Improve growth performance.")
        state.clarification_cycles = [
            ClarificationCycle(project_id=state.project_id, cycle_id="c1", questions=[_question("critical")])
        ]

        quality = assess_report_quality_context(state)

        self.assertTrue(quality.provisional_report)
        self.assertEqual(quality.provisional_clarification_caveat, PROVISIONAL_CLARIFICATION_CAVEAT)
        self.assertEqual(quality.provisional_clarification_next_action, PROVISIONAL_CLARIFICATION_NEXT_ACTION)

    def test_low_value_answer_does_not_hide_open_critical_clarification(self):
        state = ProjectState(project_id="low-answer-critical-open", brief="Improve growth performance.")
        state.clarification_cycles = [
            ClarificationCycle(
                project_id=state.project_id,
                cycle_id="c1",
                questions=[
                    _question("low", priority=ClarificationPriority.LOW, status=ClarificationStatus.ANSWERED),
                    _question("critical", priority=ClarificationPriority.CRITICAL, status=ClarificationStatus.OPEN),
                ],
            )
        ]
        state.clarification_answers = [
            ClarificationAnswer(question_id="low", answer_id="a1", status=ClarificationStatus.ANSWERED)
        ]

        quality = assess_report_quality_context(state)

        self.assertTrue(quality.provisional_report)

    def test_resolved_required_clarifications_hide_provisional_warning(self):
        state = ProjectState(project_id="resolved-critical", brief="Improve growth performance.")
        state.clarification_cycles = [
            ClarificationCycle(
                project_id=state.project_id,
                cycle_id="c1",
                questions=[_question("critical", status=ClarificationStatus.ANSWERED)],
            )
        ]

        quality = assess_report_quality_context(state)

        self.assertFalse(quality.provisional_report)

    def test_open_high_severity_importance_and_required_clarifications_block(self):
        cases = [
            {"question_id": "high", "priority": "high", "status": "open"},
            {"question_id": "severity", "severity": "high", "status": "pending"},
            {"question_id": "importance", "importance": "critical", "status": "unanswered"},
            {"question_id": "required", "required": True},
            {"question_id": "is-required", "is_required": True, "status": "required"},
            {"question_id": "trimmed", "priority": " HIGH ", "status": " open "},
        ]
        for question in cases:
            with self.subTest(question=question):
                state = ProjectState(project_id=f"blocking-{question['question_id']}", brief="Improve growth performance.")
                state.clarification_cycles = [{"questions": [question]}]

                quality = assess_report_quality_context(state)

                self.assertTrue(quality.provisional_report)

    def test_optional_low_and_medium_clarifications_do_not_block(self):
        state = ProjectState(project_id="optional-clarifications", brief="Improve growth performance.")
        state.clarification_cycles = [
            {
                "questions": [
                    {"question_id": "low", "priority": "low", "status": "open"},
                    {"question_id": "medium", "priority": "medium", "status": "pending"},
                    {"question_id": "optional", "importance": "low", "required": "false", "status": "unanswered"},
                ]
            }
        ]

        quality = assess_report_quality_context(state)

        self.assertFalse(quality.provisional_report)

    def test_matching_answers_by_supported_ids_resolve_required_clarifications(self):
        cases = [
            ({"question_id": "q-question"}, [{"question_id": "q-question"}]),
            ({"id": "q-id", "required": True}, [{"id": "q-id"}]),
            ({"clarification_id": "q-clarification", "required": True}, [{"clarification_id": "q-clarification"}]),
            ({"question_id": "q-dict", "priority": "high"}, {"q-dict": "Growth Lead"}),
        ]
        for question_id_shape, answers in cases:
            with self.subTest(question=question_id_shape, answers=answers):
                question = {"priority": "critical", "status": None, **question_id_shape}
                state = ProjectState(project_id="answer-resolves", brief="Improve growth performance.")
                state.clarification_cycles = [{"questions": [question]}]
                state.clarification_answers = answers

                quality = assess_report_quality_context(state)

                self.assertFalse(quality.provisional_report)

    def test_explicit_resolution_fields_and_statuses_hide_provisional_warning(self):
        resolved_statuses = [
            "answered",
            "resolved",
            "unavailable",
            "superseded",
            "closed",
            "complete",
            "completed",
            "waived",
            "not_applicable",
            "n/a",
            " Completed ",
        ]
        questions = [
            {"question_id": "answered-bool", "priority": "critical", "answered": True},
            {"question_id": "resolved-bool", "priority": "critical", "resolved": "true", "answered": "false"},
            *[
                {"question_id": f"status-{index}", "priority": "critical", "status": status}
                for index, status in enumerate(resolved_statuses)
            ],
        ]
        for question in questions:
            with self.subTest(question=question):
                state = ProjectState(project_id="resolved-status", brief="Improve growth performance.")
                state.clarification_cycles = [{"questions": [question]}]

                quality = assess_report_quality_context(state)

                self.assertFalse(quality.provisional_report)

    def test_threshold_canonical_decision_gates_suppresses_generic_warning(self):
        state = ProjectState(
            project_id="canonical-thresholds",
            brief="Improve growth performance.",
            report="""# Decision Gates
| Gate | Proceed | Stop |
|---|---|---|
| Data quality | DQ >70 | DQ <50 |

# Monitoring Details
Stop canary if churn >15%.
""",
        )

        self.assertEqual(threshold_consistency_warnings(state), [])

    def test_threshold_subordinate_sparse_growth_controls_do_not_warn(self):
        state = ProjectState(
            project_id="sparse-subordinate-thresholds",
            brief="Improve growth performance across retention, churn, acquisition, and pipeline.",
            report="""# Monitoring Details
Stop canary if churn >15%.

# Roadmap
Escalate if DQ <50 by day 30.

# Key Risks
Top channel >70% and CAC worsening.
""",
        )

        self.assertEqual(threshold_consistency_warnings(state), [])

    def test_threshold_operator_controls_and_warning_signals_do_not_warn(self):
        state = ProjectState(
            project_id="sparse-operator-controls",
            brief="Improve growth performance across retention, churn, acquisition, and pipeline.",
            report="""# Operator Controls
Trip circuit breaker if CAC >20%.

# Early Warning Signal
Escalate if NRR <85%.
""",
        )

        self.assertEqual(threshold_consistency_warnings(state), [])

    def test_threshold_evidence_backed_subordinate_controls_do_not_warn(self):
        state = ProjectState(
            project_id="evidence-backed-subordinate-thresholds",
            brief="Improve growth performance across retention, churn, acquisition, and pipeline.",
            report="""# Decision Gates
| Gate | Proceed | Stop |
|---|---|---|
| Data quality | DQ >70 | DQ <50 |

# Monitoring Details
Stop canary if churn >15%.

# Governance fallback if leadership overrides the diagnostic hold
Require owner review if CAC >20%.

# Spend Gate Owner and Enforcement
Escalate if spend exceeds 10%.

# What the team may do during Sprint 0
Run channel checks if sample coverage >60%.

# Roadmap
Review if NRR <85%.

# Technical Appendix
Framework note: stop/change-course threshold is churn >15%.

# Convergence Gate Status
Gate status is pending until DQ >70.

# Framework References
Canary threshold example: activate review if CAC >20%.

# Report appendix
Monitoring threshold reference: escalate if NRR <85%.
""",
        )

        self.assertEqual(threshold_consistency_warnings(state), [])
        classifications = {
            item.section_name: item.classification
            for item in threshold_section_classification(state)
            if item.threshold_like
        }
        self.assertEqual(classifications["Decision Gates"], "primary")
        self.assertEqual(classifications["Technical Appendix"], "subordinate")
        self.assertEqual(classifications["Convergence Gate Status"], "subordinate")
        self.assertEqual(classifications["Framework References"], "subordinate")
        self.assertEqual(classifications["Report appendix"], "subordinate")

    def test_threshold_two_primary_sections_report_specific_conflict(self):
        state = ProjectState(
            project_id="threshold-specific",
            brief="Improve growth performance.",
            report="""# Decision Gates
Proceed if DQ >70.

# Alternative Thresholds
Proceed if DQ >50.
""",
        )

        warnings = threshold_consistency_warnings(state)

        self.assertTrue(any("Threshold conflict detected between: Decision Gates and Alternative Thresholds." == warning for warning in warnings))

    def test_threshold_ambiguous_duplicate_warns_source_unknown(self):
        state = ProjectState(
            project_id="threshold-unknown",
            brief="Improve growth performance.",
            report="Canary success more than 5/20 in one place and more than 15% elsewhere.",
        )

        self.assertIn(THRESHOLD_CONFLICT_UNKNOWN_WARNING, threshold_consistency_warnings(state))

    def test_decision_gates_and_second_primary_threshold_section_report_specific_conflict(self):
        state = ProjectState(
            project_id="threshold-second-primary",
            brief="Improve growth performance.",
            report="""# Decision Gates
Proceed if DQ >70.

# Convergence Gates
Proceed if DQ >55.
""",
        )

        self.assertIn(
            "Threshold conflict detected between: Decision Gates and Convergence Gates.",
            threshold_consistency_warnings(state),
        )

    def test_decision_gates_and_decision_criteria_report_specific_conflict(self):
        state = ProjectState(
            project_id="threshold-decision-criteria",
            brief="Improve growth performance.",
            report="""# Decision Gates
Proceed if DQ >70.

# Decision Criteria
Proceed if DQ >55.
""",
        )

        self.assertIn(
            "Threshold conflict detected between: Decision Gates and Decision Criteria.",
            threshold_consistency_warnings(state),
        )

    def test_guard_client_bf_confidence_softens_confirmed_causal_language(self):
        state = ProjectState(project_id="bf-low", brief="Improve growth performance.")
        state.classify = ClassifyOutput(bf=3.2)

        guarded = guard_client_bf_confidence(
            "The confirmed causal hypothesis is retention. Do not proceed until BF >10.",
            state,
        )

        self.assertIn(CLIENT_BF_CONFIDENCE_CAVEAT, guarded)
        self.assertIn("candidate causal hypothesis pending Sprint 0 validation", guarded)
        self.assertIn("Do not proceed until BF >10", guarded)
        self.assertNotIn("confirmed causal hypothesis", guarded.lower())

    def test_guard_client_bf_confidence_applies_to_hypothesis_only_even_with_high_bf(self):
        state = ProjectState(project_id="bf-high-hypothesis-only", brief="Improve growth performance.")
        state.classify = ClassifyOutput(bf=12.0)

        guarded = guard_client_bf_confidence(
            "# Summary\nBF=12.0 suggests the confirmed causal hypothesis is retention.\n\n"
            "## Decision Gates\nDo not proceed until BF >10.",
            state,
        )

        self.assertIn(CLIENT_BF_CONFIDENCE_CAVEAT, guarded)
        self.assertNotIn("BF=12.0", guarded)
        self.assertIn("Do not proceed until BF >10", guarded)
        self.assertNotIn("confirmed causal hypothesis", guarded.lower())

    def test_guard_client_bf_confidence_preserves_operator_trace_when_not_called(self):
        operator_trace = "Operator trace: BF 3.2 remains provisional; confirmed causal hypothesis wording came from raw strategy."

        self.assertIn("BF 3.2", operator_trace)
        self.assertIn("confirmed causal hypothesis", operator_trace)

    def test_normalize_export_text_cleans_remaining_placeholder_artifacts(self):
        text = (
            "less than provisional threshold of the expected signal; "
            "provisional threshold of the planned run time; "
            "provisional threshold of the provisional threshold; "
            "threshold of the expected signal after threshold of the planned run time"
        )

        normalized = normalize_export_text(text, audience="client")

        self.assertIn("below the pre-registered interim threshold", normalized)
        self.assertIn("halfway through the planned run time", normalized)
        self.assertIn("pre-registered interim threshold", normalized)
        self.assertIn("expected signal at the planned interim review", normalized)
        self.assertNotIn("provisional threshold of the expected signal", normalized)
        self.assertNotIn("provisional threshold of the planned run time", normalized)

    def test_normalize_export_text_cleans_new_placeholder_variants(self):
        text = (
            'less than provisional threshold "very disappointed"\n'
            "more than provisional threshold week-over-week\n"
            "provisional effort estimate\n"
            "structural prior s\n"
            "system blindness, next item\n"
            "reference-class prior s\n"
            "model-generated prior s\n"
            "diagnostic score s\n"
            "provisional risk estimate s\n"
            "target threshold <provisional threshold\n"
            "exceeds crux threshold by provisional threshold\n"
            "above provisional threshold of activation\n"
            "below provisional threshold of retention\n"
            "If the top channel's share rises above provisional threshold of new ARR, pause acquisition spend.\n"
            "target threshold: >provisional threshold\n"
            "target threshold: <provisional threshold\n"
            "crosses provisional threshold threshold\n"
            "provisional planning estimateK/mo estimate"
        )

        normalized = normalize_export_text(text, audience="client")

        self.assertIn('below the threshold for "very disappointed" to validate in Sprint 0', normalized)
        self.assertIn("above the week-over-week threshold to validate in Sprint 0", normalized)
        self.assertIn("planning estimate to validate in Sprint 0", normalized)
        self.assertIn("structural priors", normalized)
        self.assertIn("system blindness,next item", normalized)
        self.assertIn("reference-class priors", normalized)
        self.assertIn("structural priors", normalized)
        self.assertIn("diagnostic scores", normalized)
        self.assertIn("provisional risk estimates", normalized)
        self.assertIn("target threshold below the threshold to validate in Sprint 0", normalized)
        self.assertIn("exceeds the crux threshold by the margin to validate in Sprint 0", normalized)
        self.assertIn("above the threshold for activation to validate in Sprint 0", normalized)
        self.assertIn("below the threshold for retention to validate in Sprint 0", normalized)
        self.assertIn("rises above the new ARR share threshold to validate in Sprint 0", normalized)
        self.assertIn("target threshold: above the threshold to validate in Sprint 0", normalized)
        self.assertIn("target threshold: below the threshold to validate in Sprint 0", normalized)
        self.assertIn("crosses the threshold to validate in Sprint 0", normalized)
        for forbidden in (
            "less than provisional threshold",
            "more than provisional threshold",
            "provisional effort estimate",
            "structural prior s",
            "reference-class prior s",
            "model-generated prior s",
            "diagnostic score s",
            "provisional risk estimate s",
            "target threshold <provisional threshold",
            "exceeds crux threshold by provisional threshold",
            "provisional threshold of new ARR",
            "provisional threshold threshold",
            "provisional planning estimateK",
            "operator-defined",
        ):
            self.assertNotIn(forbidden, normalized)

    def test_normalize_export_text_cleans_legal_review_effort_placeholder_only_in_context(self):
        text = (
            "Require a legal-review SLA of operator-defined effort estimate or less before claims ship.\n"
            "Use a legally reviewed approval step of operator-defined effort estimate or less for claim-safety.\n"
            "Planning effort remains operator-defined effort estimate or less for unrelated implementation work.\n"
            "| Area | Requirement |\n"
            "|---|---|\n"
            "| Legal | Require a legal-review SLA of operator-defined effort estimate or less before launch. |"
        )

        normalized = normalize_export_text(text, audience="client")

        self.assertIn("legal-review SLA of 24 hours or less", normalized)
        self.assertIn("legally reviewed approval step of 24 hours or less", normalized)
        self.assertIn("Planning effort remains planning estimate to validate in Sprint 0", normalized)
        self.assertIn("| Legal | Require a legal-review SLA of 24 hours or less before launch. |", normalized)

    def test_client_placeholder_cleanup_removes_citation_and_operator_placeholders(self):
        text = (
            "Citation: No citation available\n"
            "No citation available\n"
            "Citation Evidence source unavailable\n"
            "Stop if target threshold <provisional threshold.\n"
            "Use the operator-defined margin for the pilot.\n"
            "Planning is operator-defined effort estimate or less.\n"
        )

        normalized = normalize_export_text(text, audience="client")

        self.assertIn("threshold to validate in Sprint 0", normalized)
        self.assertIn("margin to validate in Sprint 0", normalized)
        self.assertIn("planning estimate to validate in Sprint 0", normalized)
        self.assertNotIn("Citation Evidence source unavailable", normalized)
        self.assertNotIn("Evidence source unavailable", normalized)
        self.assertNotIn("No citation available", normalized)
        self.assertNotRegex(normalized, r"(?mi)^\s*Citation\s*:?\s*$")
        self.assertNotIn("operator-defined", normalized)
        self.assertNotIn("provisional threshold", normalized)

    def test_client_placeholder_cleanup_preserves_concrete_timing_thresholds(self):
        text = (
            "Escalate if cycle time rises above provisional threshold of 72 hours.\n"
            "Use the operator-defined threshold for 7-day rolling activation.\n"
            "Require a legal-review SLA of 24 hours or less before claims ship.\n"
            "Reassess by Day 7, confirm Day 10 onboarding, and resolve within 14 days.\n"
            "Compare 14-day rolling retention and follow up within 48 hours."
        )

        normalized = normalize_export_text(text, audience="client")

        for concrete in ("72 hours", "7-day rolling", "24 hours or less", "Day 7", "Day 10", "within 14 days", "14-day rolling", "48 hours"):
            self.assertIn(concrete, normalized)
        self.assertNotIn("planning estimate to validate in Sprint 0", normalized)
        self.assertNotIn("threshold to validate in Sprint 0", normalized)
        self.assertNotIn("operator-defined", normalized)
        self.assertNotIn("provisional threshold", normalized)

    def test_normalize_export_text_preserves_protected_tables_for_legal_effort_cleanup(self):
        text = (
            "| Source excerpt | Text | Locator |\n"
            "|---|---|---|\n"
            "| ev-growth | Require a legal-review SLA of operator-defined effort estimate or less. | upload:file-1:gtm-plan.pdf#page=2 |\n"
            "\n"
            "| Area | Requirement |\n"
            "|---|---|\n"
            "| Legal | Require a legal-review SLA of operator-defined effort estimate or less before launch. |"
        )

        normalized = normalize_export_text(text, audience="client")

        self.assertIn(
            "| ev-growth | Require a legal-review SLA of operator-defined effort estimate or less. | upload:file-1:gtm-plan.pdf#page=2 |",
            normalized,
        )
        self.assertIn("| Legal | Require a legal-review SLA of 24 hours or less before launch. |", normalized)

    def test_normalize_export_text_repairs_standalone_bullets_and_reduced_sprint0_list(self):
        text = """-
billing/product metric reconciliation
*
cohort retention curves
•
funnel and channel-mix review
1 billing reconciliation
2 cohort retention
3 funnel conversion
4 10 churn/user interviews"""

        normalized = normalize_export_text(text, audience="client")

        self.assertIn("- billing/product metric reconciliation", normalized)
        self.assertIn("* cohort retention curves", normalized)
        self.assertIn("• funnel and channel-mix review", normalized)
        self.assertIn("1. billing reconciliation", normalized)
        self.assertIn("2. cohort retention", normalized)
        self.assertIn("3. funnel conversion", normalized)
        self.assertIn("4. 10 churn/user interviews", normalized)

    def test_normalize_export_text_preserves_protected_contexts_for_new_cleanup(self):
        text = (
            'https://example.com/less than provisional threshold "very disappointed"\n'
            "C:\\data\\more than provisional threshold week-over-week\\file.txt\n"
            "```json\n"
            '{"phrase":"less than provisional threshold"}\n'
            '{"phrase":"target threshold <provisional threshold"}\n'
            '{"phrase":"above provisional threshold of activation"}\n'
            '{"phrase":"target threshold: >provisional threshold"}\n'
            "```\n"
            '{"phrase":"more than provisional threshold"}\n'
            "[Evidence: ev1 | chunk=1]\n"
            "Require a legal-review SLA of operator-defined effort estimate or less [Evidence: ev2 | chunk=1]\n"
            "C:\\data\\legal-review\\operator-defined effort estimate or less\\file.txt\n"
            'less than provisional threshold "very disappointed"'
        )

        normalized = normalize_export_text(text, audience="client")

        self.assertIn('https://example.com/less than provisional threshold "very disappointed"', normalized)
        self.assertIn("C:\\data\\more than provisional threshold week-over-week\\file.txt", normalized)
        self.assertIn('{"phrase":"less than provisional threshold"}', normalized)
        self.assertIn('{"phrase":"target threshold <provisional threshold"}', normalized)
        self.assertIn('{"phrase":"above provisional threshold of activation"}', normalized)
        self.assertIn('{"phrase":"target threshold: >provisional threshold"}', normalized)
        self.assertIn('{"phrase":"more than provisional threshold"}', normalized)
        self.assertIn("[Evidence: ev1 | chunk=1]", normalized)
        self.assertIn(
            "Require a legal-review SLA of operator-defined effort estimate or less [Evidence: ev2 | chunk=1]",
            normalized,
        )
        self.assertIn("C:\\data\\legal-review\\operator-defined effort estimate or less\\file.txt", normalized)
        self.assertIn('below the threshold for "very disappointed" to validate in Sprint 0', normalized)

    def test_suppress_client_raw_evidence_ids_removes_orphan_marker_fragments(self):
        text = (
            'The team asked "in what order?" [Evidence: knowledge_x | chunk=1] '
            "suggests the growth metrics snapshot shows meaningful deceleration. "
            "[Evidence: knowledge_y | chunk=2] provides evidence interpretation context indicating the severity of the trend.\n"
            "The analytics audit suggests instrumentation is degraded [Evidence: knowledge_z | chunk=3].\n"
            "Visible prose references knowledge_visible and source_ref=upload:file-1:metrics.md#chunk=2.\n"
            "Visible prose leaks evidence_visible and secret=supersecret and C:\\Users\\operator\\project.txt.\n"
            "| Visible table | knowledge_table |\n"
            "|---|---|\n"
            "| Metric | knowledge_cell upload:file-2:table.md#chunk=1 |\n"
            "```text\n[Evidence: knowledge_code | chunk=4] suggests cleaned in client-visible code.\n```\n"
            "```json\n{\"machine_archive\":\"knowledge_machine\"}\n```\n"
            "Operator-only source excerpt: [Evidence: knowledge_operator | chunk=9] remains traceable."
        )

        cleaned = suppress_client_raw_evidence_ids(text)

        self.assertIn('The team asked "in what order?"', cleaned)
        self.assertIn("The analytics audit suggests instrumentation is degraded.", cleaned)
        self.assertIn('{"machine_archive":"knowledge_machine"}', cleaned)
        self.assertIn("[Evidence: knowledge_operator | chunk=9] remains traceable.", cleaned)
        self.assertNotIn("suggests the growth metrics snapshot", cleaned)
        self.assertNotIn("provides evidence interpretation context", cleaned)
        self.assertNotIn("[Evidence: knowledge_x", cleaned)
        self.assertNotIn("[Evidence: knowledge_y", cleaned)
        self.assertNotIn("[Evidence: knowledge_code", cleaned)
        self.assertNotIn("knowledge_visible", cleaned)
        self.assertNotIn("knowledge_table", cleaned)
        self.assertNotIn("knowledge_cell", cleaned)
        self.assertNotIn("evidence_visible", cleaned)
        self.assertNotIn("supersecret", cleaned)
        self.assertNotIn("C:\\Users", cleaned)
        self.assertNotIn("source_ref=", cleaned)
        self.assertNotIn("upload:file-1", cleaned)
        self.assertNotIn("upload:file-2", cleaned)


if __name__ == "__main__":
    unittest.main()
