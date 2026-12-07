"""Pagination must follow relative ``next`` links too (issue #291)."""

from __future__ import annotations

import httpx
import pytest

from backend.analyzer import PaperlessNGXClient
from backend.paperless_paging import next_page_url

BASE = "http://dms.local:8000/api/tags/?page_size=100"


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


@pytest.mark.asyncio
async def test_client_follows_relative_next(monkeypatch) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json={"next": None, "results": [{"id": 2, "name": "B"}]})
        return httpx.Response(200, json={"next": "/api/tags/?page=2", "results": [{"id": 1, "name": "A"}]})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )
    names, id_to_name = await PaperlessNGXClient("http://dms.local:8000", "t").list_entities_with_map("tags")
    assert names == ["A", "B"] and id_to_name == {1: "A", 2: "B"}
    assert seen == ["http://dms.local:8000/api/tags/", "http://dms.local:8000/api/tags/?page=2"]
