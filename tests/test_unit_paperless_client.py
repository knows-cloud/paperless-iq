"""PaperlessNGXClient: pagination (issue #291), the entity cache and writes."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import httpx
import pytest

from backend import paperless_client
from backend.auth import check_ng_admin_status
from backend.paperless_client import PaperlessNGXClient, next_page_url

BASE = "http://dms.local:8000/api/tags/?page_size=100"

Handler = Callable[[httpx.Request], httpx.Response]


@pytest.mark.parametrize(("nxt", "expected"), [
    (None, None),
    ("", None),
    (42, None),
    ("http://paperless:8000/api/tags/?page=2", "http://paperless:8000/api/tags/?page=2"),
    ("/api/tags/?page=2", "http://dms.local:8000/api/tags/?page=2"),
    ("?page=2", "http://dms.local:8000/api/tags/?page=2"),
])
def test_next_page_url(nxt, expected) -> None:
    assert next_page_url(BASE, {"next": nxt}) == expected


def test_next_page_url_ignores_non_dict() -> None:
    assert next_page_url(BASE, ["not", "a", "page"]) is None


def _client(handler: Handler) -> PaperlessNGXClient:
    return PaperlessNGXClient("http://dms.local:8000/", "t", transport=httpx.MockTransport(handler))


def _two_pages(seen: list[httpx.Request]) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json={"next": None, "results": [{"id": 2, "name": "B"}]})
        return httpx.Response(200, json={
            "next": f"{request.url.path}?page=2",
            "results": [{"id": 1, "name": "A", "data_type": "string"}],
        })

    return handler


@pytest.mark.asyncio
async def test_list_all_follows_relative_next_and_picks_fields() -> None:
    seen: list[httpx.Request] = []
    items = await _client(_two_pages(seen)).list_all("tags", ["data_type"])

    assert items == [
        {"id": 1, "name": "A", "data_type": "string"},
        {"id": 2, "name": "B", "data_type": ""},
    ]
    assert [str(r.url) for r in seen] == [
        "http://dms.local:8000/api/tags/?page_size=100",
        "http://dms.local:8000/api/tags/?page=2",
    ]
    assert all(r.headers["Authorization"] == "Token t" for r in seen)


@pytest.mark.asyncio
async def test_list_all_raises_on_error_status() -> None:
    with pytest.raises(httpx.HTTPStatusError):
        await _client(lambda _: httpx.Response(403)).list_all("tags")


@pytest.mark.asyncio
async def test_entity_maps_are_cached_until_the_ttl_expires(monkeypatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(paperless_client.time, "monotonic", lambda: now[0])
    seen: list[httpx.Request] = []
    client = _client(_two_pages(seen))

    maps = await client.entity_maps()
    assert maps == dict.fromkeys(
        ("tags", "correspondents", "document_types", "storage_paths", "custom_fields"),
        {1: "A", 2: "B"},
    )
    now[0] += paperless_client.ENTITY_CACHE_TTL_SECONDS - 1
    assert await client.entity_maps() is maps
    assert len(seen) == 10  # five entities, two pages each, fetched once

    now[0] += 1
    await client.entity_maps()
    assert len(seen) == 20


@pytest.mark.asyncio
@pytest.mark.parametrize("patch_status", [200, 400])
async def test_patch_document_drops_the_entity_cache(patch_status: int) -> None:
    listed: list[httpx.Request] = []
    pages = _two_pages(listed)
    patched: list[tuple[str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH":
            patched.append((request.url.path, request.content))
            return httpx.Response(patch_status, json={"id": 7})
        return pages(request)

    client = _client(handler)
    await client.entity_maps()
    if patch_status == 200:
        assert await client.patch_document(7, {"title": "x"}) == {"id": 7}
    else:
        with pytest.raises(httpx.HTTPStatusError):
            await client.patch_document(7, {"title": "x"})
    await client.entity_maps()

    assert patched == [("/api/documents/7/", b'{"title":"x"}')]
    assert len(listed) == 20


@pytest.mark.asyncio
@pytest.mark.parametrize("write", [
    lambda c: c.create_entity("tags", {"name": "A"}),
    lambda c: c.delete_entity("tags", 1),
    lambda c: c.bulk_edit_documents([7], "add_tag", {"tag": 1}),
], ids=["create_entity", "delete_entity", "bulk_edit_documents"])
async def test_other_writes_drop_the_entity_cache(write) -> None:
    listed: list[httpx.Request] = []
    pages = _two_pages(listed)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return pages(request)
        return httpx.Response(200, json={"id": 1})

    client = _client(handler)
    await client.entity_maps()
    await write(client)
    await client.entity_maps()

    assert len(listed) == 20


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "is_admin"), [(200, True), (403, False)])
async def test_admin_check_uses_the_users_own_token(
    monkeypatch, status: int, is_admin: bool
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        user = {"username": "alice", "is_staff": True}
        return httpx.Response(status, json={"results": [user]})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    assert await check_ng_admin_status("http://dms.local:8000", "user-tok", "alice") is is_admin
    assert [r.headers["Authorization"] for r in seen] == ["Token user-tok"]


@pytest.mark.asyncio
async def test_a_write_during_an_entity_maps_read_is_not_cached_over() -> None:
    name = ["old"]
    reading, release = asyncio.Event(), asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH":
            name[0] = "new"
            return httpx.Response(200, json={"id": 7})
        page = {"next": None, "results": [{"id": 1, "name": name[0]}]}  # as of the request
        reading.set()
        await release.wait()
        return httpx.Response(200, json=page)

    client = PaperlessNGXClient(
        "http://dms.local:8000", "t", transport=httpx.MockTransport(handler)
    )
    read = asyncio.create_task(client.entity_maps())
    await reading.wait()
    await client.patch_document(7, {"title": "x"})
    release.set()

    assert (await read)["tags"] == {1: "old"}
    assert (await client.entity_maps())["tags"] == {1: "new"}


@pytest.mark.asyncio
async def test_aclose_closes_the_shared_connection_pool() -> None:
    client = _client(lambda _: httpx.Response(200, json={"content": None}))
    assert await client.get_document_ocr_text(1) == ""
    await client.aclose()
    with pytest.raises(RuntimeError):
        await client.get_document(1)


@pytest.mark.asyncio
async def test_entity_maps_refresh_skips_the_cache() -> None:
    seen: list[httpx.Request] = []
    client = _client(_two_pages(seen))
    await client.entity_maps()
    await client.entity_maps(refresh=True)
    assert len(seen) == 20


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "lists_read"), [(403, 5), (502, 10)])
async def test_entity_maps_returns_a_refused_list_empty(status: int, lists_read: int) -> None:
    """A permanent 4xx is cached like any result; a 5xx is read again next time."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/api/custom_fields/":
            return httpx.Response(status)
        return httpx.Response(200, json={"next": None, "results": [{"id": 1, "name": "A"}]})

    client = _client(handler)
    maps = await client.entity_maps()
    assert maps["custom_fields"] == {}
    assert maps["tags"] == {1: "A"}
    await client.entity_maps()
    assert len(seen) == lists_read


