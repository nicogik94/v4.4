"""Bounded citation identities for approved knowledge projections."""
from __future__ import annotations

import re

from cdp.citation_format import derive_knowledge_item_locator
from knowledge.retrieval import RetrievalEligibleItem
from state import KnowledgeItem


def projected_citation(
    item: KnowledgeItem, record: RetrievalEligibleItem,
) -> tuple[str, str] | None:
    """Admit only structured anchors that agree with the citation resolver.

    A locator is metadata, not an alternative channel for a free-text payload.
    Never copy a URL, a filename or an arbitrary payload locator into a marker.
    """
    if (item.item_id, item.source_id) != (record.item_id, record.source_id):
        return None
    evidence_id = item.evidence_id or item.item_id
    if not re.fullmatch(r"[\w.:-]{1,180}", evidence_id):
        return None
    locator = derive_knowledge_item_locator(item)
    payload = item.structured_payload or {}
    if len(locator) > 220:
        return None
    if payload.get("category") == "uploaded_document":
        index = payload.get("chunk_index")
        if type(index) is not int or index < 1 or locator != f"chunk={index}":
            return None
    elif payload.get("category") == "uploaded_table":
        first, last = payload.get("row_start"), payload.get("row_end")
        if type(first) is not int or type(last) is not int or not 1 <= first <= last:
            return None
        sheet = str(payload.get("sheet_name") or "").strip()
        if sheet and not re.fullmatch(r"[^\x00-\x1f\x7f\[\];|]{1,31}", sheet):
            return None
        prefix = f"sheet={sheet};" if sheet else ""
        if locator != f"{prefix}row={first}-{last}":
            return None
    elif not re.fullmatch(r"(?:chunk|page)=[1-9]\d*|rows?=[1-9]\d*-[1-9]\d*", locator):
        return None
    return evidence_id, locator
