"""A completed analysis, a passing gate, and a well-founded decision are distinct."""
from pathlib import Path

import pytest

import api
from decision_quality import authoritative_dq
from exporters import build_client_dossier_markdown, _render_client_report
from monitoring_templates import monitoring_template_cell_rows
from report_quality import client_simplify_text, normalize_export_text, resolve_hypothesis_titles
from state import Hypothesis, ProjectState
from tests.test_exporters import (
    make_client_language_polish_state, make_monitoring_xlsx_polish_state, make_sparse_growth_state,
)
from tests.test_light_flow import project, review, setup_light, submit
from tests.test_workflow_runner import make_completed_state
from tools.scoring import check_gate, record_gate_confidence


def test_gate_records_actual_checks_after_edit_and_does_not_carry_stale_scores():
    state = make_completed_state("firing")
    state.phase_confidence["classify"] = 1.0
    state.classify.bf = 10
    state.classify.dq = [10, 10, 10, 10]
    api._finalize_phase_output_edit(state, "classify")
    gate = check_gate(state, "classify")
    assert not gate["passed"] and len(gate["blocking"]) == 2
    assert state.phase_confidence["classify"] == gate["confidence"] == pytest.approx(5 / 7)
    state.classify.bf = 11
    state.classify.dq = [15] * 4
    api._finalize_phase_output_edit(state, "classify")
    assert check_gate(state, "classify") == {"passed": True, "blocking": [], "confidence": 1.0}
    api._finalize_phase_output_edit(state, "sqi")
    assert state.phase_confidence["sqi"] is None
    record_gate_confidence(state, "gauntlet", failed=True)
    assert state.phase_confidence["gauntlet"] is None
    assert check_gate(state, "gauntlet")["confidence"] is None
    record_gate_confidence(state, "strategy", failed=True)
    assert state.phase_confidence["strategy"] == 0


def test_recorded_quality_round_trip_and_dashboard(project):
    client, path, sdk = project
    assert client.get(path + "/state").json()["recorded_dq"]["total"] is None
    sdk.outputs["classify"]["dq"] = [20, 15, 14, 17]
    assert submit(client, path, review(client, path)["review"])["complete"]
    saved = client.get(path + "/state").json()
    recorded = saved["recorded_dq"]
    assert recorded == authoritative_dq(ProjectState.model_validate(saved)).as_dict()
    assert recorded["total"] == 66 and recorded["source"] == "classify.dq"
    assert saved["phase_confidence"]["sqi"] is None and saved["phase_confidence"]["gauntlet"] is None
    dashboard = (Path(__file__).parents[2] / "dashboards/index.html").read_text(encoding="utf-8")
    assert "fs?.recorded_dq" in dashboard and "fs?.dq || {}" not in dashboard
    assert "dq.total" in dashboard and "dq.components.join" in dashboard and "if (v == null)" in dashboard


def test_titles_follow_the_actual_project_and_do_not_mutate_sources():
    for make in (make_client_language_polish_state, make_monitoring_xlsx_polish_state):
        state = make()
        state.hypotheses = [Hypothesis(id="H5", text="Clay shrinkage after firing"),
                            Hypothesis(id="H9", text="Crate compression")]
        before = state.model_dump(mode="json")
        output = (_render_client_report(state) if make == make_client_language_polish_state
                  else str(monitoring_template_cell_rows(state, audience="client")))
        assert "Clay shrinkage after firing" in output and "Crate compression" in output
        assert "technical feasibility check" not in output
        assert "hypothesis 19" == resolve_hypothesis_titles("hypothesis 19", state)
        assert state.model_dump(mode="json") == before
    assert resolve_hypothesis_titles("Hipótesis 5", state) == "“Clay shrinkage after firing”"


def test_evidence_plan_is_case_specific_and_keeps_a_supplied_plan():
    state = make_client_language_polish_state()
    state.hypotheses = [Hypothesis(id="H1", text="Temperature affects yield", signal="Kiln readings")]
    first = build_client_dossier_markdown(state)
    assert "Kiln readings" in first and "stakeholder interviews" not in first
    state.hypotheses[0].signal = "Pallet returns"
    second = build_client_dossier_markdown(state)
    assert "Pallet returns" in second and "Kiln readings" not in second
    state.report += "\n## Sprint 0 Evidence Pack Required\nCheck only the signed register."
    explicit = build_client_dossier_markdown(state)
    assert explicit.count("Check only the signed register.") == 1
    assert "Pallet returns" not in explicit


