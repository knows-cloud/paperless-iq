"""Score of given Qdrant points against one vector, for searches that return no such score."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from qdrant_client import AsyncQdrantClient


async def scores_of(
    client: AsyncQdrantClient, collection: str, using: str, vector: Any, ids: list[Any]
) -> dict[Any, float]:
    """Raw score of exactly the points ``ids`` against ``vector``, by point id."""
    from qdrant_client import models  # noqa: PLC0415 - loaded only when Qdrant is used

    res = await client.query_points(
        collection_name=collection,
        query=vector,
        using=using,
        query_filter=models.Filter(must=[models.HasIdCondition(has_id=ids)]),
        limit=len(ids),
        with_payload=False,
    )
    return {p.id: p.score for p in res.points}
