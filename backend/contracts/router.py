"""HTTP routes of the contracts module (D-28).

``main.py`` includes the router returned by :func:`make_router`. The setup routes work
while the module is off, so Paperless can be prepared before switching it on; every
other module route must answer 404 then.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app_state import get_app_state
from backend.contracts import apply
from backend.contracts.backfill import Backfill, BackfillStatus, pending_count
from backend.contracts.proposals import ProposalPage, Status, proposal_page
from backend.contracts.setup import SetupStatus, check_setup, create_missing
from backend.database import get_session
from backend.models import PaperlessIQConfig
from backend.paperless_client import PaperlessNGXClient

logger = logging.getLogger(__name__)


async def _with_paperless[T](request: Request, action: Callable[[PaperlessNGXClient], Awaitable[T]]) -> T:
    paperless = get_app_state(request.app).paperless_client
    if paperless is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Paperless NGX not configured."
        )
    try:
        return await action(paperless)
    except httpx.HTTPError as exc:
        logger.warning("Contracts: Paperless call failed: %r", exc)
        reason = (
            f"HTTP {exc.response.status_code}"
            if isinstance(exc, httpx.HTTPStatusError)
            else "not reachable"
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Paperless NGX request failed ({reason}).",
        ) from exc


class Decision(BaseModel):
    id: int
    status: Status


@contextmanager
def _decision_errors() -> Generator[None]:
    try:
        yield
    except apply.DecisionError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc


def _add_decisions(router: APIRouter, dependencies: list[Any], deciding: asyncio.Lock) -> None:
    @router.post("/proposals/{proposal_id}/accept", dependencies=dependencies)
    async def accept_proposal(
        request: Request,
        proposal_id: int,
        session: Annotated[AsyncSession, Depends(get_session)],
        body: Annotated[apply.AcceptBody | None, Body()] = None,
    ) -> Decision:
        """Write the proposal, with the reviewer's edits, to its target document."""
        with _decision_errors():
            async with deciding:
                await _with_paperless(request, lambda p: apply.accept(
                    session, p, proposal_id, body.edits if body else {},
                    actor=getattr(request.state, "user", None),
                    vector_store=get_app_state(request.app).vector_store,
                ))
        return Decision(id=proposal_id, status="accepted")

    @router.post("/proposals/{proposal_id}/reject", dependencies=dependencies)
    async def reject_proposal(
        request: Request,
        proposal_id: int,
        session: Annotated[AsyncSession, Depends(get_session)],
    ) -> Decision:
        """Discard the proposal; Paperless is not touched."""
        with _decision_errors():
            async with deciding:
                await apply.reject(session, proposal_id, actor=getattr(request.state, "user", None))
        return Decision(id=proposal_id, status="rejected")


def make_router(
    get_config: Callable[[], PaperlessIQConfig],
    require_perm: Callable[..., Any],
) -> APIRouter:
    router = APIRouter(prefix="/api/contracts", tags=["contracts"])
    settings_only = [Depends(require_perm("can_settings"))]
    # One decision at a time (a double click must not write twice), and none while a scan writes.
    deciding = asyncio.Lock()
    backfill = Backfill(get_config, deciding)

    def require_enabled() -> None:
        if not get_config().contracts_enabled:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Contracts module is disabled.")

    def module_route(*perms: str) -> list[Any]:
        return [Depends(require_enabled), Depends(require_perm(*perms))]

    async def backfill_status(request: Request) -> BackfillStatus:
        current = backfill.status.model_copy()
        if not backfill.running:  # a run counts down by itself; no need to list Paperless per poll
            config = get_config()
            current.pending = await _with_paperless(request, lambda p: pending_count(p, config))
        return current

    @router.get("/setup", dependencies=settings_only)
    async def get_setup(request: Request) -> SetupStatus:
        """State of the custom fields and the tag the module needs."""
        return await _with_paperless(request, check_setup)

    @router.post("/setup", dependencies=settings_only)
    async def post_setup(request: Request) -> SetupStatus:
        """Create what is missing in Paperless and return the new state."""
        return await _with_paperless(request, create_missing)

    @router.get("/backfill", dependencies=module_route("can_view_queue", "can_approve"))
    async def get_backfill(request: Request) -> BackfillStatus:
        """The last or current scan and the LLM calls still to make."""
        return await backfill_status(request)

    @router.post("/backfill", dependencies=module_route("can_approve"))
    async def post_backfill(request: Request) -> BackfillStatus:
        """Read the existing contract documents in the background."""
        app = get_app_state(request.app)
        if backfill.running:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A backfill is already running.")
        if not get_config().contract_document_type_ids:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="No contract document types selected."
            )
        if app.paperless_client is None or app.providers is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Paperless NGX or the LLM provider is not configured.",
            )
        backfill.start(app, app.paperless_client)
        return backfill.status.model_copy()

    @router.post("/backfill/cancel", dependencies=module_route("can_approve"))
    async def cancel_backfill(request: Request) -> BackfillStatus:
        """Stop after the current document."""
        backfill.cancel()
        return await backfill_status(request)

    @router.get("/proposals", dependencies=module_route("can_view_queue", "can_approve"))
    async def get_proposals(
        request: Request,
        state: Annotated[Status | None, Query(alias="status")] = None,
        page: Annotated[int, Query(ge=1)] = 1,
        page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    ) -> ProposalPage:
        """The proposals of the backfill, last updated first."""
        return await _with_paperless(
            request, lambda p: proposal_page(p, status=state, page=page, page_size=page_size)
        )

    _add_decisions(router, module_route("can_approve"), deciding)
    return router
