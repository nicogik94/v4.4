"""Consistent final choices across persistence, display and downloaded deliverables."""
from io import BytesIO

from docx import Document
from pypdf import PdfReader
import pytest

from decision_brief import build_decision_brief, decision_report
from decision_integrity import apply_decision_integrity
from exporters import (
    build_client_dossier_markdown, build_machine_archive_payload,
    build_operator_dossier_markdown, operator_current_recommendation,
)
from overview import build_operator_overview
from state import ProjectState
from tests.test_light_flow import project, review, setup_light, submit
from tests.test_required_conditions import comparison, proposal


@pytest.mark.parametrize("condition,choice,final", [
    ("failed", "Norte", "Aplazar la decisión."),
    ("failed", "Sur", "Elegir Sur."),
    ("unknown", "Sur", "Aplazar la decisión."),
    ("met", "Norte", "Elegir Norte."),
])
def test_same_decision_everywhere(project, condition, choice, final):
    client, path, sdk = project
    sdk.outputs["strategy"]["executive_strategy"] = "Elegir Norte."
    sdk.outputs["report"] = proposal(choice) + "\n\n## Por qué se recomienda\nLa oferta cumple."
    assert client.patch(path + "/input", json={"comparison": comparison(condition)}).is_success
    assert client.get(path + "/state").json()["decision"] is None
    result = submit(client, path, review(client, path)["review"])["result"]
    assert result == client.get("/light" + path).json()["result"]
    saved = client.get(path + "/state").json()
    raw = client.get(path + "/report").json()
    assert saved["decision"] == raw["decision"] == result
    assert result["owner"] == "Coordinación" and result["change"]
    assert result["evidence"][0]["source"] == "Acta de prueba"
    assert result["recommendation"] == final
    assert bool(result["vetoes"]) == (condition == "failed")
    assert bool(result["pending"]) == (condition == "unknown")
    assert bool(result["disagreement"]) == (final != "Elegir Norte.")
    assert result["selected"] == (None if "Aplazar" in final else choice)
    assert ("Contratar" in result["next"]) == ("Aplazar" not in final)
    state = ProjectState.model_validate(saved)
    prior = state.model_dump(mode="json")
    word = Document(BytesIO(client.get(path + "/export/docx").content))
    pdf = PdfReader(BytesIO(client.get(path + "/export/pdf").content))
    archive = build_machine_archive_payload(state)
    assert archive["project_state.json"]["decision"] == result
    assert build_operator_overview(state).current_recommendation == operator_current_recommendation(state) == final
    for text in (
        "\n".join(p.text for p in word.paragraphs),
        "\n".join(p.extract_text() for p in pdf.pages), raw["report"], archive["report.md"],
        build_client_dossier_markdown(state), build_operator_dossier_markdown(state),
    ):
        assert final in text
        if final != "Elegir Norte.":
            assert "Elegir Norte." not in text and "Contratar Norte." not in text
    assert state.model_dump(mode="json") == prior


def test_contradictory_action_cannot_override_a_veto():
    state = ProjectState(output_language="es-MX", comparison=comparison("failed"),
                         report=proposal("Sur") + "\n- Contratar Norte.")
    assert "Aplazar" in decision_report(state)
    assert build_decision_brief(state)["status"] == "deferred"
    assert "Contratar Norte" in state.report  # the read-only projection did not mutate the archive
    apply_decision_integrity(state)
    assert "Contratar Norte" not in state.report


def test_english_and_absent_report():
    state = ProjectState(comparison=comparison("failed"))
    assert build_decision_brief(state) is None
    state.report = "## Recommendation\nChoose Sur.\n## Next actions\nCall the owner."
    data = build_decision_brief(state)
    assert data["selected"] == "Sur" and data["next"] == "Call the owner."
    assert data["vetoes"] and data["change"] and data["status"] == "proposed"
    state.report = "## Recommendation\nChoose Norte."
    assert build_decision_brief(state)["recommendation"] == "Defer the decision."


def test_an_operator_option_code_is_not_a_phase_id():
    entry = comparison()
    entry["options"][0]["name"] = "H5"
    state = ProjectState(comparison=entry, output_language="es-MX", report=proposal("H5"))
    assert build_decision_brief(state)["recommendation"] == "Elegir H5."


@pytest.mark.parametrize("mode,title", [
    ("standard", "Ruta recomendada"),
    ("decision_memo_pilot_plan", "Recomendación"),
])
def test_final_output_supersedes_the_proposal_without_structured_options(project, mode, title):
    client, path, sdk = project
    assert client.patch(path + "/input", json={"report_mode": mode}).is_success
    sdk.outputs["strategy"]["executive_strategy"] = "Elegir Rotativa."
    sdk.outputs["strategy"]["strategies"][0]["action"] = "Contratar Rotativa."
    sdk.outputs["report"] = (f"# {title}\nElegir Offset.\n\n# Por qué se recomienda\nMenor costo."
                             "\n\n# Riesgos\nMuestra pendiente.")
    result = submit(client, path, review(client, path)["review"])["result"]
    raw = client.get(path + "/report").json()
    assert raw["decision"] == result and result["recommendation"] == "Elegir Offset."
    assert not result["next"] and "Rotativa" not in str(result)
    saved = ProjectState.model_validate(client.get(path + "/state").json())
    assert saved.strategy.executive_strategy == "Elegir Rotativa."
    assert build_operator_overview(saved).current_recommendation == "Elegir Offset."
    word = Document(BytesIO(client.get(path + "/export/docx").content))
    pdf = PdfReader(BytesIO(client.get(path + "/export/pdf").content))
    for text in (raw["report"], "\n".join(p.text for p in word.paragraphs),
                 "\n".join(p.extract_text() for p in pdf.pages)):
        assert "Elegir Offset." in text and "Rotativa" not in text


def test_standard_comparison_has_one_heading_and_one_choice():
    from decision_integrity import comparison_prompt

    state = ProjectState(output_language="es-MX", comparison=comparison("failed"),
                         report="# Ruta recomendada\nElegir Sur.\n\n# Siguientes pasos\nRevisar calendario.")
    assert "'# Ruta recomendada'" in comparison_prompt(state, "report")
    assert build_decision_brief(state)["selected"] == "Sur"
    assert build_decision_brief(state)["next"] == "Revisar calendario."
    state.report = "| Recomendación | Elegir Norte. |\n\n" + state.report
    assert build_decision_brief(state)["status"] == "deferred"
    state.report = "# Recomendación\nElegir Norte.\n\n# Ruta recomendada\nElegir Sur."
    assert build_decision_brief(state)["status"] == "deferred"
