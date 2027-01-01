"""One post-analysis projection for approved output surfaces.

The strategy is a proposal. Only the report can make a final choice. Inputs
and preliminary decisions stay intact for the operator's audit trail.
"""
from __future__ import annotations

import re

from decision_integrity import (
    DECISION_HEADINGS, comparison_hold, option_review, proposed_option, strip_surfaced_section,
)
from state import REPORT_MODE_DECISION_MEMO_PILOT_PLAN, ProjectState
from report_quality import qualify_analytical_terms, resolve_hypothesis_titles


def has_final_memo(state: ProjectState) -> bool:
    if not state.report:
        return False
    if state.comparison or (state.report_output_mode or state.report_mode) == REPORT_MODE_DECISION_MEMO_PILOT_PLAN:
        return True
    # A generated standard report has its own final choice too. Legacy
    # workspaces without a finalized report keep the technical dossier.
    return state.project_type == "strategic_audit" and state.report_output_mode == "standard"


def web_appendix(state: ProjectState) -> str:
    """Read-only attribution. Uploaded files and public citations have different provenance."""
    web = getattr(state, "web_review", None)
    if getattr(state, "confidential", True) or not web or not state.report:
        return ""
    es = (state.report_output_language or state.output_language) == "es-MX"
    lines = ["## Fuentes web · consulta en UTC" if es else "## Web sources · accessed in UTC"]
    if web.status != "cited" or not web.sources:
        lines.append("Sin citas web utilizables." if es else "No usable web citations.")
    else:
        for source in web.sources:
            # Keep untrusted headings, HTML and markdown links out of document layout.
            label = re.sub(r"[\[\]<>*_#|!\\]", " ", " ".join(source.title.split())).strip()
            lines.append(f"- {source.accessed_on} · {label or 'Web'} · <{source.url}>")
    return "\n".join(lines)


def decision_report(state: ProjectState, *, include_web=True) -> str:
    """Recheck structured controls even on a historical or imported report."""
    original = state.report or ""
    if state.comparison and original.strip():
        body = strip_surfaced_section(original)
        hold = comparison_hold(state, body)
        if hold and body.strip() != hold.strip():
            original = hold
    appendix = web_appendix(state) if include_web else ""
    if appendix and appendix not in original:
        return original.rstrip() + "\n\n" + appendix
    return original


