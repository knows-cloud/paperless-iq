"""PaperlessNGXClient: pagination (issue #291), the entity cache and writes."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import httpx
import pytest

from backend import paperless_client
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
        ("tags", "correspondents", "document_types", "storage_paths"), {1: "A", 2: "B"}
    )
    now[0] += paperless_client.ENTITY_CACHE_TTL_SECONDS - 1
    assert await client.entity_maps() is maps
    assert len(seen) == 8  # four entities, two pages each, fetched once

    now[0] += 1
    await client.entity_maps()
    assert len(seen) == 16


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
    assert len(listed) == 16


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
