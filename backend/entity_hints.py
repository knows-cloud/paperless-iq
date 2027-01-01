"""Grooming descriptions and exclusions of entities in the analysis prompt (D-48)."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from sqlalchemy import select

from backend.database import AsyncSessionLocal
from backend.llm_output import select_option_labels
from backend.models import MetadataSuggestion, PaperlessIQConfig
from backend.orm_models import EntityDescriptionORM
from backend.similar_examples import one_line
from backend.vectors import SimilarDocument

logger = logging.getLogger(__name__)

_MAX_DESCRIPTION_CHARS = 120
_SEPARATOR = " — "


@dataclass(frozen=True, slots=True)
class EntityHints:
    """What grooming knows about the entities of one type, by their Paperless name."""

    excluded: frozenset[str] = frozenset()
    descriptions: Mapping[str, str] = field(default_factory=dict[str, str])

    def offered(self, names: Sequence[str]) -> list[str]:
        return [name for name in names if name not in self.excluded]

    def available_lines(self, label: str, names: Sequence[str]) -> list[str]:
        """The "Available:" entry for ``names``: one line, or a list if any has a description."""
        if not any(name in self.descriptions for name in names):
            return [f"  {label}: {', '.join(names)}"] if names else []
        heading = f'  {label} (text after "{_SEPARATOR.strip()}" describes an entry and is not part of its name):'
        return [heading] + [
            f"    - {name}{_SEPARATOR}{self.descriptions[name]}" if name in self.descriptions else f"    - {name}"
            for name in names
        ]

    def bare_name(self, value: str) -> str:
        """``value`` without the description, if the model copied a whole list entry."""
        # Compare whole entries: names and descriptions may contain the separator themselves.
        return next((n for n, d in self.descriptions.items() if value == f"{n}{_SEPARATOR}{d}"), value)


async def load_entity_hints(
    config: PaperlessIQConfig, id_maps: Mapping[str, Mapping[int, str]]
) -> dict[str, EntityHints]:
    """Hints per entity type of ``id_maps`` (``{type: {id: name}}``).

    Empty while grooming is off, and if the Library cannot be read.
    """
    nothing = {kind: EntityHints() for kind in id_maps}
    if not config.grooming_enabled:
        return nothing
    try:
        async with AsyncSessionLocal() as db:
            # Only these columns: whole rows would load every embedding on each analysis.
            columns = (
                EntityDescriptionORM.entity_type,
                EntityDescriptionORM.entity_id,
                EntityDescriptionORM.description,
                EntityDescriptionORM.excluded,
            )
            rows = (await db.execute(select(*columns))).all()
    except Exception:
        logger.warning("Failed to load entity descriptions; proceeding without them.", exc_info=True)
        return nothing

    excluded: dict[str, set[str]] = {kind: set() for kind in id_maps}
    descriptions: dict[str, dict[str, str]] = {kind: {} for kind in id_maps}
    # The Library shows the inbox tag as always excluded, without storing that.
    if inbox := id_maps.get("tag", {}).get(config.inbox_tag_id or 0):
        excluded["tag"].add(inbox)
    for row in rows:
        # By ID: the stored name snapshot is stale after a rename in Paperless.
        name = id_maps.get(row.entity_type, {}).get(row.entity_id)
        if name is None:
            continue
        if row.excluded:
            excluded[row.entity_type].add(name)
        elif description := one_line(row.description or "")[:_MAX_DESCRIPTION_CHARS].rstrip():
            descriptions[row.entity_type][name] = description
    return {kind: EntityHints(frozenset(excluded[kind]), descriptions[kind]) for kind in id_maps}


def available_section(
    hints: Mapping[str, EntityHints],
    listed: tuple[Sequence[str], Sequence[str], Sequence[str]],
    storage_paths: Sequence[str],
    custom_field_defs: Sequence[Mapping[str, Any]],
) -> str:
    """The "Available:" prompt section, or "" if there is nothing to list.

    ``listed`` holds the names of tags, correspondents and document types to offer.
    """
    tags, correspondents, document_types = listed
    lines = (
        hints["tag"].available_lines("Tags", tags)
        + hints["correspondent"].available_lines("Correspondents", correspondents)
        + hints["document_type"].available_lines("Document types", document_types)
    )
    if storage_paths:
        lines.append(f"  Storage paths: {', '.join(storage_paths)}")
    if custom_field_defs:
        cf_parts: list[str] = []
        copy_rule = False
        for cf in custom_field_defs:
            kind = cf["data_type"]
            if kind == "select" and (labels := select_option_labels(cf)):
                kind += ", one of: " + " | ".join(f'"{label}"' for label in labels)
                copy_rule = True
            cf_parts.append(f"{cf['name']} ({kind})")
        lines.append(f"  Custom fields: {', '.join(cf_parts)}")
        if copy_rule:
            lines.append("  For a select field, copy one option exactly as written; leave the field out if none fits.")
    return "Available:\n" + "\n".join(lines) if lines else ""


def strip_descriptions(suggestion: MetadataSuggestion, hints: Mapping[str, EntityHints]) -> MetadataSuggestion:
    """Names only, where the model answered with a whole "name — description" entry."""
    if not hints:
        return suggestion
    update: dict[str, Any] = {"tags": [hints["tag"].bare_name(tag) for tag in suggestion.tags]}
    if suggestion.correspondent:
        update["correspondent"] = hints["correspondent"].bare_name(suggestion.correspondent)
    if suggestion.document_type:
        update["document_type"] = hints["document_type"].bare_name(suggestion.document_type)
    return suggestion.model_copy(update=update)


def without_excluded(
    documents: Sequence[SimilarDocument], hints: Mapping[str, EntityHints]
) -> list[SimilarDocument]:
    """``documents`` without excluded entities, so examples and votes do not offer them either."""
    tags, correspondents, types = (hints[kind].excluded for kind in ("tag", "correspondent", "document_type"))
    return [
        replace(
            doc,
            tags=[tag for tag in doc.tags if tag not in tags],
            correspondent="" if doc.correspondent in correspondents else doc.correspondent,
            document_type="" if doc.document_type in types else doc.document_type,
        )
        for doc in documents
    ]
