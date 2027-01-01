"""The admin debug view of Discovery: what a search did, with its scores (D-65)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx
from fastapi import FastAPI, Request
from sqlalchemy.ext.asyncio import async_sessionmaker

from backend.app_state import get_app_state
from backend.discovery.debug import debug_info
from backend.discovery.router import make_router
from backend.orm_models import UserPermissionsORM
from backend.permissions import is_admin
from backend.vectors import Candidate, ChromaVectorStore, SearchTrace
from tests.test_unit_discovery_rewrite import (
    _HISTORY,
    _post,
    _Provider,
    _Store,
    session_factory,  # noqa: F401 - fixture
)
from tests.test_unit_vector_pipeline import _FakeStore, _hit

_FILTERING_REPLY = '{"search_query": "notice period", "correspondent": "example insurance"}'


class _FilteringStore(_FakeStore):
    """A real retrieval pipeline: the filtered search finds document 1 only."""

    def __init__(self, *, filter_fails: bool = False) -> None:
        super().__init__([_hit(1, 0.9), _hit(2, 0.8)])
        self.filter_fails = filter_fails

    async def _search(self, query, limit, *, exclude_tag_id=None, entity_filter=None, exclude_doc_id=None):
        if entity_filter and self.filter_fails:
            raise RuntimeError("field is not indexed")
        return self._hits[:1] if entity_filter else self._hits


async def _debug_of(store: _FilteringStore) -> dict[str, Any]:
    answer, _ = await _post(_Provider(_FILTERING_REPLY), store, history=_HISTORY, debug=True)
    return answer["debug"]


def _marks(debug: dict[str, Any]) -> list[tuple[int, bool]]:
    return [(c["document_id"], c["matches_filter"]) for c in debug["candidates"]]


async def test_applied_filters_and_their_matches_reach_the_view(session_factory):  # noqa: F811
    debug = await _debug_of(_FilteringStore())

    assert debug["filters"] == {"correspondent": "Example Insurance"}
    assert _marks(debug) == [(1, True), (2, False)]


async def test_a_failed_filtered_search_is_not_shown_as_filtered(session_factory):  # noqa: F811
    debug = await _debug_of(_FilteringStore(filter_fails=True))

    assert debug["filters"] == {}
    assert _marks(debug) == [(1, False), (2, False)]


async def test_a_failing_score_lookup_does_not_change_the_search(session_factory, monkeypatch, caplog):  # noqa: F811
    async def _down(*_args: Any) -> list[Candidate]:
        raise RuntimeError("score lookup failed")

    store = _FilteringStore()
    monkeypatch.setattr(store, "_explain", _down)

    plain, _ = await _post(_Provider(_FILTERING_REPLY), store, history=_HISTORY)
    debugged, _ = await _post(_Provider(_FILTERING_REPLY), store, history=_HISTORY, debug=True)

    assert debugged["sources"] == plain["sources"]
    debug = debugged["debug"]
    assert debug["filters"] == {"correspondent": "Example Insurance"}
    assert _marks(debug) == [(1, True), (2, False)]
    assert [c["dense_score"] for c in debug["candidates"]] == [None, None]
    assert "score lookup" in caplog.text


class _Embedder:
    async def embed(self, text: str, *, is_query: bool = False) -> list[float]:
        return [1.0, 0.0]


async def test_chroma_shows_the_applied_dates(session_factory, tmp_path):  # noqa: F811
    store = ChromaVectorStore(_Embedder(), persist_directory=str(tmp_path))
    await store.upsert(1, "text 1", {"created": "2024-03-01"})
    await store.upsert(2, "text 2", {"created": "2025-03-01"})
    reply = '{"search_query": "q", "date_from": "2025-01-01", "date_to": "2025-12-31"}'

    answer, _ = await _post(_Provider(reply), store, history=_HISTORY, debug=True)

    assert answer["debug"]["filters"] == {"created_from": "2025-01-01", "created_to": "2025-12-31"}
    assert _marks(answer["debug"]) == [(2, True), (1, False)]


def _chunk(doc_id: int, score: float = 0.9, **fields: Any) -> Candidate:
    return Candidate(document_id=doc_id, title="Doc", passage="p", score=score, **fields)


class _Traced(_Store):
    async def query_chunks(
        self,
        text: str,
        top_n_chunks: int,
        entity_filter: dict[str, Any] | None = None,
        top_n_documents: int = 0,
        trace: SearchTrace | None = None,
    ) -> list[Candidate]:
        hits = [_chunk(1, dense_score=0.8, sparse_score=4.0)]
        if trace is not None:
            trace.candidates.extend(hits)
        return hits


async def test_the_answer_carries_the_debug_view_only_when_asked_for(session_factory):  # noqa: F811
    plain, _ = await _post(_Provider("unused"), _Traced())
    debugged, _ = await _post(_Provider("unused"), _Traced(), debug=True)

    assert "debug" not in plain
    assert debugged["debug"] == {
        "search_question": "And the notice period?",
        "filters": {},
        "candidates": [
            {
                "document_id": 1,
                "chunk_index": 0,
                "title": "Doc",
                "dense_score": 0.8,
                "sparse_score": 4.0,
                "rerank_score": None,
                "matches_filter": False,
            }
        ],
    }


async def test_the_debug_view_is_refused_to_non_admins() -> None:
    app = FastAPI()
    app.include_router(make_router(lambda _permission: lambda: None))
    app.dependency_overrides[is_admin] = lambda: False
    state = get_app_state(app)
    state.vector_store = _Traced()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/discover", json={"question": "q", "debug": True})
    assert response.status_code == 403


async def test_admin_means_paperless_admin(db_engine, monkeypatch) -> None:
    monkeypatch.setattr("backend.permissions._is_auth_required", lambda: True)
    factory = async_sessionmaker(bind=db_engine, expire_on_commit=False)
    async with factory() as session:
        session.add(UserPermissionsORM(username="boss", ng_admin=True))
        session.add(UserPermissionsORM(username="clerk", ng_admin=False, can_settings=True))
        await session.commit()

    seen: list[bool] = []
    for username in ("boss", "clerk", "stranger", None):
        request = Request({"type": "http", "state": {"user": username}})
        async with factory() as session:
            seen.append(await is_admin(request, session))

    assert seen == [True, False, False, False]


def test_a_chunk_of_both_passes_is_listed_once_and_dates_are_readable() -> None:
    start = int(datetime(2025, 1, 1, tzinfo=UTC).timestamp())
    trace = [_chunk(1, matches_filter=True), _chunk(1), _chunk(2)]

    info = debug_info("q", SearchTrace(trace, {"created_ts_gte": start, "correspondent": "Example Club"}))

    assert info["filters"] == {"created_from": "2025-01-01", "correspondent": "Example Club"}
    assert _marks(info) == [(1, True), (2, False)]
