"""HTTP routes of the approval queue: review, tracking and re-analysis.

``main.py`` includes the router returned by :func:`make_router`, passing in
``require_perm``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any, cast
from uuid import UUID

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, field_validator
from sqlalchemy import CursorResult, func, select
from sqlalchemy import delete as sa_delete
from sqlalchemy.ext.asyncio import AsyncSession

from backend.analysis_state import claim_failed, failures, record_manual_success
from backend.app_state import get_app_state
from backend.approval_queue import ApprovalQueueService
from backend.background import spawn
from backend.database import AsyncSessionLocal, get_session
from backend.document_meta import document_meta
from backend.indexing import schedule_reembed
from backend.manual_analysis import ManualAnalysisService
from backend.models import MetadataSuggestion
from backend.ollama_queue import OllamaQueue, Priority
from backend.orm_models import DocumentTrackingORM, SuggestionORM
from backend.paperless_client import PaperlessNGXClient
from backend.scheduler import retry_failed_documents
from backend.suggestion_feedback import field_acceptance

logger = logging.getLogger(__name__)

FAILED_LIMIT = 100


class ApproveBody(BaseModel):
    edits: dict[str, Any] | None = None
    apply_content: bool = False


class BulkIdsBody(BaseModel):
    ids: list[UUID]


def _queue_service(
    request: Request, session: Annotated[AsyncSession, Depends(get_session)]
) -> ApprovalQueueService:
    return ApprovalQueueService(session, get_app_state(request.app).paperless_client)


class ReanalyzeBody(BaseModel):
    suggestion_id: UUID


class RetryBody(BaseModel):
    document_ids: list[int] = []


class FailedAnalysis(BaseModel):
    document_id: int
    title: str | None
    attempts: int
    error: str | None
    last_attempt_at: datetime | None

    @field_validator("last_attempt_at")
    @classmethod
    def _utc(cls, at: datetime | None) -> datetime | None:
        # SQLite drops the zone.
        return at.replace(tzinfo=UTC) if at and not at.tzinfo else at


async def _titles(pc: PaperlessNGXClient | None, doc_ids: list[int]) -> dict[int, str]:
    """Titles from Paperless; none if it cannot be read."""
    if pc is None or not doc_ids:
        return {}
    params = {"id__in": ",".join(map(str, doc_ids)), "page_size": len(doc_ids)}
    try:
        page = await pc.get_documents_page(params, timeout=10)
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Titles of failed documents not read (%s).", type(exc).__name__)
        return {}
    return {d["id"]: d["title"] for d in page.get("results", []) if d.get("title")}


def make_router(require_perm: Callable[..., Any]) -> APIRouter:
    router = APIRouter()

    @router.post("/api/queue", tags=["queue"], response_model=MetadataSuggestion,
              dependencies=[Depends(require_perm("can_analyze"))])
    async def enqueue_suggestion(
        suggestion: MetadataSuggestion,
        svc: Annotated[ApprovalQueueService, Depends(_queue_service)],
    ) -> MetadataSuggestion:
        """Enqueue a metadata suggestion for review."""
        return await svc.enqueue(suggestion)

    @router.get("/api/queue", tags=["queue"],
             dependencies=[Depends(require_perm("can_view_queue", "can_approve"))])
    async def list_queue(
        svc: Annotated[ApprovalQueueService, Depends(_queue_service)],
        status: str | None = Query(default=None),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=20, ge=1, le=100),
    ) -> dict[str, Any]:
        """List queue entries, optionally filtered by status."""
        items, total = await svc.list(status=status, page=page, page_size=page_size)
        return {
            "items": [s.model_dump(mode="json") for s in items],
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    @router.post("/api/queue/{suggestion_id}/approve", tags=["queue"], response_model=MetadataSuggestion,
              dependencies=[Depends(require_perm("can_approve"))])
    async def approve_suggestion(
        suggestion_id: UUID,
        request: Request,
        svc: Annotated[ApprovalQueueService, Depends(_queue_service)],
        body: ApproveBody = Body(default_factory=ApproveBody),
    ) -> MetadataSuggestion:
        """Approve a suggestion, optionally with field edits."""
        actor = getattr(request.state, "user", None)
        change_source = f"user:{actor}" if actor else "human"
        try:
            result = await svc.approve(
                suggestion_id,
                edits=body.edits,
                merge_tags=False,    # frontend computes the complete final tag set
                create_missing=True, # user reviewed and approved — always create missing entities
                change_source=change_source,
                apply_content=body.apply_content,
            )
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))

        # Index the approved document into the vector store in the background
        vs = get_app_state(request.app).vector_store
        pc = get_app_state(request.app).paperless_client
        if vs and pc:
            async def _index_bg() -> None:
                try:
                    doc = await pc.get_document(result.document_id)
                    content = doc.get("content") or ""
                    if content:
                        # An emptied date, an unchanged path and unnamed custom fields keep
                        # the Paperless value: take them from the patched document.
                        stored = document_meta(doc, await pc.entity_maps_for(doc))
                        meta = {
                            "title": result.title or "",
                            "tags": result.tags,
                            "correspondent": result.correspondent or "",
                            "document_type": result.document_type or "",
                            "custom_fields": {**stored["custom_fields"], **(result.custom_fields or {})},
                            "storage_path": stored["storage_path"],
                            "created": stored["created"],
                        }
                        await schedule_reembed(result.document_id, content, meta, vs, source="approval")
                except Exception:
                    logger.debug("Post-approve indexing failed for doc %d", result.document_id, exc_info=True)
            spawn(_index_bg())

        return result

    @router.post("/api/queue/{suggestion_id}/reject", tags=["queue"], response_model=MetadataSuggestion,
              dependencies=[Depends(require_perm("can_approve"))])
    async def reject_suggestion(
        suggestion_id: UUID,
        request: Request,
        svc: Annotated[ApprovalQueueService, Depends(_queue_service)],
    ) -> MetadataSuggestion:
        """Reject a suggestion."""
        actor = getattr(request.state, "user", None)
        change_source = f"user:{actor}" if actor else "human"
        try:
            return await svc.reject(suggestion_id, change_source=change_source)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))

    @router.post("/api/queue/bulk-approve", tags=["queue"],
              dependencies=[Depends(require_perm("can_approve"))])
    async def bulk_approve(
        body: BulkIdsBody,
        request: Request,
        svc: Annotated[ApprovalQueueService, Depends(_queue_service)],
    ) -> dict[str, Any]:
        """Bulk-approve a list of suggestions."""
        actor = getattr(request.state, "user", None)
        try:
            results = await svc.bulk_approve(
                body.ids,
                change_source=f"user:{actor}" if actor else "human",
                create_missing=True,  # human reviewed and approved — same as single approve
            )
            return {"approved": [s.model_dump(mode="json") for s in results]}
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))

    @router.post("/api/queue/bulk-reject", tags=["queue"],
              dependencies=[Depends(require_perm("can_approve"))])
    async def bulk_reject(
        body: BulkIdsBody,
        svc: Annotated[ApprovalQueueService, Depends(_queue_service)],
    ) -> dict[str, Any]:
        """Bulk-reject a list of suggestions."""
        try:
            results = await svc.bulk_reject(body.ids)
            return {"rejected": [s.model_dump(mode="json") for s in results]}
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))

    @router.post("/api/queue/empty", tags=["queue"],
              dependencies=[Depends(require_perm("can_approve"))])
    async def empty_queue(
        svc: Annotated[ApprovalQueueService, Depends(_queue_service)],
    ) -> dict[str, Any]:
        """Reject all pending suggestions (empty the queue).

        Clutter-clearing, not judgment: neither feedback nor grooming dismissals are written,
        so a later scan may re-suggest what was wiped here.
        """
        pending, _total = await svc.list(status="pending", page=1, page_size=10000)
        rejected = 0
        for s in pending:
            try:
                await svc.reject(s.id, record_judgment=False)
                rejected += 1
            except ValueError:
                pass
        return {"rejected_count": rejected}

    @router.get("/api/tracking/stats", tags=["queue"],
             dependencies=[Depends(require_perm("can_view_queue", "can_approve"))])
    async def tracking_stats(
        session: Annotated[AsyncSession, Depends(get_session)],
    ) -> dict[str, Any]:
        """Return document tracking and suggestion statistics."""
        tracked = (await session.execute(select(func.count()).select_from(DocumentTrackingORM))).scalar_one()
        pending = (await session.execute(select(func.count()).select_from(SuggestionORM).where(SuggestionORM.status == "pending"))).scalar_one()
        approved = (await session.execute(select(func.count()).select_from(SuggestionORM).where(SuggestionORM.status == "approved"))).scalar_one()
        rejected = (await session.execute(select(func.count()).select_from(SuggestionORM).where(SuggestionORM.status == "rejected"))).scalar_one()
        return {
            "tracked_documents": tracked,
            "suggestions_pending": pending,
            "suggestions_approved": approved,
            "suggestions_rejected": rejected,
            "field_acceptance": await field_acceptance(session),
        }

    @router.get("/api/tracking/failures", tags=["queue"],
             dependencies=[Depends(require_perm("can_view_queue", "can_approve"))])
    async def analysis_failures(
        request: Request,
        session: Annotated[AsyncSession, Depends(get_session)],
    ) -> dict[str, Any]:
        """Documents whose automated analysis failed for good, newest first."""
        retrying, total, rows = await failures(session, FAILED_LIMIT)
        titles = await _titles(
            get_app_state(request.app).paperless_client, [r.document_id for r in rows]
        )
        return {
            "retrying": retrying,
            "failed_total": total,
            "failed": [
                FailedAnalysis(
                    document_id=r.document_id,
                    title=titles.get(r.document_id),
                    attempts=r.analysis_attempts,
                    error=r.last_analysis_error,
                    last_attempt_at=r.last_attempt_at,
                ).model_dump(mode="json")
                for r in rows
            ],
        }

    @router.post("/api/tracking/failures/retry", tags=["queue"],
              dependencies=[Depends(require_perm("can_analyze"))])
    async def retry_failures(
        request: Request,
        session: Annotated[AsyncSession, Depends(get_session)],
        body: RetryBody = Body(default_factory=RetryBody),
    ) -> dict[str, int]:
        """Analyze failed documents again in the background (all if no IDs are given)."""
        state = get_app_state(request.app)
        if state.manual_analysis_svc is None or state.paperless_client is None:
            raise HTTPException(status_code=503, detail="Analysis service not configured.")
        doc_ids = await claim_failed(session, body.document_ids)
        if doc_ids:
            spawn(retry_failed_documents(request.app, doc_ids))
        return {"started": len(doc_ids)}

    @router.post("/api/tracking/reset", tags=["queue"],
              dependencies=[Depends(require_perm("can_settings"))])
    async def reset_tracking(
        session: Annotated[AsyncSession, Depends(get_session)],
    ) -> dict[str, Any]:
        """Clear the document tracking table so all inbox documents are re-processed.

        Does NOT delete suggestions — only resets the 'seen' status so the
        inbox monitor will pick up documents again.
        """
        result = await session.execute(sa_delete(DocumentTrackingORM))
        await session.commit()
        cleared = cast(CursorResult[Any], result).rowcount
        logger.info("Reset document tracking: cleared %d entries.", cleared)
        return {"cleared": cleared}

    @router.post("/api/tracking/reset-rejected", tags=["queue"],
              dependencies=[Depends(require_perm("can_settings"))])
    async def reset_rejected(
        session: Annotated[AsyncSession, Depends(get_session)],
    ) -> dict[str, Any]:
        """Delete all rejected suggestions and clear their tracking entries.

        This allows rejected documents to be re-analyzed by the inbox monitor.
        """
        # Get document IDs of rejected suggestions
        r = await session.execute(
            select(SuggestionORM.document_id).where(SuggestionORM.status == "rejected")
        )
        rejected_doc_ids = [row[0] for row in r.all()]

        # Delete rejected suggestions
        del_result = await session.execute(
            sa_delete(SuggestionORM).where(SuggestionORM.status == "rejected")
        )
        deleted_suggestions = cast(CursorResult[Any], del_result).rowcount

        # Clear tracking for those documents so they get re-processed
        if rejected_doc_ids:
            await session.execute(
                sa_delete(DocumentTrackingORM).where(
                    DocumentTrackingORM.document_id.in_(rejected_doc_ids)
                )
            )

        await session.commit()
        logger.info("Reset rejected: deleted %d suggestions, cleared tracking for %d documents.",
                    deleted_suggestions, len(rejected_doc_ids))
        return {"deleted_suggestions": deleted_suggestions, "cleared_tracking": len(rejected_doc_ids)}

    @router.post("/api/queue/reanalyze", tags=["queue"],
              dependencies=[Depends(require_perm("can_analyze"))])
    async def reanalyze_queue_item(
        body: ReanalyzeBody,
        request: Request,
        svc: Annotated[ApprovalQueueService, Depends(_queue_service)],
        session: Annotated[AsyncSession, Depends(get_session)],
    ) -> dict[str, Any]:
        """Re-analyze a queued document: analyze fresh first, then reject old and enqueue new."""
        manual_svc: ManualAnalysisService | None = get_app_state(request.app).manual_analysis_svc
        if manual_svc is None:
            raise HTTPException(status_code=503, detail="Analysis service not configured.")

        # Get the old suggestion to find the document ID
        row = await session.get(SuggestionORM, str(body.suggestion_id))
        if row is None:
            raise HTTPException(status_code=404, detail="Suggestion not found.")
        doc_id = row.document_id

        # Analyze fresh FIRST — if this fails, the old suggestion stays
        try:
            queue: OllamaQueue | None = get_app_state(request.app).ollama_queue
            if queue:
                suggestion = await queue.submit(
                    Priority.ANALYSIS,
                    lambda: manual_svc.analyze(doc_id),
                    label=f"Re-analyzing doc {doc_id}",
                )
            else:
                suggestion = await manual_svc.analyze(doc_id)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Re-analysis failed (original kept): {exc}")

        # Only reject the old one after successful analysis. This is a swap, not a
        # judgment — don't record it as one.
        try:
            await svc.reject(body.suggestion_id, record_judgment=False)
        except ValueError:
            pass

        enqueued = await svc.enqueue(suggestion)
        await record_manual_success(session, doc_id)
        return enqueued.model_dump(mode="json")

    @router.post("/api/queue/reanalyze-all", tags=["queue"],
              dependencies=[Depends(require_perm("can_analyze"))])
    async def reanalyze_all_queue(
        request: Request,
        svc: Annotated[ApprovalQueueService, Depends(_queue_service)],
    ) -> dict[str, Any]:
        """Re-analyze all pending queue items in the background.

        Each item is re-analyzed individually: the old suggestion is only
        rejected after the new analysis succeeds.
        """
        manual_svc: ManualAnalysisService | None = get_app_state(request.app).manual_analysis_svc
        if manual_svc is None:
            raise HTTPException(status_code=503, detail="Analysis service not configured.")

        pending, _ = await svc.list(status="pending", page=1, page_size=10000)
        items = [(s.id, s.document_id) for s in pending]

        oq: OllamaQueue | None = get_app_state(request.app).ollama_queue

        async def _reanalyze_bg() -> None:
            for old_id, doc_id in items:
                try:
                    if oq:
                        suggestion = await oq.submit(
                            Priority.ANALYSIS,
                            lambda did=doc_id: manual_svc.analyze(did),
                            label=f"Re-analyzing doc {doc_id}",
                        )
                    else:
                        suggestion = await manual_svc.analyze(doc_id)
                    async with AsyncSessionLocal() as session:
                        q = ApprovalQueueService(session, get_app_state(request.app).paperless_client)
                        # Reject old only after successful analysis — a swap, not
                        # a judgment: don't record it as one.
                        try:
                            await q.reject(old_id, record_judgment=False)
                        except ValueError:
                            pass
                        await q.enqueue(suggestion)
                        await record_manual_success(session, doc_id)
                        logger.info("Re-analyzed doc %d successfully.", doc_id)
                except Exception:
                    logger.exception("Re-analysis failed for doc %d (original kept)", doc_id)

        spawn(_reanalyze_bg())
        return {"detail": f"Re-analyzing {len(items)} documents in background."}

    return router
