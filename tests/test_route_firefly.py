"""HTTP route tests for the Firefly III module settings + connection test."""

from __future__ import annotations

from typing import ClassVar
from unittest.mock import patch

import pytest

from backend.firefly.client import FireflyError


@pytest.fixture
def no_persist():
    async def _noop(self=None):
        pass
    with patch("backend.settings_service.SettingsService._persist", new=_noop):
        yield


@pytest.fixture
def restore_settings():
    from backend.main import _settings_svc
    saved = _settings_svc._config
    yield _settings_svc
    _settings_svc._config = saved


class _FakeClient:
    """Stands in for FireflyClient; records the URL/token it was built with."""

    instances: ClassVar[list[_FakeClient]] = []
    fail: ClassVar[str | None] = None

    def __init__(self, url: str, token: str) -> None:
        self.url, self.token = url, token
        _FakeClient.instances.append(self)

    async def about(self) -> dict:
        if _FakeClient.fail:
            raise FireflyError(_FakeClient.fail, 401)
        return {"version": "6.7.9", "api_version": "6.7.9"}

    async def aclose(self) -> None:
        pass


@pytest.fixture
def fake_client():
    _FakeClient.instances = []
    _FakeClient.fail = None
    with patch("backend.firefly.router.FireflyClient", _FakeClient):
        yield _FakeClient


@pytest.mark.asyncio
async def test_token_is_stored_masked(app_client, no_persist, restore_settings) -> None:
    resp = await app_client.put("/api/settings", json={
        "firefly_url": "http://ff.test/api/v1/", "firefly_token": "secret-pat-123",
    })
    assert resp.status_code == 200, resp.text
    body = (await app_client.get("/api/settings")).json()
    assert body["firefly_url"] == "http://ff.test"
    assert body["firefly_token"] == "__REDACTED__"
    assert body["firefly_token_stored"] is True
    assert "secret-pat-123" not in (await app_client.get("/api/settings")).text

    # Saving the redacted placeholder keeps the stored token.
    resp = await app_client.put("/api/settings", json={"firefly_token": "__REDACTED__"})
    assert resp.status_code == 200
    assert restore_settings.config.firefly_token == b"secret-pat-123"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    {"firefly_url": "ftp://ff.test"},
    {"firefly_timezone": "Mars/Base"},
    {"firefly_order_regex": "(unclosed"},
    {"firefly_tag_prefix": "Has Space"},
    {"firefly_rematch_cron": "not a cron"},
])
async def test_invalid_firefly_settings_rejected(app_client, no_persist, restore_settings, bad) -> None:
    resp = await app_client.put("/api/settings", json=bad)
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_connection_test_with_typed_values(app_client, fake_client) -> None:
    resp = await app_client.post("/api/firefly/test", json={"url": "http://ff.test/", "token": "typed"})
    assert resp.json() == {"status": "ok", "version": "6.7.9", "api_version": "6.7.9"}
    assert fake_client.instances[0].url == "http://ff.test"
    assert fake_client.instances[0].token == "typed"


@pytest.mark.asyncio
async def test_stored_token_only_sent_to_stored_url(app_client, no_persist, restore_settings, fake_client) -> None:
    await app_client.put("/api/settings", json={"firefly_url": "http://ff.test", "firefly_token": "stored-pat"})

    ok = await app_client.post("/api/firefly/test", json={"url": "http://ff.test", "token": "__REDACTED__"})
    assert ok.json()["status"] == "ok"
    assert fake_client.instances[-1].token == "stored-pat"

    n = len(fake_client.instances)
    other = await app_client.post("/api/firefly/test", json={"url": "http://evil.test", "token": ""})
    assert other.json()["status"] == "error"
    assert len(fake_client.instances) == n  # no request was made with the stored token


@pytest.mark.asyncio
async def test_connection_test_reports_error(app_client, fake_client) -> None:
    fake_client.fail = "Firefly III rejected the token (401)."
    resp = await app_client.post("/api/firefly/test", json={"url": "http://ff.test", "token": "bad"})
    assert resp.json() == {"status": "error", "detail": "Firefly III rejected the token (401)."}


@pytest.mark.asyncio
async def test_connection_test_requires_url_and_token(app_client) -> None:
    resp = await app_client.post("/api/firefly/test", json={})
    assert resp.json()["status"] == "error"
