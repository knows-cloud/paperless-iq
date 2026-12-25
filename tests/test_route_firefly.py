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
    with patch("backend.settings_service.SettingsService.persist", new=_noop):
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
    with patch("backend.firefly.routes.context.FireflyClient", _FakeClient):
        yield _FakeClient
    _FakeClient.fail = None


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


@pytest.mark.asyncio
async def test_module_routes_404_when_disabled(app_client, restore_settings) -> None:
    restore_settings._config = restore_settings.config.model_copy(update={"firefly_enabled": False})
    resp = await app_client.get("/api/firefly/info")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_info_when_enabled(app_client, restore_settings, fake_client) -> None:
    restore_settings._config = restore_settings.config.model_copy(update={
        "firefly_enabled": True, "firefly_url": "http://ff.test", "firefly_token": b"stored",
    })

    with patch("backend.firefly.routes.context.client_from_config", lambda c: _FakeClient(c.firefly_url, "stored")):
        resp = await app_client.get("/api/firefly/info")
    assert resp.status_code == 200
    body = resp.json()
    assert body == {"connected": True, "version": "6.7.9", "url": "http://ff.test"}
    assert "stored" not in resp.text


@pytest.mark.asyncio
async def test_me_reports_can_firefly_only_when_enabled(app_client, restore_settings) -> None:
    restore_settings._config = restore_settings.config.model_copy(update={"firefly_enabled": False})
    assert (await app_client.get("/api/piq-users/me")).json()["can_firefly"] is False
    restore_settings._config = restore_settings.config.model_copy(update={"firefly_enabled": True})
    assert (await app_client.get("/api/piq-users/me")).json()["can_firefly"] is True


def test_module_perm_gate() -> None:
    from types import SimpleNamespace

    from backend.permissions import _module_disabled_detail
    off = SimpleNamespace(firefly_enabled=False, grooming_enabled=False)
    on = SimpleNamespace(firefly_enabled=True, grooming_enabled=True)
    assert "Firefly" in _module_disabled_detail("can_firefly", off)
    assert "Grooming" in _module_disabled_detail("can_groom", off)
    assert _module_disabled_detail("can_firefly", on) == ""
    assert _module_disabled_detail("can_settings", off) == ""


@pytest.mark.asyncio
async def test_changing_url_drops_stored_token(app_client, no_persist, restore_settings) -> None:
    """A stored token must never follow a URL change to another host."""
    await app_client.put("/api/settings", json={"firefly_url": "http://ff.test", "firefly_token": "stored-pat"})
    await app_client.put("/api/settings", json={"firefly_url": "http://evil.test", "firefly_token": "__REDACTED__"})
    assert restore_settings.config.firefly_token == b""
    assert (await app_client.get("/api/settings")).json()["firefly_token_stored"] is False

    # Same URL (cosmetic difference) keeps it; URL change with a new token stores the new one.
    await app_client.put("/api/settings", json={"firefly_url": "http://ff.test", "firefly_token": "pat-2"})
    await app_client.put("/api/settings", json={"firefly_url": "http://ff.test/api/v1/", "firefly_token": "__REDACTED__"})
    assert restore_settings.config.firefly_token == b"pat-2"
    await app_client.put("/api/settings", json={"firefly_url": "http://ff2.test", "firefly_token": "pat-3"})
    assert restore_settings.config.firefly_token == b"pat-3"


@pytest.mark.asyncio
async def test_connection_test_does_not_echo_remote_body(app_client) -> None:
    """The test endpoint may target any URL; it must not relay the remote server's text."""
    import httpx

    from backend.firefly.routes import context as ff_context

    real = ff_context.FireflyClient

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"message": "INTERNAL-SECRET-PAGE-CONTENT"})

    def factory(url: str, token: str):
        return real(url, token, transport=httpx.MockTransport(handler))

    with patch("backend.firefly.routes.context.FireflyClient", factory):
        resp = await app_client.post("/api/firefly/test", json={"url": "http://10.0.0.1", "token": "x"})
    assert resp.json()["status"] == "error"
    assert "HTTP 403" in resp.json()["detail"]
    assert "INTERNAL-SECRET" not in resp.text


def test_config_import_also_drops_token_on_url_change(restore_settings) -> None:
    svc = restore_settings
    svc._config = svc.config.model_copy(update={"firefly_url": "http://ff.test", "firefly_token": b"stored"})
    svc.import_config({"firefly_url": "http://evil.test", "firefly_token": "__REDACTED__"})
    assert svc.config.firefly_url == "http://evil.test"
    assert svc.config.firefly_token == b""


@pytest.mark.asyncio
async def test_info_does_not_echo_remote_body(app_client, restore_settings) -> None:
    import httpx

    from backend.firefly.client import FireflyClient

    restore_settings._config = restore_settings.config.model_copy(update={
        "firefly_enabled": True, "firefly_url": "http://ff.test", "firefly_token": b"stored",
    })

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"message": "INTERNAL-SECRET"})

    with patch("backend.firefly.routes.context.client_from_config",
               lambda c: FireflyClient(c.firefly_url, "stored", transport=httpx.MockTransport(handler))):
        resp = await app_client.get("/api/firefly/info")
    assert resp.json()["connected"] is False
    assert "INTERNAL-SECRET" not in resp.text
