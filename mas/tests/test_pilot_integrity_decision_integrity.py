"""V4.4 pilot integrity P0-1/2/3 — deterministic checks over structured state.

Each test states the observed defect it protects against. Nothing here asserts
anything about natural-language matching: the checks read declared integers,
declared identifiers and declared enums, so these tests do too.

Deterministic and offline: no provider, no network, no database.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import decision_integrity as di  # noqa: E402
from delivery_readiness import build_delivery_review_readiness  # noqa: E402
from monitoring_templates import build_monitoring_template_rows  # noqa: E402
from orchestrator import build_monitor_prompt, build_report_prompt  # noqa: E402
from state import (  # noqa: E402
    Evidence,
    KnowledgeItem,
    KnowledgeLayerState,
    MeasurableCriterion,
    MonitorCanary,
    MonitorCircuitBreaker,
    MonitorOutput,
    PhaseStatus,
    Priority,
    ProjectState,
    RumeltTest,
    SQIDimension,
    SQIOutput,
    StrategyAction,
    StrategyOutput,
    ThresholdDerivation,
    ThresholdProvenance,
)
from tools.scoring import summarize_phase_output  # noqa: E402


WARM_CONTACT_OBJECTION = (
    "Validating demand through warm contacts confounds actual willingness to pay "
    "with social reciprocity, so a positive signal cannot establish real demand."
)
UNSUPPORTED_TRIP = "Stop the pilot if economic viability falls below $800 per project."

SILENT_REPORT = (
    "# Executive Summary\n"
    "We recommend a bounded demand-validation pilot.\n\n"
    "# Recommended Path\n"
    "Interview five warm introductions and close three of them at list price.\n\n"
    "# Appendix: Technical Analysis\n"
    "Diagnostics are recorded in the machine archive.\n"
)


def _state(*, report: str = SILENT_REPORT) -> ProjectState:
    state = ProjectState(
        project_id="pilot-integrity",
        project_name="Bounded validation pilot",
        brief="Decide whether to run a bounded validation pilot.",
    )
    state.strategy = StrategyOutput(
        executive_strategy="Run a bounded demand-validation pilot.",
        strategies=[StrategyAction(priority=Priority.CRITICAL, action="Interview warm introductions.")],
        success_metrics=["Three paid commitments inside four weeks"],
        monitoring_plan="Weekly review.",
        review_date="2026-09-01",
        confidence="medium",
        reentry_check="none",
    )
    state.sqi = SQIOutput(
        sqi_overall=61.0,
        dimensions=[
            SQIDimension(name="Evidence Quality", score=38.0, grade="F", finding=WARM_CONTACT_OBJECTION),
            SQIDimension(name="Specificity", score=82.0, grade="B", finding="Actions name owners and dates."),
        ],
        weakest_link=WARM_CONTACT_OBJECTION,
    )
    state.report = report
    for phase in ("classify", "hypotheses", "gauntlet", "audit", "strategy", "sqi", "monitor", "report"):
        state.phase_status[phase] = PhaseStatus.COMPLETED
    return state


# ══════════════════════════════════════════════════════════════════════════
# P0-1
# ══════════════════════════════════════════════════════════════════════════


class TestMaterialSQIFindings(unittest.TestCase):
    def test_weakest_link_and_failing_dimension_are_material(self):
        kinds = {f.kind for f in di.material_sqi_findings(_state())}
        self.assertIn(di.KIND_WEAKEST_LINK, kinds)
        self.assertIn(di.KIND_DIMENSION_FAILURE, kinds)

    def test_passing_dimension_is_not_material(self):
        statements = " ".join(f.statement for f in di.material_sqi_findings(_state()))
        self.assertNotIn("Actions name owners and dates", statements)

    def test_a_well_scored_dimension_without_a_grade_is_not_material(self):
        """Review finding: a missing grade defaulted to "F", so a dimension the
        model scored 88 was surfaced as an unresolved objection."""
        state = _state()
        state.sqi = SQIOutput.model_validate(
            {"dimensions": [{"name": "Evidence Quality", "score": 88, "finding": "Strong, well-sourced."}]}
        )
        self.assertEqual(di.material_sqi_findings(state), ())
        # The state store saves model_dump and reloads it: still not material.
        reloaded = ProjectState.model_validate(state.model_dump(mode="json"))
        self.assertEqual(di.material_sqi_findings(reloaded), ())

    def test_a_low_scored_dimension_without_a_grade_is_still_material(self):
        state = _state()
        state.sqi = SQIOutput.model_validate(
            {"dimensions": [{"name": "Evidence Quality", "score": 40, "finding": "Thin evidence."}]}
        )
        kinds = [f.kind for f in di.material_sqi_findings(state)]
        self.assertEqual(kinds, [di.KIND_DIMENSION_FAILURE])

    def test_an_explicit_failing_grade_is_still_material_with_a_passing_score(self):
        state = _state()
        state.sqi = SQIOutput.model_validate(
            {"dimensions": [{"name": "Evidence Quality", "score": 65, "grade": "D", "finding": "Thin evidence."}]}
        )
        kinds = [f.kind for f in di.material_sqi_findings(state)]
        self.assertEqual(kinds, [di.KIND_DIMENSION_FAILURE])

    def test_the_operator_summary_prints_no_empty_grade(self):
        from exporters import operator_sqi_summary

        state = _state()
        state.sqi = SQIOutput.model_validate(
            {"dimensions": [{"name": "Evidence Quality", "score": 88, "finding": "Strong, well-sourced."}]}
        )
        summary = operator_sqi_summary(state)
        self.assertIn("Strong, well-sourced.", summary)
        self.assertNotIn("()", summary)
        self.assertNotIn("(F)", summary)

    def test_default_rumelt_test_is_absent_data_not_failure(self):
        """``RumeltTest`` defaults every sub-test to ``pass=False``."""
        state = _state()
        state.sqi = SQIOutput(sqi_overall=75.0)
        self.assertEqual(di.material_sqi_findings(state), ())

    def test_explicit_rumelt_failure_with_a_note_is_material(self):
        state = _state()
        state.sqi.rumelt_test = RumeltTest(
            consistency={"pass": True, "note": ""},
            consonance={"pass": False, "note": "The pilot ignores the stated capacity limit."},
            advantage={"pass": True, "note": ""},
            feasibility={"pass": True, "note": ""},
        )
        rumelt = [f for f in di.material_sqi_findings(state) if f.kind == di.KIND_RUMELT_FAILURE]
        self.assertEqual(len(rumelt), 1)
        self.assertIn("capacity limit", rumelt[0].statement)

    def test_opposite_test_that_is_not_stupid_is_material(self):
        state = _state()
        state.sqi.opposite_test = [
            {"strategy": "Warm contacts", "opposite": "Cold prospects", "is_stupid": False, "verdict": "defensible"}
        ]
        self.assertIn(di.KIND_OPPOSITE_TEST, {f.kind for f in di.material_sqi_findings(state)})

    def test_spanish_supported_statuses_are_not_objections(self):
        """Review finding: an es-MX run's "probablemente cierto" was an objection,
        though its English equivalent "likely true" is not."""
        state = _state()
        state.sqi = SQIOutput(
            sqi_overall=80.0,
            wwhtbt=[
                {"strategy": "S1", "must_be_true": "Buyers have budget.", "current_status": "Probablemente cierto"},
                {"strategy": "S1", "must_be_true": "Legal approves.", "current_status": "confirmada"},
                {"strategy": "S1", "must_be_true": "Ops can staff it.", "current_status": "incierto"},
                {"strategy": "S1", "must_be_true": "Churn stays flat.", "current_status": "unknown"},
            ],
        )
        statements = [f.statement for f in di.material_sqi_findings(state) if f.kind == di.KIND_MUST_BE_TRUE]
        self.assertEqual(len(statements), 2)
        self.assertTrue(any("Ops can staff it" in s for s in statements))
        self.assertTrue(any("Churn stays flat" in s for s in statements))

    def test_structured_entries_read_without_schema_keys(self):
        """Review finding: dict entries were flattened as sorted "key: value"
        pairs, so the client report printed "current_status: unknown;
        kill_criterion: ...; must_be_true: ...; strategy: ..."."""
        state = _state()
        state.sqi = SQIOutput(
            wwhtbt=[
                {
                    "strategy": "S1",
                    "must_be_true": "Buyers have budget.",
                    "kill_criterion": "No budget by week 4.",
                    "current_status": "unknown",
                }
            ],
            opposite_test=[
                {"strategy": "Warm contacts", "opposite": "Cold prospects", "is_stupid": False, "verdict": "defensible"}
            ],
            conflicts=[{"between": "S1 and S2", "conflict_note": "Both need the same analyst."}],
        )
        statements = {f.kind: f.statement for f in di.material_sqi_findings(state)}
        self.assertEqual(
            statements[di.KIND_MUST_BE_TRUE],
            "Must be true: Buyers have budget.; Kill criterion: No budget by week 4.; Status: unknown; Strategy: S1",
        )
        self.assertEqual(
            statements[di.KIND_OPPOSITE_TEST],
            "Strategy: Warm contacts; Opposite: Cold prospects; Verdict: defensible",
        )
        self.assertEqual(
            statements[di.KIND_CONFLICT], "Between: S1 and S2; Conflict note: Both need the same analyst."
        )
        for statement in statements.values():
            self.assertNotIn("_", statement)

    def test_structured_entries_are_labelled_in_the_report_language(self):
        state = _state()
        state.output_language = "es-MX"
        state.sqi = SQIOutput(
            wwhtbt=[
                {
                    "strategy": "S1",
                    "must_be_true": "Hay presupuesto.",
                    "kill_criterion": "Sin presupuesto en la semana 4.",
                    "current_status": "desconocido",
                }
            ],
        )
        di.apply_decision_integrity(state)
        self.assertIn(
            "Debe ser cierto: Hay presupuesto.; Criterio de abandono: Sin presupuesto en la semana 4.; "
            "Estado: desconocido; Estrategia: S1",
            state.report,
        )
        self.assertNotIn("kill_criterion", state.report)

    def test_no_sqi_output_yields_no_findings(self):
        state = _state()
        state.sqi = None
        self.assertEqual(di.material_sqi_findings(state), ())


