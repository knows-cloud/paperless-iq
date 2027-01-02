"""GET /api/amounts/fields and the setting behind it."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from backend.amounts.router import make_router
from backend.app_state import get_app_state
from backend.paperless_client import PaperlessNGXClient
from backend.settings_service import SettingsService

URL = "/api/amounts/fields"


def _paperless(*fields: tuple[str, str]) -> PaperlessNGXClient:
    results = [{"id": i, "name": n, "data_type": t, "extra_data": None} for i, (n, t) in enumerate(fields, 1)]

    def handle(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("GET", "/api/custom_fields/")
        return httpx.Response(200, json={"results": results, "next": None})

    return PaperlessNGXClient("http://paperless.test", "tok", transport=httpx.MockTransport(handle))


@pytest.fixture
def saved(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _noop(self: object) -> None:
        pass

    monkeypatch.setattr(SettingsService, "persist", _noop)


@pytest.mark.asyncio
async def test_503_without_paperless(app_client) -> None:
    assert (await app_client.get(URL)).status_code == 503


@pytest.mark.asyncio
async def test_detected_then_configured(app_client, saved) -> None:
    from backend.main import app

    get_app_state(app).paperless_client = _paperless(("Total", "monetary"), ("Due", "date"), ("Note", "string"))
    total = {"id": 1, "name": "Total", "data_type": "monetary"}
    note = {"id": 3, "name": "Note", "data_type": "string"}

    body = (await app_client.get(URL)).json()
    assert body == {"state": "detected", "fields": [total], "missing_ids": [], "available": [total, note]}

    assert (await app_client.put("/api/settings", json={"discovery_amount_fields": [3, 8]})).status_code == 200
    body = (await app_client.get(URL)).json()
    assert (body["state"], body["fields"], body["missing_ids"]) == ("configured", [note], [8])


@pytest.mark.asyncio
async def test_setting_keeps_its_order(app_client, saved) -> None:
    async def _put(values: dict[str, Any]) -> list[int]:
        assert (await app_client.put("/api/settings", json=values)).status_code == 200
        return (await app_client.get("/api/settings")).json()["discovery_amount_fields"]

    # The form sends the multi select as a string; a repeated ID counts once.
    assert await _put({"discovery_amount_fields": "7,3,7,5"}) == [7, 3, 5]
    # A save from another tab sends the list back as it got it, or not at all.
    assert await _put({"discovery_amount_fields": [7, 3, 5], "batch_size": 5}) == [7, 3, 5]
    assert await _put({"batch_size": 6}) == [7, 3, 5]
    assert await _put({"discovery_amount_fields": ""}) == []


@pytest.mark.asyncio
async def test_setting_rejects_text(app_client, saved) -> None:
    response = await app_client.put("/api/settings", json={"discovery_amount_fields": "Total"})
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_needs_can_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    def _require(permission: str):
        from fastapi import HTTPException

        def _deny() -> None:
            raise HTTPException(status_code=403, detail=permission)

        return _deny

    app = FastAPI()
    app.include_router(make_router(lambda: pytest.fail("the config is read behind the permission"), _require))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(URL)
    assert (response.status_code, response.json()["detail"]) == (403, "can_settings")