@pytest.mark.asyncio
@pytest.mark.parametrize(("document", "reloads"), [
    ({"tags": [1], "correspondent": 1, "document_type": None, "custom_fields": []}, False),
    ({"tags": [1, 9]}, True),
    ({"correspondent": 9}, True),
    ({"document_type": 9}, True),
    ({"storage_path": 9}, True),
    ({"custom_fields": [{"field": 9, "value": "x"}]}, True),
])
async def test_entity_maps_for_reloads_on_an_unknown_id(document, reloads: bool) -> None:
    seen: list[httpx.Request] = []
    client = _client(_two_pages(seen))
    await client.entity_maps()
    await client.entity_maps_for(document)
    assert len(seen) == (20 if reloads else 10)


@pytest.mark.asyncio
async def test_document_pages_keeps_the_filters_and_follows_next() -> None:
    seen: list[httpx.Request] = []
    pages = [page async for page in _client(_two_pages(seen)).document_pages({"page_size": 5})]
    assert [[d["id"] for d in page] for page in pages] == [[1], [2]]
    assert [str(r.url) for r in seen] == [
        "http://dms.local:8000/api/documents/?page_size=5",
        "http://dms.local:8000/api/documents/?page=2",
    ]


@pytest.mark.asyncio
async def test_count_documents_sends_the_filters() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert dict(request.url.params) == {"page_size": "1", "tags__id__none": "3"}
        return httpx.Response(200, json={"count": 42, "results": []})

    assert await _client(handler).count_documents({"tags__id__none": 3}) == 42


@pytest.mark.asyncio
@pytest.mark.parametrize(("workflow_id", "method", "path"), [
    (None, "POST", "/api/workflows/"),
    (4, "PUT", "/api/workflows/4/"),
])
async def test_save_workflow_creates_or_replaces(workflow_id, method: str, path: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == (method, path)
        assert request.headers["Content-Type"] == "application/json"
        return httpx.Response(201, json={"id": 4})

    assert await _client(handler).save_workflow({"name": "w"}, workflow_id) == {"id": 4}
