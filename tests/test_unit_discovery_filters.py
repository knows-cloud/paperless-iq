"""Discovery self-query filters: name resolution and filtered search with fill-up (D-57)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import pytest

from backend.discovery.filters import ResolvedFilters, resolve_filters
from backend.discovery.service import SelfQuery
from backend.vectors import Candidate, ChromaVectorStore, QdrantVectorStore, SearchTrace

_MAPS = {
    "correspondents": {1: "Example Insurance Ltd", 2: "Example Club"},
    "document_types": {3: "Invoice", 4: "Contract"},
    "tags": {5: "Household", 6: "Taxes"},
}


class _Paperless:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    async def entity_maps(self) -> dict[str, dict[int, str]]:
        if self.error:
            raise self.error
        return _MAPS


def _ts(year: int, month: int, day: int) -> int:
    return int(datetime(year, month, day, tzinfo=UTC).timestamp())


async def test_names_are_resolved_and_dates_become_timestamps():
    query = SelfQuery(
        search_query="q",
        correspondent="example insurance",  # short form, other case
        document_type="invoice",
        tags=["household", "Unknown"],
        date_from="2025-01-01",
        date_to="2025-12-31",
    )

    assert (await resolve_filters(query, _Paperless())).entity_filter() == {
        "correspondent": "Example Insurance Ltd",
        "document_type": "Invoice",
        "tag_ids": [5],
        "created_ts_gte": _ts(2025, 1, 1),
        "created_ts_lte": _ts(2025, 12, 31),
    }


async def test_unresolved_names_and_invalid_dates_are_dropped():
    query = SelfQuery(
        search_query="q", correspondent="Nobody", document_type="Letter", tags=["x"], date_from="last year"
    )

    assert (await resolve_filters(query, _Paperless())).entity_filter() == {}


async def test_reversed_date_range_is_dropped():
    query = SelfQuery(search_query="q", date_from="2025-02-01", date_to="2025-01-01")

    assert (await resolve_filters(query, None)).entity_filter() == {}


@pytest.mark.parametrize("paperless", [None, _Paperless(RuntimeError("down"))])
async def test_without_entity_lists_only_the_dates_filter(paperless):
    query = SelfQuery(search_query="q", correspondent="Example Club", date_to="2025-01-01")

    assert (await resolve_filters(query, paperless)).entity_filter() == {"created_ts_lte": _ts(2025, 1, 1)}


async def test_unmatched_lists_what_no_filter_stands_for():
    query = SelfQuery(
        search_query="q",
        correspondent="Nobody",
        document_type="invoice",
        tags=["household", "Unknown", ""],
        date_from="last year",
        date_to="2025-12-31",
    )

    assert await resolve_filters(query, _Paperless()) == ResolvedFilters(
        document_type=(3, "Invoice"),
        tags=[(5, "Household")],
        date_to=date(2025, 12, 31),
        unmatched=["Nobody", "Unknown", "last year"],
    )


async def test_both_ends_of_a_reversed_range_are_unmatched():
    query = SelfQuery(search_query="q", date_from="2025-02-01", date_to="2025-01-01")

    assert await resolve_filters(query, None) == ResolvedFilters(unmatched=["2025-02-01", "2025-01-01"])


@pytest.mark.parametrize("paperless", [None, _Paperless(RuntimeError("down"))])
async def test_unavailable_entity_lists_are_reported(paperless):
    query = SelfQuery(search_query="q", correspondent="Example Club", tags=["Household"])

    assert await resolve_filters(query, paperless) == ResolvedFilters(
        unmatched=["Example Club", "Household"], entities_unavailable=True
    )


def test_a_malformed_filter_field_does_not_cost_the_query():
    query = SelfQuery.model_validate(
        {"search_query": " q ", "correspondent": None, "document_type": 5, "tags": ["a", 1], "date_to": []}
    )

    assert query == SelfQuery(search_query="q", tags=["a"])


class _Embedder:
    """Every text gets the same vector, so only the filters decide what matches."""

    async def embed(self, text: str, *, is_query: bool = False) -> list[float]:
        return [1.0, 0.0]


_DOCUMENTS: list[tuple[int, dict[str, Any]]] = [
    (1, {"correspondent": "Example Club", "document_type": "Invoice", "tag_ids": [5], "created": "2024-03-01"}),
    (2, {"correspondent": "Example Club", "document_type": "Contract", "tag_ids": [6], "created": "2025-03-01"}),
    (3, {"correspondent": "Example Insurance Ltd", "document_type": "Contract", "tag_ids": []}),
]


async def _filled(store: QdrantVectorStore | ChromaVectorStore) -> None:
    for doc_id, metadata in _DOCUMENTS:
        await store.upsert(doc_id, f"text {doc_id}", metadata)


def _ids(chunks: list[Candidate]) -> list[int]:
    return [c.document_id for c in chunks]


@pytest.mark.parametrize(
    ("entity_filter", "matching"),
    [
        ({"correspondent": "Example Club"}, {1, 2}),
        ({"document_type": "Contract", "correspondent": "Example Club"}, {2}),
        ({"tag_ids": [5, 6]}, {1, 2}),
        ({"created_ts_gte": _ts(2025, 1, 1)}, {2}),
        ({"created_ts_gte": _ts(2024, 3, 1), "created_ts_lte": _ts(2024, 3, 1)}, {1}),
    ],
)
async def test_qdrant_ranks_matches_first_and_fills_up(entity_filter, matching):
    store = QdrantVectorStore(_Embedder(), url=":memory:")
    await _filled(store)

    enough = await store.query_chunks("q", len(matching), entity_filter)
    filled = await store.query_chunks("q", 3, entity_filter)

    assert set(_ids(enough)) == matching
    assert set(_ids(filled)[: len(matching)]) == matching
    assert sorted(_ids(filled)) == [1, 2, 3]  # each once


_DATED: list[tuple[int, str, str]] = [
    (1, "Example Club", "2024-12-31"),
    (2, "Example Club", "2025-01-01"),
    (3, "Example Insurance Ltd", "2025-12-31"),
    (4, "Example Club", "2026-01-01"),
    (5, "Example Club", ""),  # no created_ts
]


@pytest.mark.parametrize(
    ("entity_filter", "matching"),
    [
        ({"created_ts_gte": _ts(2025, 1, 1)}, {2, 3, 4}),
        ({"created_ts_lte": _ts(2025, 12, 31)}, {1, 2, 3}),
        ({"created_ts_gte": _ts(2025, 1, 1), "created_ts_lte": _ts(2025, 12, 31)}, {2, 3}),
        (
            {"correspondent": "Example Club", "created_ts_gte": _ts(2025, 1, 1), "created_ts_lte": _ts(2025, 12, 31)},
            {2},
        ),
    ],
)
async def test_chroma_ranks_date_matches_first_and_fills_up(tmp_path, entity_filter, matching):
    store = ChromaVectorStore(_Embedder(), persist_directory=str(tmp_path))
    for doc_id, correspondent, created in _DATED:
        await store.upsert(doc_id, f"text {doc_id}", {"correspondent": correspondent, "created": created})

    trace = SearchTrace()
    filled = await store.query_chunks("q", 5, entity_filter, trace=trace)

    assert {c.document_id for c in trace.candidates if c.matches_filter} == matching
    assert set(_ids(filled)[: len(matching)]) == matching
    assert sorted(_ids(filled)) == [1, 2, 3, 4, 5]  # each once


async def test_chroma_ignores_tags(tmp_path):
    store = ChromaVectorStore(_Embedder(), persist_directory=str(tmp_path))
    await _filled(store)

    by_name = await store.query_chunks("q", 1, {"correspondent": "Example Insurance Ltd"})
    trace = SearchTrace()
    ignored = await store.query_chunks("q", 3, {"tag_ids": [5]}, trace=trace)

    assert _ids(by_name) == [3]
    assert sorted(_ids(ignored)) == [1, 2, 3]
    # The debug view shows none of the ignored filters as applied (D-65).
    assert trace.filters == {}
    assert not any(c.matches_filter for c in trace.candidates)

    partly = SearchTrace()
    await store.query_chunks("q", 1, {"tag_ids": [5], "correspondent": "Example Insurance Ltd"}, trace=partly)
    assert partly.filters == {"correspondent": "Example Insurance Ltd"}


class _LowReranker:
    async def rerank(self, query: str, passages: list[str]) -> list[float]:
        return [0.1] * len(passages)


async def test_min_score_still_drops_filter_matches_with_a_reranker():
    store = QdrantVectorStore(_Embedder(), url=":memory:", min_score=0.5, reranker=_LowReranker())
    await _filled(store)

    assert await store.query_chunks("q", 3, {"correspondent": "Example Club"}) == []


async def test_failing_filtered_search_falls_back_to_unfiltered(tmp_path, monkeypatch):
    store = ChromaVectorStore(_Embedder(), persist_directory=str(tmp_path))
    await _filled(store)
    search = store._search

    async def _no_filters(*args: Any, **kwargs: Any) -> list[Candidate]:
        if kwargs.get("entity_filter"):
            raise RuntimeError("field is not indexed")
        return await search(*args, **kwargs)

    monkeypatch.setattr(store, "_search", _no_filters)

    assert sorted(_ids(await store.query_chunks("q", 3, {"correspondent": "Example Club"}))) == [1, 2, 3]