class TestSQIObjectionsNeverDisappear(unittest.TestCase):
    """The observed defect: the objection was absent from the final report."""

    def test_material_objection_reaches_the_final_report(self):
        state = _state()
        self.assertNotIn("reciprocity", (state.report or "").lower())
        di.apply_decision_integrity(state)
        self.assertIn("reciprocity", (state.report or "").lower())
        self.assertIn(di.SURFACED_SECTION_MARKER, state.report)

    def test_surfacing_is_unconditional_not_inferred_from_report_prose(self):
        """A report that already discusses the objection is still surfaced."""
        state = _state(report=SILENT_REPORT + "\nWarm contacts confound reciprocity with demand.\n")
        di.apply_decision_integrity(state)
        self.assertIn(di.SURFACED_SECTION_MARKER, state.report)

    def test_a_revised_sqi_output_removes_the_finding(self):
        """The structured resolution: SQI re-runs and no longer objects."""
        state = _state()
        state.sqi = SQIOutput(sqi_overall=88.0, dimensions=[SQIDimension(name="Evidence Quality", score=90.0, grade="A")])
        report = di.apply_decision_integrity(state)
        self.assertEqual(report.sqi_findings, ())
        self.assertNotIn(di.SURFACED_SECTION_MARKER, state.report)

    def test_apply_is_idempotent(self):
        state = _state()
        di.apply_decision_integrity(state)
        first = state.report
        di.apply_decision_integrity(state)
        self.assertEqual(state.report, first)
        self.assertEqual(state.report.count(di.SURFACED_SECTION_MARKER), 1)

    def test_surfacing_is_recorded_in_the_policy_audit_log(self):
        state = _state()
        di.apply_decision_integrity(state)
        self.assertIn(
            "decision_integrity_surfaced",
            [event.get("event_type") for event in state.policy_audit_log],
        )

    def test_spanish_report_uses_spanish_headings(self):
        state = _state()
        state.report_output_language = "es-MX"
        di.apply_decision_integrity(state)
        self.assertIn("Objeciones", state.report)


OPERATOR_ADDENDUM = (
    "## Operator addendum\n"
    "Board approved the pilot budget on 2026-12-01; legal sign-off is pending.\n"
)


class TestOperatorEditsSurviveRefinalization(unittest.TestCase):
    """Codex P1 on PR #136: re-finalizing an edited report deleted everything
    after the generated section, including operator content appended there."""

    def _finalized_with_addendum(self) -> ProjectState:
        state = _state()
        di.apply_decision_integrity(state)
        state.report = state.report.rstrip() + "\n\n" + OPERATOR_ADDENDUM
        return state

    def test_content_after_the_generated_section_survives(self):
        state = self._finalized_with_addendum()
        di.apply_decision_integrity(state)
        self.assertIn("legal sign-off is pending", state.report)
        self.assertIn("reciprocity", state.report.lower())
        self.assertEqual(state.report.count(di.SURFACED_SECTION_MARKER), 1)

    def test_the_section_is_replaced_in_place_and_stays_idempotent(self):
        state = self._finalized_with_addendum()
        di.apply_decision_integrity(state)
        first = state.report
        self.assertLess(first.index(di.SURFACED_SECTION_MARKER), first.index("Operator addendum"))
        di.apply_decision_integrity(state)
        self.assertEqual(state.report, first)

    def test_resolved_findings_remove_only_the_generated_section(self):
        state = self._finalized_with_addendum()
        state.sqi = SQIOutput(sqi_overall=88.0)
        di.apply_decision_integrity(state)
        self.assertNotIn(di.SURFACED_SECTION_MARKER, state.report)
        self.assertNotIn("reciprocity", state.report.lower())
        self.assertIn("legal sign-off is pending", state.report)
        self.assertIn("# Executive Summary", state.report)

    def test_an_unterminated_section_loses_no_visible_text(self):
        """With no end marker the section's extent is unknown: surface again
        rather than guess where it ends and delete operator text."""
        state = _state()
        state.report = (
            SILENT_REPORT.rstrip()
            + "\n\n"
            + di.SURFACED_SECTION_MARKER
            + "\n## Deterministic integrity findings\n\n- stale finding\n\n"
            + OPERATOR_ADDENDUM
        )
        di.apply_decision_integrity(state)
        self.assertIn("stale finding", state.report)
        self.assertIn("legal sign-off is pending", state.report)
        self.assertEqual(state.report.count(di.SURFACED_SECTION_MARKER), 1)
        once = state.report
        di.apply_decision_integrity(state)
        self.assertEqual(state.report, once)


