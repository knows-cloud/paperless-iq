"""/api/contracts/setup: states per field, creating only what is missing, permissions."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app_state import get_app_state
from backend.contracts import fields
from backend.contracts.router import make_router
from backend.database import get_session
from backend.models import PaperlessIQConfig
from backend.orm_models import UserPermissionsORM
from backend.paperless_client import PaperlessNGXClient
from backend.permissions import require_perm

URL = "/api/contracts/setup"

NOTICE_OPTIONS = ["12 Monate", "6 Monate", "3 Monate", "1 Monat", "14 Tage", "1 Tag"]


def _select(name: str, labels: list[str]) -> dict[str, Any]:
    options = [{"id": f"o{i}", "label": label} for i, label in enumerate(labels)]
    return {"name": name, "data_type": "select", "extra_data": {"select_options": options}}


def _plain(name: str, data_type: str) -> dict[str, Any]:
    return {"name": name, "data_type": data_type, "extra_data": None}


class _Paperless:
    """In-memory ``/api/custom_fields/`` and ``/api/tags/``."""

    def __init__(self, custom_fields: list[dict[str, Any]], tags: list[str]) -> None:
        self.items: dict[str, list[dict[str, Any]]] = {
            "custom_fields": [{"id": i, **f} for i, f in enumerate(custom_fields, 1)],
            "tags": [{"id": i, "name": n} for i, n in enumerate(tags, 1)],
        }
        self.posted: list[tuple[str, dict[str, Any]]] = []
        self.fail_with: int | None = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.fail_with:
            return httpx.Response(self.fail_with, text="INTERNAL-PAGE-CONTENT")
        entity = request.url.path.strip("/").split("/")[-1]
        if request.method == "GET":
            return httpx.Response(200, json={"results": self.items[entity], "next": None})
        assert request.method == "POST", "existing items are never changed"
        body = json.loads(request.content)
        self.posted.append((entity, body))
        self.items[entity].append({"id": len(self.items[entity]) + 1, **body})
        return httpx.Response(201, json=self.items[entity][-1])

    def client(self) -> PaperlessNGXClient:
        return PaperlessNGXClient(
            "http://paperless.test", "tok", transport=httpx.MockTransport(self.handle)
        )


def _use(paperless: _Paperless) -> None:
    from backend.main import app

    get_app_state(app).paperless_client = paperless.client()


def _states(body: dict[str, Any]) -> dict[str, str]:
    return {f["name"]: f["state"] for f in body["fields"]}


@pytest.mark.asyncio
async def test_empty_paperless_reports_everything_missing(app_client) -> None:
    _use(_Paperless([], []))
    body = (await app_client.get(URL)).json()
    assert _states(body) == dict.fromkeys(fields.FIELDS, "missing")
    assert body["tag_name"] == "Fristen prüfen"
    assert body["tag_exists"] is False


@pytest.mark.asyncio
async def test_each_state(app_client) -> None:
    paperless = _Paperless(
        [
            _plain("vertragsende", "string"),  # found ignoring case, wrong type
            _select("Kündigungsfrist", ["3 Monate"]),
            _select("Verlängerung", ["12 Monate"]),
            _plain("Vertragsnummer", "string"),
        ],
        ["fristen prüfen"],
    )
    _use(paperless)
    body = (await app_client.get(URL)).json()
    assert _states(body) == {
        "Vertragsende": "wrong_type",
        "Kündigungsfrist": "missing_options",
        "Verlängerung": "missing_options",
        "Vertragsnummer": "ok",
        "Vertragsstatus": "missing",
    }
    by_name = {f["name"]: f for f in body["fields"]}
    assert by_name["Kündigungsfrist"]["missing_options"] == [
        o for o in NOTICE_OPTIONS if o != "3 Monate"
    ]
    assert by_name["Verlängerung"]["expected_types"] == ["string", "select"]
    assert body["tag_exists"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "renewal",
    [
        _plain("Verlängerung", "string"),
        _select(
            "Verlängerung",
            ["12 Monate", "24 Monate", "Monatlich", "endet automatisch", "unbefristet"],
        ),
    ],
)
async def test_renewal_accepts_string_or_complete_select(app_client, renewal) -> None:
    _use(_Paperless([renewal], []))
    body = (await app_client.get(URL)).json()
    assert _states(body)["Verlängerung"] == "ok"


@pytest.mark.asyncio
async def test_post_creates_only_missing_items_once(app_client) -> None:
    paperless = _Paperless(
        [_plain("Vertragsende", "string"), _select("Kündigungsfrist", [])], []
    )
    _use(paperless)

    body = (await app_client.post(URL)).json()

    assert paperless.posted == [
        ("custom_fields", {"name": "Verlängerung", "data_type": "string"}),
        ("custom_fields", {"name": "Vertragsnummer", "data_type": "string"}),
        (
            "custom_fields",
            {
                "name": "Vertragsstatus",
                "data_type": "select",
                "extra_data": {"select_options": [{"label": "aktiv"}, {"label": "inaktiv"}]},
            },
        ),
        ("tags", {"name": "Fristen prüfen"}),
    ]
    assert _states(body)["Vertragsende"] == "wrong_type"
    assert _states(body)["Kündigungsfrist"] == "missing_options"
    assert _states(body)["Vertragsstatus"] == "ok"
    assert body["tag_exists"] is True

    paperless.posted.clear()
    assert (await app_client.post(URL)).status_code == 200
    assert paperless.posted == []


@pytest.mark.asyncio
async def test_paperless_error_is_not_echoed(app_client) -> None:
    paperless = _Paperless([], [])
    paperless.fail_with = 403
    _use(paperless)
    resp = await app_client.post(URL)
    assert resp.status_code == 502
    assert resp.json()["detail"] == "Paperless NGX request failed (HTTP 403)."


@pytest.mark.asyncio
async def test_503_without_paperless(app_client) -> None:
    assert (await app_client.get(URL)).status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize(("can_settings", "expected"), [(False, 403), (True, 200)])
async def test_setup_needs_can_settings(
    db_engine, monkeypatch, can_settings: bool, expected: int
) -> None:
    monkeypatch.setattr("backend.permissions._is_auth_required", lambda: True)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        session.add(
            UserPermissionsORM(username="user", can_access=True, can_settings=can_settings)
        )
        await session.commit()

    async def _session():
        async with factory() as session:
            yield session

    app = FastAPI()

    @app.middleware("http")
    async def _login(request: Request, call_next):
        request.state.user = "user"
        return await call_next(request)

    app.include_router(make_router(PaperlessIQConfig, require_perm))
    app.dependency_overrides[get_session] = _session
    paperless = _Paperless([], [])
    get_app_state(app).paperless_client = paperless.client()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for method in ("GET", "POST"):
            assert (await client.request(method, URL)).status_code == expected
    assert bool(paperless.posted) is can_settings


@pytest.mark.asyncio
async def test_contract_settings_are_saved(app_client, monkeypatch) -> None:
    async def _noop(self: object) -> None:
        pass

    monkeypatch.setattr("backend.settings_service.SettingsService.persist", _noop)
    before = (await app_client.get("/api/settings")).json()
    assert before["contracts_enabled"] is False
    assert before["contract_document_type_ids"] == []

    changed = {"contracts_enabled": True, "contract_document_type_ids": [3, 7]}
    assert (await app_client.put("/api/settings", json=changed)).status_code == 200
    after = (await app_client.get("/api/settings")).json()
    assert {key: after[key] for key in changed} == changed
