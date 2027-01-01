"""Independent examples for deadline, value and benefit accounting."""
from decimal import Decimal
import pytest
from pydantic import ValidationError

import decision_integrity as integrity
from decision_economics import compare_costs
from state import DecisionComparison, ProjectState
from tests.test_required_conditions import comparison, proposal
from tests.test_light_flow import project, review, setup_light, submit


def terms(**changes):
    return dict(
        quotes=[
            dict(cost=10600, duration=12, currency="MXN", unit="day"),
            dict(cost=10000, duration=14, currency="MXN", unit="day"),
        ], deadline=14, currency="MXN", unit="day", usable_time=2, time_value=0,
    ) | changes


def evaluate(raw):
    return compare_costs(DecisionComparison(**comparison(), economics=raw), True)


@pytest.mark.parametrize(("change", "winner", "status"), [
    (dict(deadline=11), None, "infeasible"), (dict(deadline=12), "Norte", "only_feasible"),
    (dict(deadline=14), "Sur", "ranked"), (dict(time_value=300), None, "tie"),
    (dict(time_value="299.999999"), "Sur", "ranked"),
    (dict(time_value="300.000001"), "Norte", "ranked"),
    (dict(time_value=400, already_included=True), "Sur", "ranked"),
    (dict(time_value=400, usable_time=0), "Sur", "ranked"),
    (dict(time_value=400, usable_time=1), "Sur", "ranked"),
    (dict(time_value=400, usable_time=3), None, "pending"),
    (dict(time_value=400, usable_time=None), None, "pending"),
    (dict(time_value=None), None, "pending"),
    (dict(deadline=None), None, "pending"),
])
def test_decision_boundaries(change, winner, status):
    output = evaluate(terms(**change))
    assert (output["winner"], output["status"]) == (winner, status)


def test_break_even_uses_only_reusable_time_and_never_rounded_rate():
    result = evaluate(terms(time_value=350))
    assert (result["break_even"], result["benefit"], result["net_saving"]) == ("300", "700", "100")
    reduced = evaluate(terms(time_value=350, usable_time=1))
    assert (reduced["break_even"], reduced["net_saving"]) == ("600", "250")
    assert evaluate(terms(usable_time=0))["break_even"] is None
    data = terms(usable_time=3, time_value="0.333333", deadline=15)
    data["quotes"][1].update(cost=10599, duration=15)
    result = evaluate(data)
    assert result["winner"] == "Sur" and result["net_saving"] == "0.000001"
    data["quotes"].reverse()
    assert evaluate(data)["winner"] == "Norte"


@pytest.mark.parametrize("change", [
    {"cost":None}, {"duration":None}, {"unit":"hour"}, {"currency":"CAD"}, {"basis":"item"},
])
def test_no_silent_currency_scope_or_time_conversion(change):
    data = terms()
    data["quotes"][0].update(change)
    assert evaluate(data)["winner"] is None


@pytest.mark.parametrize("basis", ["item", "batch", "month"])
def test_unit_premiums_cannot_be_subtracted_from_a_total_time_benefit(basis):
    data = terms(time_value=4)
    for q, price in zip(data["quotes"], (106, 100)):
        q.update(basis=basis, cost=price)
    result = evaluate(data)
    assert result["status"] == "pending" and result["winner"] is None
    assert result["benefit"] is result["net_saving"] is result["break_even"] is None
    assert "total" in result["explanation"]
    state = ProjectState(comparison=comparison() | {"economics": data},
                         output_language="es-MX", report=proposal("Norte"))
    integrity.apply_decision_integrity(state)
    assert "Aplazar la decisión." in state.report and "Contratar Norte" not in state.report

    # Only the operator knows the quantity or horizon. Here it is 100.
    for q in data["quotes"]:
        q.update(basis="total", cost=q["cost"] * 100)
    result = evaluate(data)
    assert (result["winner"], result["benefit"], result["net_saving"]) == ("Sur", "8", "592")


@pytest.mark.parametrize("value", [True, "-1", "NaN", Decimal("Infinity"), "0.1234567", "1,000"])
def test_invalid_and_unsafe_amounts(value):
    with pytest.raises(ValidationError):
        evaluate(terms(time_value=value))


def test_mandatory_failure_precedes_price_and_order():
    entry = comparison("failed") | {"economics": terms(time_value=1800)}
    state = ProjectState(comparison=entry, output_language="es-MX", report=proposal("Norte"))
    assert integrity.option_review(state)["economics"]["winner"] == "Sur"
    integrity.apply_decision_integrity(state)
    assert "Aplazar la decisión." in state.report and "Contratar Norte" not in state.report


def test_review_calculation_changes_and_disagreement(project):
    client, path, sdk = project
    sdk.outputs["report"] = proposal("Norte")
    fields = comparison() | {"economics": terms(time_value=200)}
    assert client.patch(path+"/input", json={"comparison": fields}).is_success
    info = review(client, path)
    assert "300 MXN/día" in info["comparison"]
    data = submit(client, path, info["review"])
    assert data["economics"]["winner"] == "Sur"
    assert data["result"]["recommendation"] == "Aplazar la decisión."
    assert "Contratar Norte" not in client.get(path+"/report").json()["report"]
    fields["economics"]["time_value"] = 400
    assert client.patch(path+"/input", json={"comparison": fields}).is_success
    data = submit(client, path, review(client, path)["review"])
    assert data["result"]["recommendation"] == "Elegir Norte."
    assert data["economics"]["net_saving"] == "200"
    assert "300 MXN/día" in client.get(path+"/report").json()["report"]