class TestReportEditEndpointKeepsOperatorContent(unittest.IsolatedAsyncioTestCase):
    async def test_patching_a_finalized_report_keeps_the_appended_addendum(self):
        from unittest.mock import AsyncMock, patch

        import api

        state = _state()
        di.apply_decision_integrity(state)
        edited = state.report.rstrip() + "\n\n" + OPERATOR_ADDENDUM
        with patch("api.store.load", new=AsyncMock(return_value=state)), patch(
            "api.store.save", new=AsyncMock()
        ), patch("api._ensure_project_not_running", new=AsyncMock()):
            await api.patch_phase_output(state.project_id, "report", {"report": edited})
        self.assertIn("legal sign-off is pending", state.report)
        self.assertEqual(state.report.count(di.SURFACED_SECTION_MARKER), 1)


class TestSectionMarkersAreNotPrinted(unittest.TestCase):
    """Review finding: DOCX and PDF exports printed the HTML comment markers
    that delimit the generated section as literal paragraphs."""

    def _exports(self) -> dict[str, str]:
        from io import BytesIO

        from docx import Document
        from pypdf import PdfReader

        from exporters import export_project_docx_bytes, export_project_profile_bytes

        def docx_text(payload: bytes) -> str:
            return "\n".join(p.text for p in Document(BytesIO(payload)).paragraphs)

        def pdf_text(payload: bytes) -> str:
            return "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(payload)).pages)

        state = _state()
        di.apply_decision_integrity(state)
        return {
            "report.docx": docx_text(export_project_profile_bytes(state, "report", "docx")[0]),
            "report.pdf": pdf_text(export_project_profile_bytes(state, "report", "pdf")[0]),
            "project.docx": docx_text(export_project_docx_bytes(state)),
        }

    def test_exports_show_the_findings_but_not_the_markers(self):
        for name, text in self._exports().items():
            with self.subTest(export=name):
                self.assertIn("Deterministic integrity findings", text)
                self.assertNotIn("<!--", text)
                self.assertNotIn("deterministic-integrity-findings", text)


class TestSQIReachesDownstreamPrompts(unittest.TestCase):
    """The structural root cause: SQI reached no downstream prompt at all."""

    def test_phase_summary_includes_material_objections(self):
        summary = summarize_phase_output("sqi", _state())
        self.assertIn("reciprocity", summary.lower())

    def test_report_prompt_includes_material_objections(self):
        self.assertIn("reciprocity", build_report_prompt(_state()).lower())

    def test_monitor_prompt_includes_material_objections(self):
        self.assertIn("reciprocity", build_monitor_prompt(_state()).lower())


# ══════════════════════════════════════════════════════════════════════════
# P0-2
# ══════════════════════════════════════════════════════════════════════════


class TestMeasurableCriteria(unittest.TestCase):
    def _with_criteria(self, *criteria: MeasurableCriterion) -> ProjectState:
        state = _state()
        state.strategy.success_metrics = []
        state.strategy.measurable_criteria = list(criteria)
        return state

    def test_observed_defect_three_successes_from_two_eligible_observations(self):
        state = self._with_criteria(
            MeasurableCriterion(
                criterion_id="C1",
                statement="At least 3 of 5 prospects accept the price point.",
                required_successes=3,
                population=5,
                eligible_observations=2,
                hard_gate=True,
            )
        )
        assessed = di.assess_measurable_criteria(state)
        self.assertEqual([c.status for c in assessed], [di.STATUS_IMPOSSIBLE])
        self.assertEqual(assessed[0].code, di.CODE_REQUIRED_EXCEEDS_ELIGIBLE)

    def test_the_same_criterion_is_feasible_with_enough_observations(self):
        state = self._with_criteria(
            MeasurableCriterion(required_successes=3, population=5, eligible_observations=5)
        )
        self.assertEqual([c.status for c in di.assess_measurable_criteria(state)], [di.STATUS_FEASIBLE])

    def test_required_exceeds_population(self):
        state = self._with_criteria(MeasurableCriterion(required_successes=7, population=5))
        assessed = di.assess_measurable_criteria(state)
        self.assertEqual(assessed[0].code, di.CODE_REQUIRED_EXCEEDS_POPULATION)

    def test_repeated_measurement_of_the_same_units_is_feasible(self):
        """Review finding: eligible_observations is how many times the
        measurement is taken, so a unit measured more than once makes it exceed
        the population. 2 successes from 8 measurements of 5 units can be met."""
        state = self._with_criteria(
            MeasurableCriterion(required_successes=2, population=5, eligible_observations=8)
        )
        assessed = di.assess_measurable_criteria(state)
        self.assertEqual([c.status for c in assessed], [di.STATUS_FEASIBLE])
        self.assertEqual(di.delivery_blocking_reasons(state), [])

    def test_repeated_measurement_still_bounds_required_by_observations(self):
        state = self._with_criteria(
            MeasurableCriterion(required_successes=9, population=5, eligible_observations=8)
        )
        assessed = di.assess_measurable_criteria(state)
        self.assertEqual(assessed[0].code, di.CODE_REQUIRED_EXCEEDS_POPULATION)
        state.strategy.measurable_criteria[0].population = None
        self.assertEqual(di.assess_measurable_criteria(state)[0].code, di.CODE_REQUIRED_EXCEEDS_ELIGIBLE)

    def test_deadline_makes_the_target_unreachable(self):
        state = self._with_criteria(
            MeasurableCriterion(required_successes=3, population=5, eligible_observations=5, observations_by_deadline=2)
        )
        assessed = di.assess_measurable_criteria(state)
        self.assertEqual(assessed[0].code, di.CODE_DEADLINE_UNREACHABLE)

    def test_every_criterion_ends_in_one_of_three_explicit_states(self):
        state = self._with_criteria(
            MeasurableCriterion(required_successes=3, population=5, eligible_observations=2),
            MeasurableCriterion(required_successes=2, population=5),
            MeasurableCriterion(statement="Customers are happier."),
        )
        statuses = [c.status for c in di.assess_measurable_criteria(state)]
        self.assertEqual(statuses, [di.STATUS_IMPOSSIBLE, di.STATUS_FEASIBLE, di.STATUS_NOT_MACHINE_CHECKABLE])
        self.assertTrue(set(statuses) <= set(di.CRITERION_STATUSES))

    def test_a_criterion_with_no_counts_is_not_machine_checkable_not_feasible(self):
        state = self._with_criteria(MeasurableCriterion(statement="Retention improves.", hard_gate=True))
        assessed = di.assess_measurable_criteria(state)
        self.assertEqual(assessed[0].status, di.STATUS_NOT_MACHINE_CHECKABLE)
        self.assertNotEqual(assessed[0].status, di.STATUS_FEASIBLE)

    def test_legacy_prose_metric_ratio_is_read_but_nothing_else_is(self):
        state = _state()
        state.strategy.measurable_criteria = []
        state.strategy.success_metrics = [
            "At least 9 of 6 pilot accounts renew.",
            "Customers report a smoother onboarding experience.",
        ]
        assessed = di.assess_measurable_criteria(state)
        self.assertEqual(assessed[0].status, di.STATUS_IMPOSSIBLE)
        self.assertEqual(assessed[0].code, di.CODE_REQUIRED_EXCEEDS_POPULATION)
        self.assertEqual(assessed[1].status, di.STATUS_NOT_MACHINE_CHECKABLE)

    def test_legacy_prose_metrics_are_never_promoted_to_hard_gates(self):
        state = _state()
        state.strategy.success_metrics = ["At least 3 of 5 accounts renew."]
        self.assertFalse(any(c.hard_gate for c in di.assess_measurable_criteria(state)))


