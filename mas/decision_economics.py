"""Pairwise, like-for-like cost comparison under an explicit operator objective.

Durations only disqualify late offers. Time has a monetary value exclusively
where the operator can use it, in the declared unit, once. Never exchange
currencies, invent an hourly rate, or use a rounded threshold to pick a winner.
"""
from __future__ import annotations

from decimal import Decimal, localcontext
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, Field


def _magnitude(value):
    if isinstance(value, bool) or not isinstance(value, (str, Decimal, int, float)):
        raise ValueError("Expected a nonnegative amount")
    return value


Amount = Annotated[Decimal, Field(ge=0, allow_inf_nan=False, max_digits=16, decimal_places=6), BeforeValidator(_magnitude)]
Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
Unit = Literal["hour", "day", "week"]
_UNITS = {"hour": "hora", "day": "día", "week": "semana"}


class Quote(BaseModel, extra="forbid", str_strip_whitespace=True):
    cost: Amount | None
    duration: Amount | None
    currency: Currency
    unit: Unit
    basis: Literal["total", "item", "batch", "month"] = "total"


class CostComparison(BaseModel, extra="forbid"):
    quotes: list[Quote] = Field(min_length=2, max_length=2)
    deadline: Amount | None
    currency: Currency
    unit: Unit
    usable_time: Amount | None = None
    time_value: Amount | None = None
    already_included: bool = Field(default=False, strict=True)


def amount(value, unknown="?"):
    if value is None:
        return unknown
    number = format(value, "f")
    return number.rstrip("0").rstrip(".") if "." in number else number