def build_decision_brief(state: ProjectState, *, preserve_citations: bool = False) -> dict | None:
    """Keep registered marker syntax only for the client export's citation resolver."""
    from cdp.citation_format import EVIDENCE_CITATION_MARKER_REGEX
    from orchestrator import _decision_memo_headings

    report = decision_report(state, include_web=False)
    if not report.strip():
        return None
    language = state.report_output_language or state.output_language
    es = language == "es-MX"
    headings = _decision_memo_headings(language)
    sections = {}
    current = None
    for raw in report.splitlines():
        stripped = raw.strip().strip("*").strip()
        match = re.match(r"^#{1,6}\s+(.+)$", stripped)
        if match:
            current = re.sub(r"^\d+[.)]\s*", "", match[1].strip("* ")).rstrip(":").casefold()
        elif stripped and current:
            sections.setdefault(current, []).append(stripped)

    def public(text):
        # Leave the full technical appendix in the downloaded report.
        text = qualify_analytical_terms(resolve_hypothesis_titles(text, state))
        if es:
            text = text.replace("EVSI (expected value of sample information)", "EVSI (valor esperado de la información muestral)")
        text = re.sub(r"\*\*|__|^\s*[-*]\s+", "", text, flags=re.M)
        text = re.sub(r"\[(?:evidence|evidencia|item_id)\s*[:=][^\]]*\]", "", text, flags=re.I)
        text = re.sub(
            r"\b(?:[a-z_]+_[a-f0-9]{12}|[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})\b", "",
            text, flags=re.I,
        )
        text = re.sub(
            r"\b(?:DQ|SQI|Brier(?: score)?|preflight)\b(?: *[:=]? *\d+(?:[.,]\d+)?(?:/\d+|%)?)?", "",
            text, flags=re.I,
        )
        text = re.sub(
            r"\b(?:phase[_ ]\w+|classify|gauntlet|[HS]\d+)\b|"
            r"(?im:^\s*(?:hypotheses|audit|strategy|monitor|report)\s*[:·])", "", text, flags=re.I,
        )
        text = re.sub(r"\(\s*\)|\[\s*\]|[ \t]+(?=[.,])", "", text)
        return re.sub(r"[ \t]{2,}", " ", text).strip(" \t\n,;:·")

    def section(*keys):
        for key in keys:
            lines = sections.get(key.casefold())
            if lines:
                text = "\n".join(lines)
                if not preserve_citations or "[Evidence:" not in text:
                    return public(text)
                # public() removes both the marker and IDs inside it. Protect
                # complete markers from the filtered report, never raw IDs or
                # fallback strategy text. Preserve their position by the claim.
                markers = []

                def protect(match):
                    markers.append(match[0])
                    return f"\x00{len(markers) - 1}\x00"

                masked = re.sub(EVIDENCE_CITATION_MARKER_REGEX, protect, text.replace("\x00", ""))
                return re.sub(r"\x00(\d+)\x00", lambda m: markers[int(m[1])], public(masked))
        return ""

    strategy = state.strategy
    controlled = state.comparison
    choice = section(headings[1], *DECISION_HEADINGS)
    matches = bool(choice and strategy and not controlled and
                   public(strategy.executive_strategy).casefold() == choice.casefold())
    first = strategy.strategies[0] if matches and strategy.strategies else None
    risks = section("Riesgos", "Risks", "Key risks")
    if not risks and first:
        risks = public(first.risk_if_ignored)
    if not risks and state.audit:
        risks = public("\n".join(state.audit.top_findings))
    if not choice:
        choice = ("Revisa el informe. Falta una recomendación explícita." if es else
                  "Review the report. An explicit recommendation is missing.")
    brief = {
        "recommendation": choice,
        "why": section(headings[2], "Why this is recommended", "Por qué se recomienda") or public(first.justification if first else ""),
        "change": section(headings[9], "Monitoring and kill criteria", "Monitoreo y criterios de suspensión") or public(
            strategy.reentry_check if matches else ""),
        "risks": risks or section(headings[5]),
        "next": section(headings[7], "Next steps", "Próximos pasos", "Siguientes pasos") or public(first.action if first else ""),
    }
    if not state.confidential and state.web_review:
        brief["web"] = state.web_review.model_dump(mode="json")
    if not controlled:
        return brief

    review = option_review(state)
    selection = proposed_option(state, report)
    proposed = proposed_option(state, "## Recommendation\n" + strategy.executive_strategy) if strategy else None
    if selection:
        # Operator labels (for example a supplier called H5) are not internal IDs.
        brief["recommendation"] = ("Elegir " if es else "Choose ") + selection.rstrip(".") + "."
    else:
        brief["recommendation"] = "Aplazar la decisión." if es else "Defer the decision."
    disagreement = ""
    if proposed and proposed != selection:
        disagreement = ("La propuesta inicial de " + proposed + " no es el dictamen final." if es else
                        "The initial proposal for " + proposed + " is not the final decision.")
    elif not selection and review["economics"] and review["economics"]["winner"]:
        disagreement = ("El informe no confirma el resultado económico." if es else
                        "The report does not confirm the economic result.")
    evidence = [
        {"option": public(o.name), "requirement": public(r.name), "source": public(r.evidence)}
        for o in controlled.options for r in o.requirements if r.evidence
    ]
    details = []
    for key, label in (("failed", "Descartada" if es else "Ineligible"),
                       ("pending", "Pendiente" if es else "Pending")):
        for name, conditions in review[key].items():
            details.append(f"{label} · {name} · {', '.join(conditions)}")
    if disagreement:
        details.append(disagreement)
    if controlled.owner:
        details.append(("Responsable · " if es else "Owner · ") + controlled.owner)
    details.extend(f"{e['option']} · {e['requirement']} · {e['source']}" for e in evidence)
    if not brief["change"]:
        brief["change"] = ("Revisa la decisión si cambian los requisitos o sus comprobantes." if es else
                           "Reassess if mandatory conditions or their evidence change.")
    if not brief["why"] and review["economics"]:
        brief["why"] = review["economics"]["explanation"]
    brief.update(
        selected=selection, status="proposed" if selection else "deferred",
        alternatives=[o.name for o in controlled.options if o.name != selection],
        vetoes=review["failed"], pending=review["pending"], evidence=evidence,
        owner=public(controlled.owner), disagreement=public(disagreement),
        details=public("\n".join(details)), economics=review["economics"],
    )
    return brief
