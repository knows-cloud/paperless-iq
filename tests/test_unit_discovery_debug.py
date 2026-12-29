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
from backend.vectors import Candidate
from tests.test_unit_discovery_rewrite import _post, _Provider, _Store, session_factory  # noqa: F401 - fixture


def _chunk(doc_id: int, score: float = 0.9, **fields: Any) -> Candidate:
    return Candidate(document_id=doc_id, title="Doc", passage="p", score=score, **fields)


class _Traced(_Store):
    async def query_chunks(
        self,
        text: str,
        top_n_chunks: int,
        entity_filter: dict[str, Any] | None = None,
        top_n_documents: int = 0,
        trace: list[Candidate] | None = None,
    ) -> list[Candidate]:
        hits = [_chunk(1, dense_score=0.8, sparse_score=4.0)]
        if trace is not None:
            trace.extend(hits)
        return hits

    def applied_filters(self, entity_filter: dict[str, Any]) -> dict[str, Any]:
        return entity_filter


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

    info = debug_info("q", {"created_ts_gte": start, "correspondent": "Example Club"}, trace)

    assert info["filters"] == {"created_from": "2025-01-01", "correspondent": "Example Club"}
    assert [(c["document_id"], c["matches_filter"]) for c in info["candidates"]] == [(1, True), (2, False)]


def test_without_an_applied_filter_nothing_matches_one() -> None:
    info = debug_info("q", {}, [_chunk(1, matches_filter=True)])

    assert info["candidates"][0]["matches_filter"] is False
