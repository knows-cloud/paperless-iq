"""Route tests for the Firefly order import (profiles, uploads, summary)."""

from __future__ import annotations

from pathlib import Path

import pytest

FIXTURE = (Path(__file__).parent / "fixtures" / "azad_items_synthetic.csv").read_text(encoding="utf-8")


@pytest.fixture
def enabled():
    from backend.main import _settings_svc
    saved = _settings_svc._config
    _settings_svc._config = saved.model_copy(update={"firefly_enabled": True})
    yield
    _settings_svc._config = saved


async def _profile(client, name: str = "Amazon A") -> int:
    resp = await client.post("/api/firefly/profiles", json={"name": name})
    assert resp.status_code == 200, resp.text
    return resp.json()["id"]


@pytest.mark.asyncio
async def test_upload_dedupes_and_summarises(app_client, enabled) -> None:
    pid = await _profile(app_client)
    r1 = (await app_client.post("/api/firefly/uploads", json={"profile_id": pid, "filename": "a.csv", "content": FIXTURE})).json()
    assert r1["items_new"] == 5 and r1["items_duplicate"] == 0 and r1["rows_skipped"] == 1
    assert r1["orders"] == 3 and r1["date_from"] == "2026-03-02" and r1["date_to"] == "2026-04-11"
    assert r1["already_uploaded"] is False

    # identical bytes → no-op
    r2 = (await app_client.post("/api/firefly/uploads", json={"profile_id": pid, "content": FIXTURE})).json()
    assert r2["already_uploaded"] is True and r2["id"] == r1["id"]

    # overlapping export (one extra line) → only the new line is stored
    extra = FIXTURE.replace('"=SUBTOTAL', '444-0000005-0000005,u,2026-05-01,1,New thing,u,€5.00,0,B000000009,Toys\n"=SUBTOTAL', 1)
    r3 = (await app_client.post("/api/firefly/uploads", json={"profile_id": pid, "content": extra})).json()
    assert r3["items_new"] == 1 and r3["items_duplicate"] == 5

    s = (await app_client.get("/api/firefly/orders/summary")).json()
    assert s["items"] == 6 and s["orders"] == 4 and s["items_with_shop_category"] == 5
    march = next(m for m in s["months"] if m["month"] == "2026-03")
    assert march["orders"] == 1 and march["items"] == 3 and march["total"] == "19.79"

    profiles = (await app_client.get("/api/firefly/profiles")).json()
    assert profiles[0]["items"] == 6 and profiles[0]["orders"] == 4

    # deleting the first upload removes exactly its items
    await app_client.delete(f"/api/firefly/uploads/{r1['id']}")
    assert (await app_client.get("/api/firefly/orders/summary")).json()["items"] == 1


@pytest.mark.asyncio
async def test_same_order_in_two_profiles_is_kept_apart(app_client, enabled) -> None:
    a, b = await _profile(app_client, "A"), await _profile(app_client, "B")
    await app_client.post("/api/firefly/uploads", json={"profile_id": a, "content": FIXTURE})
    r = (await app_client.post("/api/firefly/uploads", json={"profile_id": b, "content": FIXTURE})).json()
    assert r["items_new"] == 5
    await app_client.delete(f"/api/firefly/profiles/{a}")
    assert (await app_client.get("/api/firefly/orders/summary")).json()["items"] == 5


@pytest.mark.asyncio
async def test_upload_errors(app_client, enabled) -> None:
    pid = await _profile(app_client)
    bad = await app_client.post("/api/firefly/uploads", json={"profile_id": pid, "content": "x,y\n1,2\n"})
    assert bad.status_code == 400
    detail = bad.json()["detail"]
    assert detail["code"] == "columns_missing" and "order_id" in detail["missing"] and detail["columns"]
    unknown = await app_client.post("/api/firefly/uploads", json={"profile_id": 999, "content": FIXTURE})
    assert unknown.status_code == 400
    dup = await app_client.post("/api/firefly/profiles", json={"name": "Amazon A"})
    assert dup.status_code == 400


@pytest.mark.asyncio
async def test_order_routes_closed_when_disabled(app_client) -> None:
    assert (await app_client.get("/api/firefly/profiles")).status_code == 404
