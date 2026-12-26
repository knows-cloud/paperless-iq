"""Maintenance routes for the vector index.

``main.py`` includes the router returned by :func:`make_router`, passing in
``require_perm``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request

from backend.app_state import get_app_state
from backend.audit_log import AuditLogService
from backend.background import spawn
from backend.payload_backfill import backfill_payload
from backend.routers.audit import _audit_service  # pyright: ignore[reportPrivateUsage]  # package-internal


def make_router(require_perm: Callable[..., Any]) -> APIRouter:
    router = APIRouter()

    @router.post("/api/vector/backfill-payload", tags=["system"],
                 dependencies=[Depends(require_perm("can_settings"))])
    async def trigger_payload_backfill(
        request: Request,
        svc: Annotated[AuditLogService, Depends(_audit_service)],
    ) -> dict[str, str]:
        """Add storage path and document date to indexed chunks, without re-embedding."""
        state = get_app_state(request.app)
        vs, pc = state.vector_store, state.paperless_client
        if not vs or not pc:
            raise HTTPException(status_code=503, detail="Vector store or Paperless client not available.")
        if not hasattr(vs, "set_document_payload"):  # Bedrock KB
            raise HTTPException(status_code=409, detail="This vector store cannot update metadata in place.")

        actor = getattr(request.state, "user", None)
        await svc.record_event(
            action_type="reindex",
            change_source=f"user:{actor}" if actor else "system",
            new_value="payload backfill started",
        )
        spawn(backfill_payload(pc, vs))
        return {"detail": "Metadata backfill started in the background. Progress is in the server log."}

    return router
