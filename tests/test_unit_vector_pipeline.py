"""The shared retrieval pipeline of ``_EmbeddingBackedStore`` over a fake backend,
and the Discovery route consuming its typed candidates."""

from __future__ import annotations

from dataclasses import replace

import pytest

from backend.vectors import Candidate, SearchTrace, SimilarDocument
from backend.vectors.base import _EmbeddingBackedStore, format_passage_header


def _hit(doc_id: int, score: float, passage: str = "p", **fields: str) -> Candidate:
    return Candidate(
        document_id=doc_id, title=f"Doc {doc_id}", passage=passage, score=score, **fields
    )


class _Reranker:
    """Scores each passage by parsing the text below its header as a float."""

    def __init__(self) -> None:
        self.seen: list[list[str]] = []

    async def rerank(self, query: str, passages: list[str]) -> list[float]:
        self.seen.append(passages)
        return [float(p.rsplit("\n", 1)[-1]) for p in passages]


class _FakeStore(_EmbeddingBackedStore):
    def __init__(
        self, hits: list[Candidate], *, reranker: _Reranker | None = None, min_score: float = 0.0
    ) -> None:
        self._hits = hits
        self._reranker = reranker
        self._min_score = min_score
        self._rerank_top_k = 7
        self._overfetch_multiplier = 3
        self._chunk_size = 10
        self._chunk_overlap = 0
        self._chunk_strategy = "char"
        self.hits_by_query: dict[object, list[Candidate]] = {}
        self.calls: list[tuple[object, int, int | None, dict | None]] = []

    async def _search(self, query, limit, *, exclude_tag_id=None, entity_filter=None, exclude_doc_id=None):
        self.excluded_doc_id = exclude_doc_id
        self.calls.append((query, limit, exclude_tag_id, entity_filter))
        return self.hits_by_query.get(query, self._hits) if isinstance(query, str) else self._hits


@pytest.mark.asyncio
async def test_query_groups_by_document_filters_and_overfetches() -> None:
    store = _FakeStore(
        [_hit(1, 0.9, "best"), _hit(2, 0.8), _hit(1, 0.7, "worse"), _hit(3, 0.2), _hit(0, 1.0)],
        min_score=0.5,
    )
    results = await store.query("q", top_n=5)
    assert [(r.document_id, r.score, r.passage) for r in results] == [
        (1, 0.9, "best"),
        (2, 0.8, "p"),
    ]
    assert results[0].deeplink_url.endswith("/documents/1/details")
    assert store.calls == [("q", 15, None, None)]


@pytest.mark.asyncio
async def test_reranker_overrides_scores_and_candidate_count() -> None:
    hits = [_hit(1, 0.9, "0.1"), _hit(2, 0.8, "0.6"), _hit(3, 0.7, "0.9")]
    store = _FakeStore(hits, reranker=_Reranker(), min_score=0.5)
    assert [r.document_id for r in await store.query("q", top_n=2)] == [3, 2]
    chunks = await store.query_chunks("q", top_n_chunks=4)
    assert [(c.document_id, c.score) for c in chunks] == [(3, 0.9), (2, 0.6)]
    assert [call[1] for call in store.calls] == [7, 7]


def test_passage_header_leaves_out_empty_fields() -> None:
    full = _hit(1, 0.9, correspondent="C1", document_type="Invoice", created="2000-01-31")
    assert format_passage_header(full) == "Doc 1 | C1 | Invoice | 2000-01-31"
    assert format_passage_header(_hit(2, 0.9, created="2000-01-31")) == "Doc 2 | 2000-01-31"


@pytest.mark.asyncio
async def test_reranker_sees_the_header_but_results_keep_the_bare_passage() -> None:
    reranker = _Reranker()
    store = _FakeStore([_hit(1, 0.9, "0.4", correspondent="C1", created="2000-01-31")], reranker=reranker)
    assert [r.passage for r in await store.query("q", top_n=2)] == ["0.4"]
    assert [c.passage for c in await store.query_chunks("q", top_n_chunks=2)] == ["0.4"]
    assert reranker.seen == [["Doc 1 | C1 | 2000-01-31\n0.4"]] * 2


