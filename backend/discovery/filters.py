"""The filters a Discovery question asks for, resolved against Paperless (D-57)."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from backend.discovery.service import SelfQuery
from backend.name_matching import resolve_to_existing
from backend.paperless_client import PaperlessNGXClient
from backend.vectors.base import location_date_meta

logger = logging.getLogger(__name__)

Entity = tuple[int, str]  # Paperless ID, name


@dataclass(frozen=True)
class ResolvedFilters:
    correspondent: Entity | None = None
    document_type: Entity | None = None
    tags: list[Entity] = field(default_factory=list[Entity])
    date_from: date | None = None
    date_to: date | None = None
    # Names and dates the question asked for that no filter stands for.
    unmatched: list[str] = field(default_factory=list[str])
    entities_unavailable: bool = False  # names were asked for, but the lists could not be read

    def entity_filter(self) -> dict[str, Any]:
        """The filters as a vector store ``entity_filter``."""
        result: dict[str, Any] = {}
        if self.date_from:
            result["created_ts_gte"] = _timestamp(self.date_from)
        if self.date_to:
            result["created_ts_lte"] = _timestamp(self.date_to)
        if self.correspondent:
            result["correspondent"] = self.correspondent[1]
        if self.document_type:
            result["document_type"] = self.document_type[1]
        if self.tags:
            result["tag_ids"] = [tag_id for tag_id, _ in self.tags]
        return result


def _day(text: str) -> date | None:
    created: str = location_date_meta({"created": text})["created"]
    return date.fromisoformat(created) if created else None


def _timestamp(day: date) -> int:
    # Same conversion as the stored ``created_ts``.
    return location_date_meta({"created": day.isoformat()})["created_ts"]


def _entity(name: str, entities: Mapping[int, str], *, short_forms: bool = False) -> Entity | None:
    match = resolve_to_existing(name, list(entities.values()), short_forms=short_forms)
    return next(((i, n) for i, n in entities.items() if n == match), None)


async def resolve_filters(query: SelfQuery, paperless: PaperlessNGXClient | None) -> ResolvedFilters:
    """Map ``query``'s names to existing Paperless entities and parse its dates.

    What cannot be resolved, a date that is no date and both ends of a reversed
    range are listed in ``unmatched`` instead of filtering.
    """
    maps: Mapping[str, Mapping[int, str]] = {}
    unavailable = False
    if query.correspondent or query.document_type or query.tags:
        if paperless is None:
            unavailable = True
        else:
            try:
                maps = await paperless.entity_maps()
            except Exception:
                logger.warning("Discovery: entity lists unavailable, searching without entity filters", exc_info=True)
                unavailable = True

    correspondent = _entity(query.correspondent, maps.get("correspondents", {}), short_forms=True)
    document_type = _entity(query.document_type, maps.get("document_types", {}))
    tags = maps.get("tags", {})
    wanted = {tag: resolve_to_existing(tag, list(tags.values())) for tag in query.tags}

    start, end = _day(query.date_from), _day(query.date_to)
    if start and end and start > end:
        start = end = None

    asked: list[tuple[str, object]] = [
        (query.correspondent, correspondent),
        (query.document_type, document_type),
        *wanted.items(),
        (query.date_from, start),
        (query.date_to, end),
    ]
    return ResolvedFilters(
        correspondent=correspondent,
        document_type=document_type,
        tags=[(tag_id, name) for tag_id, name in tags.items() if name in wanted.values()],
        date_from=start,
        date_to=end,
        unmatched=[text for text, found in asked if text and found is None],
        entities_unavailable=unavailable,
    )
