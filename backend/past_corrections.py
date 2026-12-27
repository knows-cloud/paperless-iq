"""Earlier corrections of the user on related documents in the analysis prompt (D-51)."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import String, func, or_, select

from backend.database import AsyncSessionLocal
from backend.entity_hints import EntityHints
from backend.orm_models import SuggestionFeedbackORM
from backend.similar_examples import custom_values, entity_shortlists, one_line
from backend.vectors import SimilarDocument

logger = logging.getLogger(__name__)

HEADING = "Earlier corrections by the user"
_MAX_CORRECTIONS = 5
# Titles of other documents must not flood the prompt.
_MAX_VALUE_CHARS = 120


def _quoted(value: object) -> str:
    return "none" if value in (None, "", []) else f'"{one_line(value)[:_MAX_VALUE_CHARS]}"'


def _change(before: object, after: object) -> str:
    return f"suggested {before}, user set {after}"


def _line(
    row: SuggestionFeedbackORM,
    offered: Mapping[str, Sequence[str]],
    excluded: Mapping[str, frozenset[str]],
    definitions: Mapping[str, Mapping[str, Any]],
) -> str | None:
    """``row`` as a prompt line, or None if nothing of it may be offered anymore.

    Only values that still exist are offered: a merged or excluded entity must not come back.
    """
    field, before, after = row.field, row.suggested, row.applied
    if field == "title":
        return f"title: {_change(_quoted(before), _quoted(after))}"
    if field == "custom_fields":
        old, new = (custom_values(v if isinstance(v, dict) else {}, definitions) for v in (before, after))
        removed, added = [p for p in old if p not in new], [p for p in new if p not in old]
        if not removed and not added:
            return None
        return f"custom fields: {_change(', '.join(removed) or 'none', ', '.join(added) or 'none')}"
    hidden = excluded.get(field, frozenset())
    if field == "tags":
        old_tags, new_tags = (v if isinstance(v, list) else [] for v in (before, after))
        removed = [_quoted(t) for t in old_tags if t not in new_tags and t not in hidden]
        added = [_quoted(t) for t in new_tags if t not in old_tags and t in offered["tags"]]
        parts = [f"{verb} {', '.join(tags)}" for verb, tags in (("removed", removed), ("added", added)) if tags]
        return f"tags: user {'; '.join(parts)}" if parts else None
    if before in hidden or (after not in (None, "") and after not in offered[field]):
        return None
    return f"{field.replace('_', ' ')}: {_change(_quoted(before), _quoted(after))}"


async def past_corrections_block(  # noqa: PLR0913, PLR0917 - data the analyzer has already loaded
    doc_meta: Mapping[str, Any],
    similar: Sequence[SimilarDocument],
    id_maps: Mapping[str, Mapping[int, str]],
    hints: Mapping[str, EntityHints],
    storage_paths: Sequence[str],
    custom_field_defs: Sequence[Mapping[str, Any]],
    inbox_tag_id: int | None,
) -> str:
    """The prompt section with the latest corrections for related documents, or "".

    Related: a neighbour in ``similar``, or a suggestion with the correspondent or document
    type this document has or its neighbours vote for. Never the document itself, whose
    approved values would hand the evaluation its answer.
    """
    feedback = SuggestionFeedbackORM
    _, voted_correspondents, voted_types = entity_shortlists(similar, (), (), ())
    related = [feedback.document_id.in_([d.document_id for d in similar])]
    for kind, voted in (("correspondent", voted_correspondents), ("document_type", voted_types)):
        current = id_maps.get(kind, {}).get(doc_meta.get(kind) or 0)
        if names := voted[:1] + ([current] if current else []):
            # A JSON column does not compare with plain strings; json_extract yields the stored name.
            values = (func.json_extract(c, "$", type_=String) for c in (feedback.suggested, feedback.applied))
            same = select(feedback.suggestion_id).where(feedback.field == kind, or_(*(v.in_(names) for v in values)))
            related.append(feedback.suggestion_id.in_(same))
    query = (
        select(feedback)
        .where(feedback.changed.is_(True), feedback.document_id != (doc_meta.get("id") or 0), or_(*related))
        .order_by(feedback.id.desc())  # newest first; the same rows give the same prompt
    )
    inbox = id_maps.get("tag", {}).get(inbox_tag_id or 0)
    offered: dict[str, Sequence[str]] = {"storage_path": storage_paths}
    excluded: dict[str, frozenset[str]] = {}
    for field, kind in (("tags", "tag"), ("correspondent", "correspondent"), ("document_type", "document_type")):
        kind_hints = hints.get(kind, EntityHints())
        offered[field] = kind_hints.offered(list(id_maps.get(kind, {}).values()))
        excluded[field] = kind_hints.excluded
    # The inbox tag is workflow, not filing.
    if inbox:
        offered["tags"] = [t for t in offered["tags"] if t != inbox]
        excluded["tags"] |= {inbox}

    definitions = {d["name"]: d for d in custom_field_defs}
    # A broken row or database must not fail the analysis: feedback values are not validated.
    try:
        async with AsyncSessionLocal() as db:
            rows = (await db.scalars(query)).all()
        lines = [line for row in rows if (line := _line(row, offered, excluded, definitions))]
    except Exception:
        logger.warning("Failed to load earlier corrections; proceeding without them.", exc_info=True)
        return ""
    # Distinct lines: one repeated mistake must not fill the block.
    latest = list(dict.fromkeys(lines))[:_MAX_CORRECTIONS]
    if not latest:
        return ""
    intro = f"{HEADING} on related documents (newest first). Do not repeat these mistakes where they apply:"
    return "\n".join([intro, *(f"- {line}" for line in latest)])
