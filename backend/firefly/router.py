"""HTTP routes of the Firefly III module (D-28).

``main.py`` includes the router returned by :func:`make_router`; nothing else
in ``main.py`` knows about Firefly. Dependencies that live in ``main.py``
(config access, permission checks) are injected to avoid an import cycle.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, status
from fastapi.responses import JSONResponse

from backend.firefly.client import FireflyClient, FireflyError
from backend.models import PaperlessIQConfig
from backend.settings_service import REDACTED_PLACEHOLDER

logger = logging.getLogger(__name__)

_KEEP = {"", REDACTED_PLACEHOLDER, "__KEEP__"}


def stored_token(config: PaperlessIQConfig) -> str:
    raw = config.firefly_token
    return raw.decode("latin-1") if isinstance(raw, bytes) else str(raw or "")


def client_from_config(config: PaperlessIQConfig) -> FireflyClient:
    """Build a client from saved settings (raises FireflyError if incomplete)."""
    return FireflyClient(config.firefly_url, stored_token(config))


def make_router(
    get_config: Callable[[], PaperlessIQConfig],
    require_perm: Callable[..., Any],
) -> APIRouter:
    router = APIRouter(prefix="/api/firefly", tags=["firefly"])

    def require_enabled() -> None:
        """404 for every module route while the module is off (also in no-auth dev mode)."""
        if not get_config().firefly_enabled:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Firefly III module is disabled.")

    module_deps = [Depends(require_enabled), Depends(require_perm("can_firefly"))]

    @router.get("/info", dependencies=module_deps)
    async def info() -> dict[str, Any]:
        """Connection state for the module page header (never includes the token)."""
        config = get_config()
        try:
            client = client_from_config(config)
        except FireflyError as exc:
            if exc.remote:
                logger.warning("Firefly /info failed: %s (%s)", exc.generic, exc.remote)
            return {"connected": False, "detail": exc.generic, "url": config.firefly_url}
        try:
            about = await client.about()
        except FireflyError as exc:
            if exc.remote:
                logger.warning("Firefly /info failed: %s (%s)", exc.generic, exc.remote)
            return {"connected": False, "detail": exc.generic, "url": config.firefly_url}
        finally:
            await client.aclose()
        return {"connected": True, "version": str(about.get("version") or ""), "url": config.firefly_url}

    @router.post("/test", dependencies=[Depends(require_perm("can_settings"))])
    async def test_connection(body: dict[str, Any] = Body(default_factory=dict)) -> JSONResponse:
        """Test a Firefly III connection.

        Accepts the (possibly unsaved) URL and token from the settings form. The
        *stored* token is only used together with the *stored* URL — otherwise a
        settings user could make PIQ send the saved token to an arbitrary host.
        Works while the module is disabled so it can be set up before enabling.
        """
        config = get_config()
        url = str(body.get("url") or config.firefly_url or "").strip().rstrip("/")
        url = url.removesuffix("/api/v1")
        token = str(body.get("token") or "").strip()
        if token in _KEEP:
            if url != config.firefly_url:
                return JSONResponse(content={
                    "status": "error",
                    "detail": "Enter the token again to test a different URL.",
                })
            token = stored_token(config)
        if not url.startswith(("http://", "https://")) or not token:
            return JSONResponse(content={"status": "error", "detail": "URL and token are required."})

        client = FireflyClient(url, token)
        try:
            about = await client.about()
        except FireflyError as exc:
            # generic: never relay the remote body — the URL here is user-supplied.
            return JSONResponse(content={"status": "error", "detail": exc.generic})
        except Exception:
            logger.exception("Firefly connection test failed unexpectedly")
            return JSONResponse(content={"status": "error", "detail": "An unexpected error occurred. Check server logs."})
        finally:
            await client.aclose()
        return JSONResponse(content={
            "status": "ok",
            "version": str(about.get("version") or ""),
            "api_version": str(about.get("api_version") or ""),
        })

    return router
