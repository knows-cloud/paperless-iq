"""Connection state and the settings-form connection test."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Body, Depends
from fastapi.responses import JSONResponse

from backend.firefly.client import FireflyError
from backend.firefly.routes import context
from backend.firefly.routes.context import FireflyContext, stored_token
from backend.settings_service import REDACTED_PLACEHOLDER

logger = logging.getLogger(__name__)

_KEEP = {"", REDACTED_PLACEHOLDER, "__KEEP__"}


def register(router: APIRouter, ctx: FireflyContext) -> None:
    get_config, require_perm, module_deps = ctx.get_config, ctx.require_perm, ctx.module_deps

    @router.get("/info", dependencies=module_deps)
    async def info() -> dict[str, Any]:
        """Connection state for the module page header (never includes the token)."""
        config = get_config()
        try:
            client = context.client_from_config(config)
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

        client = context.FireflyClient(url, token)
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