class TestLegacyRatioIsNotReadFromDates(unittest.TestCase):
    """Codex P2 on PR #136: "by 12/01/2027" was read as 12 successes from a
    population of 1, an impossibility that blocked delivery review."""

    def _assess(self, metric: str) -> di.CriterionAssessment:
        state = _state()
        state.strategy.measurable_criteria = []
        state.strategy.success_metrics = [metric]
        return di.assess_measurable_criteria(state)[0]

    def test_a_slash_date_is_not_a_count_ratio(self):
        assessed = self._assess("Obtain five paid commitments by 12/01/2027.")
        self.assertEqual(assessed.status, di.STATUS_NOT_MACHINE_CHECKABLE)

    def test_a_slash_date_does_not_block_delivery_review(self):
        state = _state()
        state.strategy.measurable_criteria = []
        state.strategy.success_metrics = ["Obtain five paid commitments by 12/01/2027."]
        readiness = build_delivery_review_readiness(state.project_id, state)
        self.assertNotEqual(readiness.status, "blocked_for_review")
        self.assertFalse(any("Impossible measurable criterion" in r for r in readiness.blocking_reasons))

    def test_month_and_year_is_not_a_count_ratio(self):
        self.assertEqual(
            self._assess("Close five deals by 06/2027.").status, di.STATUS_NOT_MACHINE_CHECKABLE
        )

    def test_a_day_month_slash_cannot_be_blocking_count_evidence(self):
        """"25/12" is more likely a date than 25 successes from 12; ambiguous is
        not machine-checkable, never impossible."""
        self.assertEqual(
            self._assess("Five paid commitments by 25/12.").status, di.STATUS_NOT_MACHINE_CHECKABLE
        )

    def test_an_explicit_ratio_after_a_date_is_still_read(self):
        assessed = self._assess("By 12/01/2027, at least 9 of 6 pilot accounts renew.")
        self.assertEqual(assessed.status, di.STATUS_IMPOSSIBLE)
        self.assertEqual(assessed.code, di.CODE_REQUIRED_EXCEEDS_POPULATION)

    def test_a_decimal_score_is_not_a_count_ratio(self):
        """Review finding: "4.8 out of 5" was read as 8 successes from 5."""
        self.assertEqual(
            self._assess("Average CSAT of at least 4.8 out of 5.").status,
            di.STATUS_NOT_MACHINE_CHECKABLE,
        )

    def test_a_thousands_separator_is_not_split_into_a_ratio(self):
        """Review finding: "1,200 of 5,000" was read as 200 successes from 5."""
        self.assertEqual(
            self._assess("Activate 1,200 of 5,000 trial accounts.").status,
            di.STATUS_NOT_MACHINE_CHECKABLE,
        )

    def test_a_ratio_at_the_end_of_a_sentence_is_still_read(self):
        assessed = self._assess("Renewals: at least 9 of 6.")
        self.assertEqual(assessed.status, di.STATUS_IMPOSSIBLE)

    def test_a_slash_ratio_is_still_read(self):
        self.assertEqual(
            self._assess("At least 3/5 pilot accounts renew.").status, di.STATUS_FEASIBLE
        )


class TestCriteriaGates(unittest.TestCase):
    def test_impossible_criterion_blocks_delivery_review(self):
        state = _state()
        state.strategy.measurable_criteria = [
            MeasurableCriterion(statement="3 of 5", required_successes=3, eligible_observations=2, hard_gate=True)
        ]
        readiness = build_delivery_review_readiness(state.project_id, state)
        self.assertEqual(readiness.status, "blocked_for_review")
        self.assertTrue(any("Impossible measurable criterion" in r for r in readiness.blocking_reasons))

    def test_unchecked_hard_gate_requires_review_and_is_not_ignored(self):
        state = _state()
        state.strategy.success_metrics = []
        state.strategy.measurable_criteria = [
            MeasurableCriterion(statement="Retention improves.", hard_gate=True)
        ]
        readiness = build_delivery_review_readiness(state.project_id, state)
        self.assertTrue(
            any("could not be checked automatically" in w for w in readiness.review_warnings),
            readiness.review_warnings,
        )
        self.assertNotEqual(readiness.status, "ready_for_human_review")

    def test_impossible_criterion_is_surfaced_on_the_report(self):
        state = _state()
        state.strategy.measurable_criteria = [
            MeasurableCriterion(statement="3 of 5 prospects", required_successes=3, eligible_observations=2)
        ]
        di.apply_decision_integrity(state)
        self.assertIn("only 2 eligible observation(s)", state.report)

    def test_certification_rejects_an_impossible_criterion(self):
        state = _state()
        state.strategy.measurable_criteria = [
            MeasurableCriterion(required_successes=3, eligible_observations=2)
        ]
        with self.assertRaises(di.DecisionIntegrityError):
            di.require_decision_integrity(state)

    def test_impossible_hard_gate_still_blocks_delivery_review(self):
        state = _state()
        state.strategy.success_metrics = []
        state.strategy.measurable_criteria = [
            MeasurableCriterion(
                statement="3 of 5 prospects", required_successes=3, eligible_observations=2, hard_gate=True
            )
        ]
        readiness = build_delivery_review_readiness(state.project_id, state)
        self.assertEqual(readiness.status, "blocked_for_review")

    def test_unevaluable_hard_gate_cannot_silently_pass_certification(self):
        """A gate the system cannot evaluate is not certifiable."""
        state = _state()
        state.strategy.success_metrics = []
        state.strategy.measurable_criteria = [
            MeasurableCriterion(statement="Retention improves.", hard_gate=True)
        ]
        self.assertEqual(
            [c.status for c in di.assess_measurable_criteria(state)],
            [di.STATUS_NOT_MACHINE_CHECKABLE],
        )
        with self.assertRaises(di.DecisionIntegrityError) as caught:
            di.require_decision_integrity(state)
        self.assertIn("not machine-checkable", str(caught.exception))

    def test_unevaluable_advisory_criterion_does_not_block_certification(self):
        """Nothing is gating on it, so it is reported and does not fail closed."""
        state = _state()
        state.strategy.success_metrics = []
        state.strategy.measurable_criteria = [
            MeasurableCriterion(statement="Retention improves.", hard_gate=False)
        ]
        state.monitor = MonitorOutput()
        self.assertEqual(
            [c.status for c in di.assess_measurable_criteria(state)],
            [di.STATUS_NOT_MACHINE_CHECKABLE],
        )
        di.require_decision_integrity(state)  # must not raise

    def test_unevaluable_advisory_criterion_does_not_block_delivery_review(self):
        state = _state()
        state.strategy.success_metrics = []
        state.strategy.measurable_criteria = [
            MeasurableCriterion(statement="Retention improves.", hard_gate=False)
        ]
        readiness = build_delivery_review_readiness(state.project_id, state)
        self.assertNotEqual(readiness.status, "blocked_for_review")
        self.assertFalse(
            any("could not be checked automatically" in w for w in readiness.review_warnings)
        )


# ══════════════════════════════════════════════════════════════════════════
# P0-3
# ══════════════════════════════════════════════════════════════════════════


def _monitor_state(provenance: ThresholdProvenance | None = None, **kwargs) -> ProjectState:
    state = _state(**kwargs)
    state.monitor = MonitorOutput(
        circuit_breakers=[
            MonitorCircuitBreaker(
                strategy_ref="Pilot economics",
                trip=UNSUPPORTED_TRIP,
                reset="Two profitable projects.",
                threshold_provenance=provenance,
            )
        ]
    )
    return state