def test_supplied_sprint_plan_replaces_fallback_even_when_rebuilding_sparse_reports():
    from exporters import _project_evidence_plan
    from tests.test_document_citation_exports import export_text

    state = make_sparse_growth_state()
    state.report += (
        "\n## Sprint 0 Evidence Pack Required\nCheck the signed register.\n"
        "\n| Evidence Item | Why It Is Needed | Decision It Validates | Owner Role | Expected Output |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| Dispatch log | Verify transfers | Stock order | Buyer | Register A17 |\n"
        "| Delivery slips | Verify arrival | Replenishment | Seller | Receipt B28 |\n\n"
        "### Validation details\nCompare the two totals.\n"
        "## Internal notes\nHIDDENPLAN995.\n"
        "## Limits\nOutside the plan.\n"
    )
    original = state.model_dump_json()
    supplied = _project_evidence_plan(state, growth=True)
    assert "Check the signed register." in supplied and "Compare the two totals." in supplied
    assert "Outside the plan" not in supplied and "HIDDENPLAN995" not in supplied
    for profile in ("client_dossier", "report"):
        for fmt in ("docx", "pdf"):
            text = export_text(state, profile, fmt)
            assert text.count("Check the signed register.") == 1
            assert text.count("Register A17") == text.count("Receipt B28") == 1
            assert text.count("Compare the two totals.") == 1
            assert "HIDDENPLAN995" not in text
            assert "billing/product metric reconciliation" not in text
    assert state.model_dump_json() == original


def test_private_or_empty_plan_still_uses_the_case_specific_fallback():
    state = make_sparse_growth_state()
    state.report += (
        "\n## Internal notes\n### Sprint 0 Evidence Pack Required\nHIDDENPLAN771.\n"
        "## Sprint 0 Evidence Pack Required\n\n## Limits\nAnother topic.\n"
    )
    output = build_client_dossier_markdown(state)
    assert "HIDDENPLAN771" not in output
    assert "cohort retention curves" in output


def test_repeated_sprint_plan_keeps_distinct_instructions_without_copying_identical_ones():
    state = make_sparse_growth_state()
    first = "\n## Sprint 0 Evidence Pack Required\nReconcile the records."
    state.report += first + first + "\n## Sprint 0 Evidence Pack Required\nVerify signed receipts."
    output = build_client_dossier_markdown(state)
    assert output.count("Reconcile the records.") == output.count("Verify signed receipts.") == 1


def test_sample_size_does_not_prove_significance_and_terms_are_explained_once():
    raw = "DQ 60. RPN (risk priority score). EVSI is positive. A sample of n=8 is statistically meaningful."
    text = client_simplify_text(raw)
    assert "decision quality indicator" in text and "evidence quality signal" not in text
    assert text.count("risk priority score") == 1
    from report_quality import qualify_analytical_terms
    assert qualify_analytical_terms("RPN RPN RPN 48") == "RPN 48"
    assert qualify_analytical_terms("RPN 48 and RPN 51") == "RPN 48 and RPN 51"
    assert normalize_export_text("RPN RPN RPN 48", audience="operator").strip() == "RPN=48, provisional risk estimate"
    assert normalize_export_text("RPN 48 and RPN 51", audience="operator") == (
        "RPN=48, provisional risk estimate and RPN=51, provisional risk estimate"
    )
    assert "statistically meaningful" not in text and "exploratory" in text and "n=8" in text
    assert normalize_export_text(text).count("expected value of sample information") == 1
    assert "statistically meaningful" in normalize_export_text("n=80 is statistically meaningful.")
    assert "not statistically meaningful" in normalize_export_text("n=8 is not statistically meaningful.")
    assert "exploratorio" in normalize_export_text("Con n=8, es estadísticamente significativo.")
    assert "significant" in normalize_export_text("n=8 was statistically significant (p=0.03).")
    assert "no es estadísticamente significativo" in normalize_export_text("n=8 no es estadísticamente significativo.")
    assert "n=80 is statistically meaningful" in normalize_export_text("n=8. n=80 is statistically meaningful.")
