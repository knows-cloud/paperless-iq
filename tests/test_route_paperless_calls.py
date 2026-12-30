"""Routes and jobs in ``backend.main`` that talk to Paperless through the shared client."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

import backend.indexing as indexing
import backend.main as m
import backend.routers.queue as queue
import backend.routers.system as system
import backend.scheduler as scheduler
from backend.paperless_client import PaperlessNGXClient
from tests.test_route_queue import (
    _insert,  # pyright: ignore[reportPrivateUsage]
    _make_suggestion_orm,  # pyright: ignore[reportPrivateUsage]
)

Handler = Callable[[httpx.Request], httpx.Response]


def _paperless(handler: Handler) -> PaperlessNGXClient:
    return PaperlessNGXClient(
        "http://paperless.test", "test-token", transport=httpx.MockTransport(handler)
    )


def _page(results: list[dict[str, Any]], nxt: str | None = None) -> httpx.Response:
    return httpx.Response(200, json={"results": results, "next": nxt, "count": len(results)})


@pytest.mark.asyncio
async def test_inbox_ids_follow_pagination_and_filter_by_tag() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.params.get("page") == "2":
            return _page([{"id": 2}])
        return _page([{"id": 1}], "/api/documents/?page=2")

    assert await scheduler._fetch_all_inbox_doc_ids(_paperless(handler), 5) == [1, 2]
    assert seen[0] == "http://paperless.test/api/documents/?page_size=100&tags__id__in=5"


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "expected"), [(200, ["Invoice"]), (403, [])])
async def test_existing_tags_resolves_names(app_client, status: int, expected: list[str]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/documents/7/":
            return httpx.Response(200, json={"tags": [1]})
        if status != 200:
            return httpx.Response(status)
        return _page([{"id": 1, "name": "Invoice"}])

    m.app.state.paperless_client = _paperless(handler)
    resp = await app_client.get("/api/documents/7/tags")
    assert (resp.status_code, resp.json()) == (200, expected)


@pytest.mark.asyncio
async def test_preview_passes_file_and_content_type_through(app_client) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/documents/7/preview/":
            return httpx.Response(200, content=b"%PDF", headers={"content-type": "application/pdf"})
        return httpx.Response(404)

    m.app.state.paperless_client = _paperless(handler)
    resp = await app_client.get("/api/documents/7/preview")
    assert (resp.content, resp.headers["content-type"]) == (b"%PDF", "application/pdf")
    assert (await app_client.get("/api/documents/8/preview")).status_code == 404


@pytest.mark.asyncio
async def test_update_content_patches_the_document(app_client) -> None:
    patched: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        patched.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={})

    m.app.state.paperless_client = _paperless(handler)
    resp = await app_client.patch("/api/documents/7/content", json={"content": "new text"})
    assert resp.json() == {"ok": True}
    assert patched == [("PATCH", "/api/documents/7/", {"content": "new text"})]


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "expected"), [
    (200, {"status": "ok", "version": "2.0"}),
    (401, {"status": "error", "detail": "Paperless NGX returned HTTP 401"}),
])
async def test_connection_test(app_client, status: int, expected: dict[str, str]) -> None:
    m.app.state.paperless_client = _paperless(
        lambda _: httpx.Response(status, json={"version": "2.0"})
    )
    assert (await app_client.get("/api/paperless/test")).json() == expected


@pytest.mark.asyncio
async def test_reindex_since_reports_a_paperless_error_as_502(app_client) -> None:
    m.app.state.paperless_client = _paperless(lambda _: httpx.Response(500))
    m.app.state.vector_store = object()
    resp = await app_client.post("/api/reindex/since", json={"modified_after": "2000-01-01"})
    assert resp.status_code == 502
    assert resp.json()["detail"] == "Paperless NGX returned 500 when listing documents."


@pytest.mark.asyncio
@pytest.mark.parametrize(("existing", "method", "path"), [
    ([], "POST", "/api/workflows/"),
    (
        [{"id": 4, "name": system._PAPERLESS_IQ_WORKFLOW_NAME,
          "triggers": [{"id": 11}], "actions": [{"id": 21, "webhook": {"id": 31}}]}],
        "PUT",
        "/api/workflows/4/",
    ),
])
async def test_webhook_register_creates_or_updates(
    app_client, existing: list[dict[str, Any]], method: str, path: str
) -> None:
    written: list[tuple[str, str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return _page(existing)
        written.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(201 if method == "POST" else 200, json={"actions": []})

    m.app.state.paperless_client = _paperless(handler)
    resp = await app_client.post("/api/webhook/register")
    assert resp.status_code == 200
    assert [(w[0], w[1]) for w in written] == [(method, path)]
    body = written[0][2]
    if existing:
        assert body["triggers"][0]["id"] == 11
        assert body["actions"][0]["webhook"]["id"] == 31


@pytest.mark.asyncio
async def test_webhook_register_reports_a_rejected_workflow(app_client) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _page([]) if request.method == "GET" else httpx.Response(400, text="bad url")

    m.app.state.paperless_client = _paperless(handler)
    resp = await app_client.post("/api/webhook/register")
    assert resp.status_code == 502
    assert resp.json()["detail"] == "Paperless NGX workflow created failed: HTTP 400 — bad url"


@pytest.mark.asyncio
async def test_user_list_merges_paperless_users(app_client) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page") == "2":
            return httpx.Response(403)  # earlier pages are kept
        return _page([{"username": "sample-user", "is_staff": True}], "/api/users/?page=2")

    m.app.state.paperless_client = _paperless(handler)
    users = (await app_client.get("/api/piq-users")).json()
    assert [(u["username"], u["ng_admin"]) for u in users] == [("sample-user", True)]


@pytest.mark.asyncio
async def test_reindex_document_reuses_entity_maps(monkeypatch) -> None:
    """Two documents load the entity lists once; a new entity reloads them."""
    lists_read: list[str] = []
    tags = [{"id": 1, "name": "Invoice"}]

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/api/documents/"):
            doc_id = int(path.split("/")[3])
            return httpx.Response(200, json={"content": "text", "tags": [2 if doc_id == 3 else 1]})
        lists_read.append(path)
        return _page(tags if path == "/api/tags/" else [])

    schedule = AsyncMock()
    monkeypatch.setattr(indexing, "schedule_reembed", schedule)
    pc, vs = _paperless(handler), object()

    await indexing._reindex_document(1, vs, pc)
    await indexing._reindex_document(2, vs, pc)
    assert lists_read.count("/api/tags/") == 1

    tags.append({"id": 2, "name": "Receipt"})
    await indexing._reindex_document(3, vs, pc)
    assert lists_read.count("/api/tags/") == 2
    assert [call.args[2]["tags"] for call in schedule.await_args_list] == [
        ["Invoice"], ["Invoice"], ["Receipt"],
    ]


@pytest.mark.asyncio
async def test_reindex_and_approval_deliver_storage_path_and_date(
    app_client, db_engine, monkeypatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/api/documents/"):
            doc = {"content": "text", "title": "Stored", "storage_path": 4, "created": "2024-01-31",
                   "custom_fields": [{"field": 3, "value": "kept"}]}
            return httpx.Response(200, json=doc)
        names = {"/api/storage_paths/": (4, "Archive"), "/api/custom_fields/": (3, "Reference")}
        return _page([{"id": names[path][0], "name": names[path][1]}] if path in names else [])

    schedule = AsyncMock()
    monkeypatch.setattr(indexing, "schedule_reembed", schedule)
    monkeypatch.setattr(queue, "schedule_reembed", schedule)
    pc = _paperless(handler)
    await indexing._reindex_document(42, object(), pc)

    m.app.state.paperless_client = pc
    monkeypatch.setattr(m.app.state, "vector_store", object(), raising=False)
    row = _make_suggestion_orm()
    await _insert(db_engine, row)
    assert (await app_client.post(f"/api/queue/{row.id}/approve")).status_code == 200
    await asyncio.sleep(0.1)  # the approval indexes in the background

    metas = [call.args[2] for call in schedule.await_args_list]
    assert [(meta["storage_path"], meta["created"]) for meta in metas] == [
        ("Archive", "2024-01-31"),
        ("Archive", "2024-01-31"),
    ]
    # The suggestion names no custom field, so the approved document keeps this one.
    assert [meta["custom_fields"] for meta in metas] == [{"Reference": "kept"}] * 2


@pytest.mark.asyncio
async def test_background_index_keeps_the_pages_read_before_an_error(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/api/documents/":
            return _page([])
        if request.url.params.get("page") == "2":
            return httpx.Response(500)
        return _page([{"id": 1, "content": "text", "tags": []}], "/api/documents/?page=2")

    monkeypatch.setattr(indexing, "_record_document_embed", AsyncMock())
    vs = AsyncMock()
    vs.embed_concurrency = 1
    vs.get_indexed_chunk_counts.return_value = {}
    await m._background_index(_paperless(handler), vs, m._settings_svc.config)
    assert [call.args[0] for call in vs.upsert.await_args_list] == [1]