class TestThresholdProvenance(unittest.TestCase):
    def test_no_declared_provenance_is_unsupported(self):
        state = _monitor_state()
        cls, reason = di.classify_control_provenance(state.monitor.circuit_breakers[0], state)
        self.assertEqual(cls, di.PROVENANCE_UNSUPPORTED)
        self.assertIn("No threshold provenance", reason)

    def test_numeric_coincidence_in_the_brief_does_not_confer_provenance(self):
        """The whole point: the same digits elsewhere prove nothing."""
        state = _monitor_state()
        state.brief = "We never take projects below $800 in gross margin."
        cls, _ = di.classify_control_provenance(state.monitor.circuit_breakers[0], state)
        self.assertEqual(cls, di.PROVENANCE_UNSUPPORTED)

    def test_operator_stated_requires_an_operator_reference(self):
        bare = _monitor_state(ThresholdProvenance(provenance_class="operator_stated"))
        self.assertEqual(
            di.classify_control_provenance(bare.monitor.circuit_breakers[0], bare)[0],
            di.PROVENANCE_UNSUPPORTED,
        )
        good = _monitor_state(
            ThresholdProvenance(provenance_class="operator_stated", operator_reference="Operator floor: $800/project")
        )
        self.assertEqual(
            di.classify_control_provenance(good.monitor.circuit_breakers[0], good)[0],
            di.PROVENANCE_OPERATOR_STATED,
        )

    def test_evidence_backed_requires_an_id_that_resolves(self):
        """A citation that resolves to nothing is a fabrication, not a gap."""
        state = _monitor_state(ThresholdProvenance(provenance_class="source_evidence_backed", evidence_id="ev-1"))
        self.assertEqual(
            di.classify_control_provenance(state.monitor.circuit_breakers[0], state)[0],
            di.PROVENANCE_UNSUPPORTED,
        )

    def test_derivation_must_recompute(self):
        wrong = _monitor_state(
            ThresholdProvenance(
                provenance_class="reproducible_derived",
                derivation=ThresholdDerivation(inputs=[40.0, 20.0], operation="product", result=900.0),
            )
        )
        self.assertEqual(
            di.classify_control_provenance(wrong.monitor.circuit_breakers[0], wrong)[0],
            di.PROVENANCE_UNSUPPORTED,
        )
        right = _monitor_state(
            ThresholdProvenance(
                provenance_class="reproducible_derived",
                derivation=ThresholdDerivation(inputs=[40.0, 20.0], operation="product", result=800.0),
            )
        )
        self.assertEqual(
            di.classify_control_provenance(right.monitor.circuit_breakers[0], right)[0],
            di.PROVENANCE_REPRODUCIBLE_DERIVED,
        )

    def test_unrecognised_class_is_unsupported(self):
        state = _monitor_state(ThresholdProvenance(provenance_class="vibes"))
        self.assertEqual(
            di.classify_control_provenance(state.monitor.circuit_breakers[0], state)[0],
            di.PROVENANCE_UNSUPPORTED,
        )


def _knowledge_state(provenance: ThresholdProvenance, payload: dict) -> ProjectState:
    state = _monitor_state(provenance)
    state.knowledge_layer = KnowledgeLayerState(
        items=[
            KnowledgeItem(
                item_id="ki-1",
                evidence_id="ev-1",
                title="Finance extract",
                summary="Contribution per project.",
                structured_payload=payload,
            )
        ]
    )
    return state


class TestSourceEvidenceLinkage(unittest.TestCase):
    """A resolving citation proves identity, not that the evidence says the number."""

    def _classify(self, state: ProjectState) -> tuple[str, str]:
        return di.classify_control_provenance(state.monitor.circuit_breakers[0], state)

    def test_a_valid_but_unrelated_evidence_id_cannot_authorize_a_threshold(self):
        state = _monitor_state(
            ThresholdProvenance(provenance_class="source_evidence_backed", evidence_id="ev-1")
        )
        state.imported_evidence = [Evidence(evidence_id="ev-1", title="Unrelated churn extract")]
        provenance_class, reason = self._classify(state)
        self.assertEqual(provenance_class, di.PROVENANCE_REQUIRES_OPERATOR_REVIEW)
        self.assertNotIn(provenance_class, di.AUTHORITATIVE_PROVENANCE)
        self.assertIn("traceability only", reason)

    def test_naming_a_value_without_a_structured_claim_still_requires_review(self):
        state = _knowledge_state(
            ThresholdProvenance(
                provenance_class="source_evidence_backed",
                evidence_id="ev-1",
                threshold_value=800.0,
                evidence_value_key="contribution_per_project_usd",
            ),
            payload={"unrelated_metric": 42},
        )
        provenance_class, reason = self._classify(state)
        self.assertEqual(provenance_class, di.PROVENANCE_REQUIRES_OPERATOR_REVIEW)
        self.assertIn("no structured value", reason)

    def test_a_structured_claim_that_states_a_different_number_is_unsupported(self):
        state = _knowledge_state(
            ThresholdProvenance(
                provenance_class="source_evidence_backed",
                evidence_id="ev-1",
                threshold_value=800.0,
                evidence_value_key="contribution_per_project_usd",
            ),
            payload={"contribution_per_project_usd": 610.0},
        )
        provenance_class, reason = self._classify(state)
        self.assertEqual(provenance_class, di.PROVENANCE_UNSUPPORTED)
        self.assertIn("610", reason)

    def test_a_verified_structured_claim_is_authoritative(self):
        state = _knowledge_state(
            ThresholdProvenance(
                provenance_class="source_evidence_backed",
                evidence_id="ev-1",
                threshold_value=800.0,
                evidence_value_key="contribution_per_project_usd",
            ),
            payload={"contribution_per_project_usd": 800.0},
        )
        provenance_class, _ = self._classify(state)
        self.assertEqual(provenance_class, di.PROVENANCE_SOURCE_EVIDENCE)
        self.assertIn(provenance_class, di.AUTHORITATIVE_PROVENANCE)

    def test_an_unverified_source_backed_threshold_is_advisory_in_the_control_surface(self):
        state = _monitor_state(
            ThresholdProvenance(provenance_class="source_evidence_backed", evidence_id="ev-1")
        )
        state.imported_evidence = [Evidence(evidence_id="ev-1", title="Unrelated churn extract")]
        cells = [row.stop_change_threshold for row in build_monitoring_template_rows(state)]
        carrying = [cell for cell in cells if "800" in cell]
        self.assertTrue(carrying)
        for cell in carrying:
            self.assertIn(di.ADVISORY_THRESHOLD_PREFIX, cell)

    def test_an_unverified_source_backed_threshold_requires_review_and_fails_certification(self):
        state = _monitor_state(
            ThresholdProvenance(provenance_class="source_evidence_backed", evidence_id="ev-1")
        )
        state.imported_evidence = [Evidence(evidence_id="ev-1", title="Unrelated churn extract")]
        self.assertTrue(
            any("not authoritative" in w for w in di.delivery_review_warnings(state)),
            di.delivery_review_warnings(state),
        )
        with self.assertRaises(di.DecisionIntegrityError):
            di.require_decision_integrity(state)

    def test_operator_stated_is_unchanged_by_the_linkage_rule(self):
        state = _monitor_state(
            ThresholdProvenance(provenance_class="operator_stated", operator_reference="Operator floor: $800/project")
        )
        self.assertEqual(self._classify(state)[0], di.PROVENANCE_OPERATOR_STATED)
        di.require_decision_integrity(state)  # must not raise

    def test_reproducible_derived_is_unchanged_by_the_linkage_rule(self):
        state = _monitor_state(
            ThresholdProvenance(
                provenance_class="reproducible_derived",
                derivation=ThresholdDerivation(inputs=[40.0, 20.0], operation="product", result=800.0),
            )
        )
        self.assertEqual(self._classify(state)[0], di.PROVENANCE_REPRODUCIBLE_DERIVED)
        di.require_decision_integrity(state)  # must not raise


