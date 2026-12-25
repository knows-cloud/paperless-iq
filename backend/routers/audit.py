"""HTTP routes of the audit log: query and export.

``main.py`` includes the router returned by :func:`make_router`, passing in
``require_perm``.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from backend.audit_log import AuditLogService, rows_to_csv
from backend.database import get_session


def _audit_service(session: Annotated[AsyncSession, Depends(get_session)]) -> AuditLogService:
    return AuditLogService(session)


def make_router(require_perm: Callable[..., Any]) -> APIRouter:
    router = APIRouter()

    @router.get("/api/audit", tags=["audit"])
    async def query_audit_log(
        svc: Annotated[AuditLogService, Depends(_audit_service)],
        document_id: int | None = Query(default=None),
        date_from: datetime | None = Query(default=None),
        date_to: datetime | None = Query(default=None),
        change_source: str | None = Query(default=None),
        action_type: str | None = Query(default=None),
        field_name: str | None = Query(default=None),
        document_title: str | None = Query(default=None, description="Substring match on document title"),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        """Query audit log entries with optional filters."""
        items, total = await svc.query(
            document_id=document_id,
            date_from=date_from,
            date_to=date_to,
            change_source=change_source,
            action_type=action_type,
            field_name=field_name,
            document_title_pattern=document_title,
            page=page,
            page_size=page_size,
        )
        return {
            "items": [e.model_dump(mode="json") for e in items],
            "total": total,
            "page": page,
            "page_size": page_size,
        }


    @router.get("/api/audit/export", tags=["audit"],
             dependencies=[Depends(require_perm("can_settings"))])
    async def export_audit_log(
        svc: Annotated[AuditLogService, Depends(_audit_service)],
        document_id: int | None = Query(default=None),
        date_from: datetime | None = Query(default=None),
        date_to: datetime | None = Query(default=None),
        change_source: str | None = Query(default=None),
        action_type: str | None = Query(default=None),
        field_name: str | None = Query(default=None),
        document_title: str | None = Query(default=None),
        fmt: str = Query(default="csv", pattern="^(csv|json)$"),
    ) -> Response:
        """Export filtered audit log entries as CSV or JSON."""
        rows = await svc.export_rows(
            document_id=document_id,
            date_from=date_from,
            date_to=date_to,
            change_source=change_source,
            action_type=action_type,
            field_name=field_name,
            document_title_pattern=document_title,
        )
        if fmt == "csv":
            content = rows_to_csv(rows)
            return Response(
                content=content,
                media_type="text/csv",
                headers={"Content-Disposition": "attachment; filename=audit_log.csv"},
            )
        import json as _json_mod
        content_json = _json_mod.dumps([e.model_dump(mode="json") for e in rows], indent=2, default=str)
        return Response(
            content=content_json,
            media_type="application/json",
            headers={"Content-Disposition": "attachment; filename=audit_log.json"},
        )

    return router