@pytest.mark.asyncio
async def test_query_chunks_by_vector_is_raw() -> None:
    hits = [_hit(1, 0.1, "0.9"), _hit(1, 0.05)]
    store = _FakeStore(hits, reranker=_Reranker(), min_score=0.5)
    assert await store.query_chunks_by_vector([1.0], 3, {"tag_id": 4}) == hits
    assert store.calls == [([1.0], 3, None, {"tag_id": 4})]


@pytest.mark.asyncio
async def test_similar_metadata_lists_first_top_n_documents_by_score() -> None:
    store = _FakeStore([
        _hit(1, 0.9, tags_json='["a", ""]', correspondent="C1", storage_path="P1",
             created="2000-01-01", custom_fields_json='{"Year": 2000}'),
        _hit(1, 0.8, tags_json='["ignored"]'),
        _hit(2, 0.7, tags_json="not json", document_type="T2", custom_fields_json="not json"),
        _hit(3, 0.6, correspondent="C3"),
    ])
    assert await store.query_similar_metadata("q", top_n=2, exclude_tag_id=9) == [
        SimilarDocument("Doc 1", "C1", "", ["a"], {"Year": 2000}, "P1", "2000-01-01", 0.9, 1),
        SimilarDocument("Doc 2", "", "T2", [], {}, "", "", 0.7, 2),
    ]
    assert store.calls == [("q", 6, 9, None)]
    assert store.excluded_doc_id is None

    await store.query_similar_metadata("q", top_n=2, exclude_doc_id=1)
    assert store.excluded_doc_id == 1


@pytest.mark.asyncio
async def test_similar_metadata_min_score_drops_neighbours_and_searches_dense() -> None:
    store = _FakeStore([_hit(1, 0.9), _hit(2, 0.7), _hit(3, 0.69)])

    async def embed(text: str, *, is_query: bool = False) -> list[float]:
        assert is_query
        return [1.0]

    store._embed = embed  # type: ignore[method-assign]

    similar = await store.query_similar_metadata("q", top_n=5, min_score=0.7)

    assert [d.score for d in similar] == [0.9, 0.7]
    # A vector query is dense only, so the scores are similarities even with hybrid search.
    assert [call[0] for call in store.calls] == [[1.0]]


@pytest.mark.asyncio
async def test_similar_metadata_queries_head_chunks_and_merges_by_max_score() -> None:
    head, second, third, rest = "a" * 10, "b" * 10, "c" * 10, "d" * 10
    store = _FakeStore([])
    store.hits_by_query = {
        head: [_hit(1, 0.9, correspondent="C1"), _hit(3, 0.5, correspondent="C3")],
        second: [_hit(2, 0.3, correspondent="C2")],
        third: [_hit(2, 0.8, correspondent="C2")],
        rest: [_hit(4, 1.0, correspondent="C4")],
    }
    meta = await store.query_similar_metadata(
        head + second + third + rest, top_n=2, exclude_tag_id=9, exclude_doc_id=7
    )
    # Document 2 ranks by its best hit (0.8), ahead of document 3 (0.5).
    assert [d.correspondent for d in meta] == ["C1", "C2"]
    assert store.calls == [(chunk, 6, 9, None) for chunk in (head, second, third)]
    assert store.excluded_doc_id == 7


