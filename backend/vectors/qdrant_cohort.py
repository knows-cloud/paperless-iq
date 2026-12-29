"""Exact best chunk per document on Qdrant, for the grooming scan (D-66)."""

from __future__ import annotations

from typing import Any

from qdrant_client import AsyncQdrantClient, models


async def best_chunks(
    client: AsyncQdrantClient,
    collection: str,
    using: str | None,
    vector: list[float],
    document_ids: list[int],
) -> list[tuple[dict[str, Any], float]]:
    """``(payload, cosine similarity)`` of the best chunk of each document that has any.

    Scores every chunk of the documents. Not ``query_points_groups``: it refills groups
    only a few times, so documents with many chunks can crowd others out.
    """
    only = models.Filter(must=[
        models.FieldCondition(key="document_id", match=models.MatchAny(any=document_ids))
    ])
    total = (await client.count(collection, count_filter=only, exact=True)).count
    if not total:
        return []
    res = await client.query_points(
        collection_name=collection,
        query=vector,
        using=using,
        query_filter=only,
        limit=total,
        with_payload=["document_id"],
        search_params=models.SearchParams(
            exact=True, quantization=models.QuantizationSearchParams(ignore=True)
        ),
    )
    best: dict[int, models.ScoredPoint] = {}
    for point in res.points:  # best first
        best.setdefault((point.payload or {})["document_id"], point)
    records = await client.retrieve(collection, ids=[p.id for p in best.values()], with_payload=True)
    payloads = {r.id: r.payload or {} for r in records}
    return [(payloads.get(p.id, {}), p.score) for p in best.values()]