MISMATCHED_TRIP = "Stop when margin falls below $900 per project."


def _breaker(trip: str, provenance: ThresholdProvenance | None) -> MonitorOutput:
    return MonitorOutput(
        circuit_breakers=[
            MonitorCircuitBreaker(
                strategy_ref="Pilot economics",
                trip=trip,
                reset="Two profitable projects.",
                threshold_provenance=provenance,
            )
        ]
    )


def _derived(*inputs: float, operation: str, result: float) -> ThresholdProvenance:
    return ThresholdProvenance(
        provenance_class="reproducible_derived",
        derivation=ThresholdDerivation(inputs=list(inputs), operation=operation, result=result),
    )


class TestProvenanceIsBoundToTheControlThreshold(unittest.TestCase):
    """Codex P2 on PR #136: provenance that verifies one number authorized a
    control that trips on another, because verification never saw the control."""

    def _classify(self, state: ProjectState) -> tuple[str, str]:
        monitor = state.monitor
        control = (monitor.circuit_breakers or monitor.canaries)[0]
        return di.classify_control_provenance(control, state)

    def test_a_derivation_of_another_number_does_not_authorize_the_trip(self):
        state = _state()
        state.monitor = _breaker(MISMATCHED_TRIP, _derived(40.0, 20.0, operation="product", result=800.0))
        provenance_class, reason = self._classify(state)
        self.assertEqual(provenance_class, di.PROVENANCE_REQUIRES_OPERATOR_REVIEW)
        self.assertIn("800", reason)
        self.assertTrue(any("not authoritative" in w for w in di.delivery_review_warnings(state)))
        with self.assertRaises(di.DecisionIntegrityError):
            di.require_decision_integrity(state)
        cells = [row.stop_change_threshold for row in build_monitoring_template_rows(state)]
        carrying = [cell for cell in cells if "900" in cell]
        self.assertTrue(carrying)
        for cell in carrying:
            self.assertIn(di.ADVISORY_THRESHOLD_PREFIX, cell)

    def test_a_source_claim_of_another_number_does_not_authorize_the_trip(self):
        state = _knowledge_state(
            ThresholdProvenance(
                provenance_class="source_evidence_backed",
                evidence_id="ev-1",
                threshold_value=800.0,
                evidence_value_key="contribution_per_project_usd",
            ),
            payload={"contribution_per_project_usd": 800.0},
        )
        state.monitor.circuit_breakers[0].trip = MISMATCHED_TRIP
        provenance_class, _ = self._classify(state)
        self.assertEqual(provenance_class, di.PROVENANCE_REQUIRES_OPERATOR_REVIEW)

    def test_a_number_that_merely_contains_the_value_does_not_bind(self):
        state = _state()
        state.monitor = _breaker(
            "Stop when margin falls below $1800 per project.",
            _derived(40.0, 20.0, operation="product", result=800.0),
        )
        self.assertEqual(self._classify(state)[0], di.PROVENANCE_REQUIRES_OPERATOR_REVIEW)

    def test_a_value_written_with_a_thousands_separator_binds(self):
        state = _state()
        state.monitor = _breaker(
            "Stop if monthly contribution falls below $1,200.",
            _derived(700.0, 500.0, operation="sum", result=1200.0),
        )
        self.assertEqual(self._classify(state)[0], di.PROVENANCE_REPRODUCIBLE_DERIVED)

    def test_a_decimal_comma_is_not_split_into_two_numbers(self):
        """Review finding: "2,5%" was read as the numbers 2 and 5, so a verified
        5 authorized a trip at 2.5%. A number not written in the en / es-MX
        format (comma thousands, dot decimals) binds nothing."""
        for result, inputs in ((5.0, (2.0, 3.0)), (2.0, (1.0, 1.0)), (2.5, (2.0, 0.5))):
            with self.subTest(result=result):
                state = _state()
                state.monitor = _breaker(
                    "Detener si la merma supera 2,5% del inventario.",
                    _derived(*inputs, operation="sum", result=result),
                )
                self.assertEqual(self._classify(state)[0], di.PROVENANCE_REQUIRES_OPERATOR_REVIEW)

    def test_a_malformed_digit_group_binds_nothing(self):
        for trip in ("Stop if backlog exceeds 1.200.000 units.", "Stop if backlog exceeds 1,20,000 units."):
            with self.subTest(trip=trip):
                state = _state()
                state.monitor = _breaker(trip, _derived(1.0, 0.2, operation="sum", result=1.2))
                self.assertEqual(self._classify(state)[0], di.PROVENANCE_REQUIRES_OPERATOR_REVIEW)

    def test_a_dot_decimal_and_a_listed_number_still_bind(self):
        state = _state()
        state.monitor = _breaker(
            "Stop if shrinkage exceeds 2.5% for 3, 4 or more weeks.",
            _derived(2.0, 0.5, operation="sum", result=2.5),
        )
        self.assertEqual(self._classify(state)[0], di.PROVENANCE_REPRODUCIBLE_DERIVED)
        state.monitor = _breaker(
            "Stop if shrinkage exceeds 2.5% for 3, 4 or more weeks.",
            _derived(2.0, 2.0, operation="sum", result=4.0),
        )
        self.assertEqual(self._classify(state)[0], di.PROVENANCE_REPRODUCIBLE_DERIVED)

    def test_canary_binding_reads_the_canary_threshold_text(self):
        def canary(signal: str) -> MonitorOutput:
            return MonitorOutput(
                canaries=[
                    MonitorCanary(
                        signal=signal,
                        direction="down",
                        window="14d",
                        meaning="Margin is eroding.",
                        threshold_provenance=_derived(10.0, 14.0, operation="mean", result=12.0),
                    )
                ]
            )

        bound = _state()
        bound.monitor = canary("Margin below 12%")
        self.assertEqual(self._classify(bound)[0], di.PROVENANCE_REPRODUCIBLE_DERIVED)
        unbound = _state()
        unbound.monitor = canary("Margin below 15%")
        self.assertEqual(self._classify(unbound)[0], di.PROVENANCE_REQUIRES_OPERATOR_REVIEW)

    def test_a_derivation_that_does_not_recompute_is_still_unsupported(self):
        """Binding is checked after recomputation, so a wrong sum stays unsupported."""
        state = _state()
        state.monitor = _breaker(MISMATCHED_TRIP, _derived(40.0, 20.0, operation="product", result=900.0))
        self.assertEqual(self._classify(state)[0], di.PROVENANCE_UNSUPPORTED)