@pytest.mark.asyncio
async def test_discover_route_builds_sources_from_candidates(app_client, monkeypatch) -> None:
    from backend.discovery import router as discovery_router
    from backend.main import app

    prompts: list[str] = []

    class _Provider:
        async def chat(self, messages: list[dict], max_tokens: int) -> str:
            prompts.append(messages[-1]["content"])
            return "answer [1] [2]"

    app.state.vector_store = _FakeStore([
        _hit(4, 0.91234, "first", correspondent="C1", document_type="Invoice", created="2000-01-31"),
        _hit(5, 0.8, "second"),
        _hit(4, 0.7, "third"),
    ])
    app.state.memory_store = None
    app.state.providers = {"any": object()}  # only its truthiness is checked
    monkeypatch.setattr(discovery_router, "_llm_provider", lambda *a: _Provider())
    monkeypatch.setattr(discovery_router, "AsyncSessionLocal", _NoSession)

    resp = await app_client.post("/api/discover", json={"question": "what?", "top_n": 5})

    assert resp.status_code == 200, resp.text
    sources = resp.json()["sources"]
    assert [(s["document_id"], s["title"], s["score"]) for s in sources] == [
        (4, "Doc 4", 0.912),
        (5, "Doc 5", 0.8),
    ]
    assert [[p["text"] for p in s["passages"]] for s in sources] == [["first", "third"], ["second"]]
    assert sources[0]["deeplink_url"].endswith("/documents/4/details")
    assert "[1a] Doc 4 | C1 | Invoice | 2000-01-31 (ID 4)\nfirst\n\n[2a] Doc 5 (ID 5)\nsecond" in prompts[0]


class _NoSession:
    """Stands in for AsyncSessionLocal: session persistence is not under test."""

    async def __aenter__(self):
        raise RuntimeError("no database in this test")

    async def __aexit__(self, *exc: object) -> None:
        return None


@pytest.mark.asyncio
async def test_rerank_pool_is_sized_from_top_n_and_cut_to_the_requested_chunks() -> None:
    hits = [_hit(i, 0.5, f"0.{i}") for i in range(1, 7)]
    store = _FakeStore(hits, reranker=_Reranker())  # rerank_top_k=7, overfetch=3

    chunks = await store.query_chunks("q", top_n_chunks=4, top_n_documents=5)
    assert [c.document_id for c in chunks] == [6, 5, 4, 3]  # the best of the pool
    await store.query_chunks("q", top_n_chunks=4)
    await store.query_chunks("q", top_n_chunks=20, top_n_documents=2)  # never fewer than asked for
    await store.query("q", top_n=5)
    assert [call[1] for call in store.calls] == [15, 7, 20, 15]
    # A filled filtered search returns early, so it has to cut the pool itself.
    filtered = await store.query_chunks("q", top_n_chunks=4, entity_filter={"correspondent": "x"})
    assert [c.document_id for c in filtered] == [6, 5, 4, 3]


@pytest.mark.asyncio
async def test_without_a_reranker_the_pool_is_the_requested_chunks() -> None:
    store = _FakeStore([_hit(1, 0.5)])
    await store.query_chunks("q", top_n_chunks=4, top_n_documents=5)
    assert [call[1] for call in store.calls] == [4]


@pytest.mark.asyncio
async def test_trace_holds_every_candidate_with_dense_and_rerank_score() -> None:
    store = _FakeStore([_hit(1, 0.9, "0.1"), _hit(2, 0.8, "0.7")], reranker=_Reranker(), min_score=0.5)
    trace = SearchTrace()

    chunks = await store.query_chunks("q", top_n_chunks=4, trace=trace)

    assert [c.document_id for c in chunks] == [2]
    scores = [(c.document_id, c.dense_score, c.rerank_score) for c in trace.candidates]
    assert scores == [(2, 0.8, 0.7), (1, 0.9, 0.1)]


@pytest.mark.asyncio
async def test_min_score_bounds_the_dense_score_where_there_is_one() -> None:
    weakest_but_close = replace(_hit(1, 0.0), dense_score=0.9)
    best_but_far = replace(_hit(2, 1.0), dense_score=0.3)
    store = _FakeStore([best_but_far, weakest_but_close], min_score=0.5)
    assert [c.document_id for c in await store.query_chunks("q", top_n_chunks=4)] == [1]
    assert [r.document_id for r in await store.query("q", top_n=4)] == [1]
