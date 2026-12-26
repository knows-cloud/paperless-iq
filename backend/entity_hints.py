"""Grooming descriptions and exclusions of entities in the analysis prompt (D-48)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace

from sqlalchemy import select

from backend.database import AsyncSessionLocal
from backend.models import PaperlessIQConfig
from backend.orm_models import EntityDescriptionORM
from backend.similar_examples import one_line
from backend.vectors import SimilarDocument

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
        name, _, rest = value.partition(_SEPARATOR)
        return name if rest and self.descriptions.get(name) == rest else value


async def load_entity_hints(
    config: PaperlessIQConfig, id_maps: Mapping[str, Mapping[int, str]]
) -> dict[str, EntityHints]:
    """Hints per entity type of ``id_maps`` (``{type: {id: name}}``); empty while grooming is off."""
    if not config.grooming_enabled:
        return {kind: EntityHints() for kind in id_maps}
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(select(EntityDescriptionORM))).scalars().all()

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