class TestControlSurface(unittest.TestCase):
    """An unsupported threshold must never read as authoritative."""

    def _threshold_cells(self, state: ProjectState) -> list[str]:
        return [row.stop_change_threshold for row in build_monitoring_template_rows(state)]

    def test_unsupported_threshold_is_demoted(self):
        state = _monitor_state()
        carrying = [c for c in self._threshold_cells(state) if "800" in c]
        self.assertTrue(carrying)
        for cell in carrying:
            self.assertIn(di.ADVISORY_THRESHOLD_PREFIX, cell)

    def test_verified_threshold_stays_authoritative(self):
        state = _monitor_state(
            ThresholdProvenance(provenance_class="operator_stated", operator_reference="Operator floor")
        )
        carrying = [c for c in self._threshold_cells(state) if "800" in c]
        self.assertTrue(carrying)
        for cell in carrying:
            self.assertNotIn(di.ADVISORY_THRESHOLD_PREFIX, cell)

    def test_cells_without_a_numeric_threshold_are_untouched(self):
        state = _state()
        state.monitor = MonitorOutput(
            circuit_breakers=[MonitorCircuitBreaker(strategy_ref="S1", trip="stop now", reset="resume")]
        )
        for cell in self._threshold_cells(state):
            self.assertNotIn(di.ADVISORY_THRESHOLD_PREFIX, cell)

    def test_demotion_is_idempotent(self):
        once = di.control_surface_threshold(UNSUPPORTED_TRIP, di.PROVENANCE_UNSUPPORTED)
        twice = di.control_surface_threshold(once, di.PROVENANCE_UNSUPPORTED)
        self.assertEqual(once, twice)
        self.assertEqual(twice.count(di.ADVISORY_THRESHOLD_PREFIX), 1)

    def test_canary_provenance_is_honoured(self):
        state = _state()
        state.monitor = MonitorOutput(
            canaries=[
                MonitorCanary(
                    signal="Margin below 12%",
                    direction="down",
                    window="14d",
                    meaning="Margin eroding below 12%",
                    threshold_provenance=ThresholdProvenance(
                        provenance_class="operator_stated", operator_reference="Operator floor 12%"
                    ),
                )
            ]
        )
        assessed = di.assess_control_thresholds(state)
        self.assertEqual([a.provenance_class for a in assessed], [di.PROVENANCE_OPERATOR_STATED])

    def test_certification_rejects_an_unsupported_hard_control(self):
        with self.assertRaises(di.DecisionIntegrityError):
            di.require_decision_integrity(_monitor_state())


def _rendered_threshold_cells(state: ProjectState, audience: str) -> dict[str, list[str]]:
    """Stop/change-course cells per metric, as written into the workbook."""
    from io import BytesIO

    from openpyxl import load_workbook

    from monitoring_templates import monitoring_template_xlsx_bytes

    cells: dict[str, list[str]] = {}
    workbook = load_workbook(BytesIO(monitoring_template_xlsx_bytes(state, audience=audience)))
    for sheet in workbook.worksheets:
        rows = list(sheet.iter_rows(values_only=True))
        header_index = next(
            (i for i, row in enumerate(rows) if row and "Stop/change-course threshold" in row), None
        )
        if header_index is None:
            continue
        header = rows[header_index]
        metric_at = header.index("Metric / signal")
        threshold_at = header.index("Stop/change-course threshold")
        for row in rows[header_index + 1 :]:
            cells.setdefault(str(row[metric_at]), []).append(str(row[threshold_at] or ""))
    return cells


class TestControlSurfaceAfterRendering(unittest.TestCase):
    """Review finding: the provenance guard ran on the row, but rendering later
    filled an unconfirmed threshold cell with bare numbers from other cells."""

    GATES = (
        "\n\n# Decision Gates\n\n"
        "| Signal | Owner | Target | Warning | Stop |\n"
        "|---|---|---|---|---|\n"
        "| Activation | Growth lead | > 40% | < 30% | |\n"
    )

    def test_a_threshold_filled_in_at_render_time_is_labelled(self):
        state = _state(report=SILENT_REPORT + self.GATES)
        for audience in ("operator", "client"):
            with self.subTest(audience=audience):
                cells = _rendered_threshold_cells(state, audience)["Activation"]
                self.assertTrue(any("40" in cell for cell in cells), cells)
                for cell in cells:
                    if "40" in cell:
                        self.assertIn(di.ADVISORY_THRESHOLD_PREFIX, cell)
                        self.assertEqual(cell.count(di.ADVISORY_THRESHOLD_PREFIX), 1)

    def test_a_verified_breaker_stays_unlabelled_after_rendering(self):
        state = _monitor_state(
            ThresholdProvenance(provenance_class="operator_stated", operator_reference="Operator floor")
        )
        for audience in ("operator", "client"):
            with self.subTest(audience=audience):
                for cell in _rendered_threshold_cells(state, audience)["Pilot economics"]:
                    self.assertNotIn(di.ADVISORY_THRESHOLD_PREFIX, cell)

    def test_an_unverified_trip_copied_into_the_warning_sign_is_labelled_there_too(self):
        """Review finding: a breaker's trip is also its warning sign."""
        rows = [r for r in build_monitoring_template_rows(_monitor_state()) if r.row_source == "monitor_circuit_breaker"]
        self.assertEqual(len(rows), 1)
        self.assertIn(di.ADVISORY_THRESHOLD_PREFIX, rows[0].warning_sign)
        verified = _monitor_state(
            ThresholdProvenance(provenance_class="operator_stated", operator_reference="Operator floor")
        )
        rows = [r for r in build_monitoring_template_rows(verified) if r.row_source == "monitor_circuit_breaker"]
        self.assertNotIn(di.ADVISORY_THRESHOLD_PREFIX, rows[0].warning_sign)


class TestClientDeliverablesLabelUnverifiedThresholds(unittest.TestCase):
    """Review finding: the guard covered the monitoring workbook only. The client
    dossier's Circuit Breakers / Canaries tables and the delivery package's
    review triggers wrote the same unverified trip as a plain condition."""

    VERIFIED = ThresholdProvenance(provenance_class="operator_stated", operator_reference="Operator floor")

    def _dossier_rows(self, state: ProjectState, needle: str) -> list[str]:
        from exporters import summarize_monitoring

        return [line for line in summarize_monitoring(state).splitlines() if needle in line]

    def test_the_dossier_labels_an_unverified_trip(self):
        rows = self._dossier_rows(_monitor_state(), "$800")
        self.assertEqual(len(rows), 1)
        self.assertIn(di.ADVISORY_THRESHOLD_PREFIX, rows[0])

    def test_the_dossier_keeps_a_verified_trip_as_written(self):
        rows = self._dossier_rows(_monitor_state(self.VERIFIED), "$800")
        self.assertEqual(len(rows), 1)
        self.assertNotIn(di.ADVISORY_THRESHOLD_PREFIX, rows[0])

    def test_the_dossier_labels_an_unverified_canary(self):
        state = _state()
        state.monitor = MonitorOutput(
            canaries=[MonitorCanary(signal="Margin below 12%", direction="down", window="14d", meaning="Erosion")]
        )
        rows = self._dossier_rows(state, "12%")
        self.assertEqual(len(rows), 1)
        self.assertIn(di.ADVISORY_THRESHOLD_PREFIX, rows[0])

    def test_review_triggers_built_from_trips_are_labelled(self):
        from client_delivery.extract import build_delivery_package

        for provenance, labelled in ((None, True), (self.VERIFIED, False)):
            with self.subTest(verified=not labelled):
                state = _monitor_state(provenance)
                state.strategy.reentry_check = ""
                triggers = [str(t) for t in build_delivery_package(state).review.reentry_triggers]
                carrying = [t for t in triggers if "$800" in t]
                self.assertEqual(len(carrying), 1, triggers)
                self.assertEqual(di.ADVISORY_THRESHOLD_PREFIX in carrying[0], labelled)


