"""The operator owns mandatory conditions. A model cannot waive them."""
import pytest
from pydantic import ValidationError

import decision_integrity as integrity
from delivery_readiness import build_delivery_review_readiness
from state import DecisionComparison, ProjectState
from state_coherence import effective_input_sha256
from tests.test_light_flow import project, review, setup_light, submit


def comparison(status="met"):
    return {
        "options": [
            {"name": "Norte", "requirements": [
                {"name": "Acceso antes del lunes", "status": status, "evidence": "Acta de prueba"},
            ]},
            {"name": "Sur", "requirements": [{"name": "Acceso antes del lunes", "status": "met"}]},
        ],
        "owner": "Coordinación",
    }


def proposal(name):
    return f"## Recomendación\nElegir {name}.\n\n## Siguientes acciones\nContratar {name}."


@pytest.mark.parametrize("status,allowed", [("met", True), ("failed", False), ("unknown", False)])
def test_identical_recommendation_different_condition(status, allowed):
    state = ProjectState(output_language="es-MX", comparison=comparison(status), report=proposal("Norte"))
    before = effective_input_sha256(state)
    integrity.apply_decision_integrity(state)
    first = state.report
    assert ("Elegir Norte." in first) is allowed
    assert ("Contratar Norte." in first) is allowed
    if not allowed:
        assert "Aplazar la decisión." in first and "Acceso antes del lunes" in first
        assert "Acta de prueba" in first and "Coordinación" in first
        with pytest.raises(integrity.DecisionIntegrityError):
            integrity.require_decision_integrity(state)
    integrity.apply_decision_integrity(state)
    assert first == state.report
    state.comparison = None
    assert before != effective_input_sha256(state)


def test_a_failure_only_excludes_its_own_option_and_is_rechecked():
    state = ProjectState(output_language="es-MX", comparison=comparison("failed"), report=proposal("Sur"))
    integrity.apply_decision_integrity(state)
    assert state.report == proposal("Sur")
    assert integrity.option_review(state)["eligible"] == ["Sur"]
    assert not integrity.delivery_blocking_reasons(state)
    state.comparison.options[1].requirements[0].status = "failed"
    assert integrity.delivery_blocking_reasons(state)
    assert build_delivery_review_readiness("example", state).status == "blocked_for_review"
    integrity.apply_decision_integrity(state)
    assert "Elegir Sur." not in state.report and "Contratar" not in state.report


def test_malformed_choices_and_untagged_projects():
    for malformed in ("No evidence", proposal("Norte") + "\n" + proposal("Sur"), proposal("Otra")):
        state = ProjectState(output_language="es-MX", comparison=comparison(), report=malformed)
        integrity.apply_decision_integrity(state)
        assert "Aplazar la decisión." in state.report
    plain = ProjectState(report="Original proposal")
    assert not integrity.comparison_prompt(plain, "report")
    integrity.apply_decision_integrity(plain)
    assert plain.report == "Original proposal"
    with pytest.raises(ValidationError):
        DecisionComparison(options=[{"name": " Norte "}, {"name": "norte"}])
    with pytest.raises(ValidationError):
        DecisionComparison.model_validate(comparison("probably"))
    plain.comparison = DecisionComparison.model_validate(comparison())
    assert not integrity.comparison_prompt(plain, "classify")


def test_operator_review_and_persistent_veto(project):
    client, path, sdk = project
    sdk.outputs["report"] = proposal("Norte")
    previous = review(client, path)
    assert client.patch(path + "/input", json={"comparison": comparison("failed")}).is_success
    refused = client.post(path + "/run", headers={"X-V4-Review": previous["review"]})
    assert not refused.is_success and not sdk.calls
    data = review(client, path)
    assert "No cumple" in data["comparison"]
    completed = submit(client, path, data["review"])
    assert completed["complete"] and "Aplazar" in completed["result"]["recommendation"]
    assert data["comparison"] in sdk.prompts[4] and data["comparison"] in sdk.prompts[7]
    assert all("Acta de prueba" not in p for i, p in enumerate(sdk.prompts) if i not in (4, 7))
    assert "Contratar Norte" not in client.get(path + "/report").json()["report"]
    assert client.get(path + "/state").json()["comparison"] == DecisionComparison.model_validate(
        comparison("failed")
    ).model_dump(mode="json")
    edited = client.patch(path + "/input", json={"comparison": comparison()})
    assert edited.is_success and "report" in edited.json()["invalidated_phases"]
    assert client.get(path + "/export/pdf").status_code == 409
    assert submit(client, path, review(client, path)["review"])["result"]["recommendation"] == "Elegir Norte."