def compare_costs(comparison, es: bool) -> dict:
    """Return a reproducible calculation, never an instruction to execute."""
    terms = comparison.economics
    names = [option.name for option in comparison.options]
    quotes = terms.quotes
    unit = _UNITS[terms.unit] if es else terms.unit
    currency = terms.currency
    unknown = "sin confirmar" if es else "unconfirmed"
    result = dict(status="pending", winner=None, failed=[], pending=[], break_even=None,
                  net_saving=None, benefit=None, unit=terms.unit, currency=currency)
    lines = [("Menor costo neto dentro del plazo" if es else "Lowest net cost by deadline") +
             f" · {amount(terms.deadline, unknown)} ({unit})."]
    for name, q in zip(names, quotes):
        basis = {"total":"total", "item":"unidad", "batch":"lote", "month":"mes"}[q.basis] if es else q.basis
        lines.append(f"{name} · {amount(q.cost, unknown)} {q.currency}/{basis} · "
                     f"{amount(q.duration, unknown)} ({_UNITS[q.unit] if es else q.unit}).")
    flag = ("ya incluido" if es else "already included") if terms.already_included else (
        "por separado" if es else "separate")
    lines.append(("Anticipo aprovechable" if es else "Usable lead") +
                 f" · {amount(terms.usable_time, unknown)} ({unit}) × {amount(terms.time_value, unknown)} {currency}/{unit} · {flag}.")

    def finish(reason, status="pending", winner=None):
        result.update(status=status, winner=winner, explanation=reason,
                      summary="\n".join(lines) + "\n" + reason)
        return result

    if any(q.unit != terms.unit for q in quotes):
        return finish("Unifica las unidades de tiempo." if es else "Use a common time unit.")
    if terms.deadline is None:
        return finish("Confirma el plazo máximo." if es else "Confirm the deadline.")
    for name, q, option in zip(names, quotes, comparison.options):
        if any(item.status == "failed" for item in option.requirements):
            continue
        if q.duration is None:
            result["pending"].append(name)
        elif q.duration > terms.deadline:
            result["failed"].append(name)
    feasible = [o.name for o in comparison.options
                if not any(r.status == "failed" for r in o.requirements) and o.name not in result["failed"]]
    if not feasible:
        return finish("Ninguna opción es viable." if es else "No feasible option.", "infeasible")
    if result["pending"] or any(
        item.status == "unknown" for o in comparison.options if o.name in feasible for item in o.requirements
    ):
        return finish("Verifica requisitos y tiempos pendientes." if es else "Verify outstanding requirements and durations.")
    if len(feasible) == 1:
        if quotes[names.index(feasible[0])].cost is None:
            return finish("Confirma el costo de la opción viable." if es else "Confirm the feasible option's cost.")
        reason = "Única opción viable. No se atribuye valor por anticipación." if es else (
            "Only one feasible option. No credit for early completion.")
        return finish(f"{feasible[0]} · {reason}", "only_feasible", feasible[0])
    if any(q.currency != currency for q in quotes) or quotes[0].basis != quotes[1].basis:
        return finish("Unifica moneda y base de costo antes de comparar." if es else
                      "Align currencies and cost bases before comparing.")
    # A shared unit basis is not a total. Without an order quantity or a
    # horizon the premium cannot be offset against a one-time lead benefit.
    if quotes[0].basis != "total":
        return finish("Indica los costos totales para la misma cantidad y periodo." if es else
                      "Enter total costs for the same quantity and period.")
    if any(q.cost is None for q in quotes):
        return finish("Falta un costo comparable." if es else "A comparable cost is missing.")

    with localcontext() as ctx:
        ctx.prec = 48
        i, j = sorted(range(2), key=lambda k: quotes[k].duration)
        fast, slow = quotes[i], quotes[j]
        lead = slow.duration - fast.duration
        premium = fast.cost - slow.cost
        rate = terms.time_value
        useful = terms.usable_time
        result.update(lead=amount(lead), premium=amount(premium), faster=names[i] if lead else None)
        lines.append(("Ambas cumplen. Diferencia de tiempo" if es else "Both meet the deadline. Time difference") +
                     f" · {amount(lead)} ({unit}).")
        if lead and premium > 0:
            lines.append(f"{names[i]} " + ("cuesta " if es else "costs ") + f"{amount(premium)} {currency}" +
                         (" más." if es else " more."))
        if terms.already_included:
            benefit = Decimal(0)
            lines.append("El costo ya descuenta el tiempo. Se evita contarlo dos veces." if es else
                         "Cost already includes time. No additional benefit is counted.")
        elif useful is not None and useful > lead:
            return finish("El tiempo aprovechable supera el anticipo disponible." if es else
                          "Usable time exceeds the available lead.")
        elif not lead or useful == 0:
            benefit = Decimal(0)
            lines.append("Sin anticipo aprovechable." if es else "No usable lead.")
        else:
            if premium > 0 and useful is not None:
                threshold = premium / useful
                shown = amount(threshold.quantize(Decimal("0.000001")))
                result["break_even"] = shown
                relation = "≈" if Decimal(shown) * useful != premium else "="
                lines.append(("Punto de equilibrio" if es else "Break-even") +
                             f" · {amount(premium)} ÷ {amount(useful)} {relation} {shown} {currency}/{unit}.")
            if rate == 0:
                benefit = Decimal(0)
            elif useful is None or rate is None:
                if premium < 0:
                    return finish(("Menor costo sin atribuir valor al tiempo." if es else
                                   "Lower cost without any credit for time."), "dominant", names[i])
                return finish("Confirma el tiempo aprovechable y su valor por unidad." if es else
                              "Confirm usable time and its value per unit.")
            else:
                benefit = useful * rate
                lines.append(("Beneficio del anticipo" if es else "Lead benefit") +
                             f" · {amount(useful)} × {amount(rate)} = {amount(benefit)} {currency}.")
        net = benefit - premium
        result.update(benefit=amount(benefit), net_saving=amount(abs(net)))
        if net == 0:
            return finish("Empate en costo neto. Hace falta otro criterio." if es else
                          "Net costs tie. Another criterion is needed.", "tie")
        better = names[i if net > 0 else j]
        reason = "Ventaja neta" if es else "Net cost advantage"
        return finish(f"{reason} · {better} · {amount(abs(net))} {currency}.", "ranked", better)
