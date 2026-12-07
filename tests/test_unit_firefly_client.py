"""Unit tests for backend.firefly.client (Firefly III API wrapper)."""

from __future__ import annotations

import json

import httpx
import pytest

from backend.firefly.client import FireflyClient, FireflyError

TOKEN = "test-token-not-real"


def _client(handler) -> FireflyClient:
    return FireflyClient("http://ff.test/", TOKEN, transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_about_sends_bearer_and_uses_api_prefix() -> None:
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"] = str(req.url)
        seen["auth"] = req.headers.get("authorization")
        return httpx.Response(200, json={"data": {"version": "6.7.9", "api_version": "6.7.9"}})

    c = _client(handler)
    about = await c.about()
    await c.aclose()
    assert about["version"] == "6.7.9"
    assert seen["url"] == "http://ff.test/api/v1/about"
    assert seen["auth"] == f"Bearer {TOKEN}"


@pytest.mark.asyncio
async def test_pagination_follows_total_pages() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        page = int(req.url.params["page"])
        return httpx.Response(200, json={
            "data": [{"id": str(page * 10 + i)} for i in range(2)],
            "meta": {"pagination": {"total_pages": 3, "current_page": page}},
        })

    c = _client(handler)
    cats = await c.list_categories()
    await c.aclose()
    assert [x["id"] for x in cats] == ["10", "11", "20", "21", "30", "31"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "fragment"),
    [(401, "rejected the token"), (302, "redirected"), (500, "HTTP 500")],
)
async def test_errors_are_mapped_without_leaking_token(status: int, fragment: str) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        headers = {"location": "http://ff.test/login"} if status == 302 else {}
        return httpx.Response(status, headers=headers, text="<html>nope</html>")

    c = _client(handler)
    with pytest.raises(FireflyError) as ei:
        await c.about()
    await c.aclose()
    assert fragment in str(ei.value)
    assert TOKEN not in str(ei.value)
    assert ei.value.status == status


@pytest.mark.asyncio
async def test_validation_error_message_is_surfaced() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"message": "The given data was invalid.",
                                         "errors": {"group_title": ["The group title is mandatory."]}})

    c = _client(handler)
    with pytest.raises(FireflyError) as ei:
        await c.put_group(1, {"group_title": "x", "transactions": [{}, {}]})
    await c.aclose()
    assert "group title is mandatory" in str(ei.value)


@pytest.mark.asyncio
async def test_put_group_requires_title_for_multi_split() -> None:
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        return httpx.Response(200, json={"data": {}})

    c = _client(handler)
    with pytest.raises(FireflyError):
        await c.put_group(7, {"transactions": [{"amount": "1"}, {"amount": "2"}]})
    await c.put_group(7, {"group_title": "Order", "transactions": [{"amount": "1"}, {"amount": "2"}]})
    await c.aclose()
    assert len(calls) == 1
    assert json.loads(calls[0].content)["group_title"] == "Order"


@pytest.mark.asyncio
async def test_connect_error_is_friendly() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=req)

    c = _client(handler)
    with pytest.raises(FireflyError, match="Could not connect"):
        await c.about()
    await c.aclose()


def test_missing_config_raises() -> None:
    with pytest.raises(FireflyError):
        FireflyClient("", TOKEN)
    with pytest.raises(FireflyError):
        FireflyClient("http://ff.test", "")
