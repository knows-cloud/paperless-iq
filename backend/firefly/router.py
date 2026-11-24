"""HTTP routes of the Firefly III module (D-28).

``main.py`` includes the router returned by :func:`make_router`; nothing else
in ``main.py`` knows about Firefly. Dependencies that live in ``main.py``
(config access, permission checks) are injected to avoid an import cycle.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database import get_session
from backend.firefly import service
from backend.firefly.client import FireflyClient, FireflyError
from backend.firefly.orders import MAX_FILE_BYTES, PARSERS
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


class ProfileCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    parser: str = "azad_items_csv"


class UploadBody(BaseModel):
    profile_id: int
    filename: str = Field(default="", max_length=255)
    # File text read in the browser. JSON instead of multipart keeps the app
    # free of an extra form-parsing dependency; size is capped below.
    content: str = Field(max_length=MAX_FILE_BYTES)


def _bad_request(exc: Exception) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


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

    # ── Shop order import (Step 3) ───────────────────────────────────────────

    @router.get("/parsers", dependencies=module_deps)
    async def parsers() -> list[dict[str, str]]:
        return [{"key": k, "shop": v[0], "label": v[1]} for k, v in PARSERS.items()]

    @router.get("/profiles", dependencies=module_deps)
    async def list_profiles(session: AsyncSession = Depends(get_session)) -> list[dict[str, Any]]:
        return await service.list_profiles(session)

    @router.post("/profiles", dependencies=module_deps)
    async def create_profile(body: ProfileCreate, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
        try:
            p = await service.create_profile(session, body.name, body.parser)
        except service.OrderImportError as exc:
            raise _bad_request(exc) from exc
        await session.commit()
        return {"id": p.id, "name": p.name, "shop": p.shop, "parser": p.parser, "items": 0, "orders": 0}

    @router.delete("/profiles/{profile_id}", dependencies=module_deps)
    async def delete_profile(profile_id: int, session: AsyncSession = Depends(get_session)) -> dict[str, str]:
        await service.delete_profile(session, profile_id)
        await session.commit()
        return {"detail": "deleted"}

    @router.post("/uploads", dependencies=module_deps)
    async def upload(body: UploadBody, request: Request, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
        try:
            result = await service.import_file(
                session, body.profile_id, body.filename, body.content,
                username=str(getattr(request.state, "user", "") or ""),
            )
        except service.OrderImportError as exc:
            raise _bad_request(exc) from exc
        await session.commit()
        return result

    @router.get("/uploads", dependencies=module_deps)
    async def list_uploads(session: AsyncSession = Depends(get_session)) -> list[dict[str, Any]]:
        return await service.list_uploads(session)

    @router.delete("/uploads/{upload_id}", dependencies=module_deps)
    async def delete_upload(upload_id: int, session: AsyncSession = Depends(get_session)) -> dict[str, str]:
        await service.delete_upload(session, upload_id)
        await session.commit()
        return {"detail": "deleted"}

    @router.get("/orders/summary", dependencies=module_deps)
    async def summary(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
        return await service.order_summary(session)

    return router