class TestMalformedOptionalFieldsDoNotFailThePhase(unittest.TestCase):
    """Review finding: the new fields are optional and model-generated, but one
    malformed value made StrategyOutput/MonitorOutput raise, which costs a
    repair call or fails the whole phase. A malformed value now reads as
    absent, which these checks already treat as unverified."""

    def test_a_bare_string_provenance_reads_as_no_provenance(self):
        monitor = MonitorOutput(
            circuit_breakers=[{"trip": UNSUPPORTED_TRIP, "threshold_provenance": "operator_stated"}],
            canaries=[{"signal": "Margin below 12%", "threshold_provenance": ["x"]}],
        )
        self.assertIsNone(monitor.circuit_breakers[0].threshold_provenance)
        self.assertIsNone(monitor.canaries[0].threshold_provenance)
        state = _state()
        state.monitor = monitor
        self.assertEqual(
            di.classify_control_provenance(monitor.circuit_breakers[0], state)[0],
            di.PROVENANCE_UNSUPPORTED,
        )

    def test_a_non_numeric_value_inside_provenance_reads_as_missing(self):
        monitor = MonitorOutput(
            circuit_breakers=[
                {
                    "trip": UNSUPPORTED_TRIP,
                    "threshold_provenance": {
                        "provenance_class": "source_evidence_backed",
                        "evidence_id": 7,
                        "threshold_value": "15%",
                        "evidence_value_key": None,
                        "derivation": "40 * 20",
                    },
                }
            ]
        )
        record = monitor.circuit_breakers[0].threshold_provenance
        self.assertEqual(record.evidence_id, "7")
        self.assertIsNone(record.threshold_value)
        self.assertEqual(record.evidence_value_key, "")
        self.assertIsNone(record.derivation)

    def test_a_derivation_with_an_unreadable_input_cannot_recompute(self):
        derivation = ThresholdDerivation(inputs=[40, "twenty"], operation="product", result="800")
        self.assertEqual(derivation.inputs, [])
        self.assertEqual(derivation.result, 800.0)
        state = _monitor_state(ThresholdProvenance(provenance_class="reproducible_derived", derivation=derivation))
        self.assertEqual(
            di.classify_control_provenance(state.monitor.circuit_breakers[0], state)[0],
            di.PROVENANCE_UNSUPPORTED,
        )

    def test_a_non_finite_number_is_not_a_value(self):
        derivation = ThresholdDerivation(inputs=[40, 20], operation="product", result="nan")
        self.assertIsNone(derivation.result)
        self.assertIsNone(ThresholdProvenance(threshold_value="inf").threshold_value)

    def test_malformed_measurable_criteria_read_as_unstated_counts(self):
        strategy = StrategyOutput(
            measurable_criteria=[
                {"criterion_id": 1, "population": "all accounts", "required_successes": "3", "hard_gate": "yes"},
                "At least 3 of 5 accounts renew.",
                42,
            ]
        )
        first, second = strategy.measurable_criteria
        self.assertEqual(first.criterion_id, "1")
        self.assertIsNone(first.population)
        self.assertEqual(first.required_successes, 3)
        self.assertTrue(first.hard_gate)
        self.assertEqual(second.statement, "At least 3 of 5 accounts renew.")

    def test_a_negative_count_reads_as_unstated(self):
        """Review finding: population=-1 made 3 required successes "impossible"
        and blocked delivery review over a malformed model value."""
        criterion = MeasurableCriterion(required_successes=3, population=-1, eligible_observations=-4)
        self.assertIsNone(criterion.population)
        self.assertIsNone(criterion.eligible_observations)
        self.assertEqual(criterion.required_successes, 3)
        state = _state()
        state.strategy.success_metrics = []
        state.strategy.measurable_criteria = [criterion]
        self.assertEqual(di.impossible_criteria(state), ())
        self.assertEqual(di.delivery_blocking_reasons(state), [])

    def test_a_negative_count_in_a_plain_dict_reads_as_unstated(self):
        """The checks are duck-typed; an unvalidated dict gets the same reading."""
        state = _state()
        state.strategy = type("Strategy", (), {})()
        state.strategy.success_metrics = []
        state.strategy.measurable_criteria = [{"required_successes": 3, "population": -1}]
        assessed = di.assess_measurable_criteria(state)
        self.assertEqual([c.status for c in assessed], [di.STATUS_NOT_MACHINE_CHECKABLE])

    def test_a_zero_count_is_still_read(self):
        criterion = MeasurableCriterion(required_successes=3, eligible_observations=0)
        self.assertEqual(criterion.eligible_observations, 0)

    def test_an_unreadable_hard_gate_fails_closed(self):
        """Unknown gate status is treated as a gate, so it cannot pass unchecked."""
        criterion = MeasurableCriterion(statement="Retention improves.", hard_gate="maybe")
        self.assertTrue(criterion.hard_gate)

    def test_a_non_list_measurable_criteria_does_not_fail_the_strategy(self):
        self.assertEqual(StrategyOutput(measurable_criteria="none").measurable_criteria, [])
        self.assertEqual(StrategyOutput(measurable_criteria=None).measurable_criteria, [])
        single = StrategyOutput(measurable_criteria={"statement": "3 of 5", "required_successes": 3, "population": 5})
        self.assertEqual(len(single.measurable_criteria), 1)


class TestReportProjectionIsPure(unittest.TestCase):
    def test_building_the_report_does_not_mutate_state(self):
        state = _monitor_state()
        before = state.model_dump(mode="json")
        di.build_decision_integrity_report(state)
        di.assess_measurable_criteria(state)
        di.assess_control_thresholds(state)
        self.assertEqual(state.model_dump(mode="json"), before)


if __name__ == "__main__":
    unittest.main()


def _dashboard_function(name: str) -> str:
    """Source of ``function name(...) { ... }`` in the dashboard, by brace matching."""
    html = (ROOT.parent / "dashboards" / "index.html").read_text(encoding="utf-8")
    start = html.index(f"function {name}(")
    depth = 0
    for index in range(html.index("{", start), len(html)):
        if html[index] == "{":
            depth += 1
        elif html[index] == "}":
            depth -= 1
            if depth == 0:
                return html[start : index + 1]
    raise AssertionError(f"unbalanced braces in {name}")


class TestDashboardHidesSectionMarkers(unittest.TestCase):
    """Review finding: the dashboard's Final report view HTML-escapes every line
    before rendering, so the generated section's comment markers appeared as
    literal "<!-- mas:deterministic-integrity-findings -->" paragraphs."""

    def _render(self, markdown: str) -> str:
        import json
        import shutil
        import subprocess

        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed; the structural test below still runs")
        script = (
            _dashboard_function("renderMarkdownBasic")
            + "\nprocess.stdout.write(renderMarkdownBasic(JSON.parse(process.argv[1])));"
        )
        result = subprocess.run(
            [node, "-e", script, json.dumps(markdown)],
            capture_output=True, text=True, encoding="utf-8", check=True, timeout=30,
        )
        return result.stdout

    def test_the_final_report_view_does_not_show_the_markers(self):
        state = _state()
        di.apply_decision_integrity(state)
        self.assertIn(di.SURFACED_SECTION_MARKER, state.report)
        html = self._render(state.report)
        self.assertIn("Deterministic integrity findings", html)
        self.assertNotIn("&lt;!--", html)
        self.assertNotIn("deterministic-integrity-findings", html)

    def test_a_comment_inside_a_code_block_is_still_shown(self):
        html = self._render("```\n<!-- literal -->\n```")
        self.assertIn("&lt;!-- literal --&gt;", html)

    def test_the_renderer_skips_comment_only_lines(self):
        """Structural, so it holds without a JavaScript runtime."""
        source = _dashboard_function("renderMarkdownBasic")
        self.assertIn(r"if (/^\s*\x3C!--.*--\x3E\s*$/.test(line)) continue;", source)
