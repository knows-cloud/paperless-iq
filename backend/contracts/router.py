"""HTTP routes of the contracts module (D-28).

``main.py`` includes the router returned by :func:`make_router`. The setup routes work
while the module is off, so Paperless can be prepared before switching it on; every
other module route must answer 404 then.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status

from backend.app_state import get_app_state
from backend.contracts.setup import SetupStatus, check_setup, create_missing
from backend.models import PaperlessIQConfig
from backend.paperless_client import PaperlessNGXClient

logger = logging.getLogger(__name__)


async def _with_paperless(
    request: Request, action: Callable[[PaperlessNGXClient], Awaitable[SetupStatus]]
) -> SetupStatus:
    paperless = get_app_state(request.app).paperless_client
    if paperless is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Paperless NGX not configured."
        )
    try:
        return await action(paperless)
    except httpx.HTTPError as exc:
        logger.warning("Contracts setup: Paperless call failed: %r", exc)
        reason = (
            f"HTTP {exc.response.status_code}"
            if isinstance(exc, httpx.HTTPStatusError)
            else "not reachable"
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Paperless NGX request failed ({reason}).",
        ) from exc


def make_router(
    get_config: Callable[[], PaperlessIQConfig],  # noqa: ARG001 - for the 404 gate of later routes
    require_perm: Callable[..., Any],
) -> APIRouter:
    router = APIRouter(prefix="/api/contracts", tags=["contracts"])
    settings_only = [Depends(require_perm("can_settings"))]

    @router.get("/setup", dependencies=settings_only)
    async def get_setup(request: Request) -> SetupStatus:
        """State of the custom fields and the tag the module needs."""
        return await _with_paperless(request, check_setup)

    @router.post("/setup", dependencies=settings_only)
    async def post_setup(request: Request) -> SetupStatus:
        """Create what is missing in Paperless and return the new state."""
        return await _with_paperless(request, create_missing)

    return router
