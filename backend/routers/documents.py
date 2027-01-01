"""HTTP routes for documents: Paperless proxy and lists, and analysis.

``main.py`` includes the router returned by :func:`make_router`, passing in
``require_perm`` and the app (importing ``main.py`` here would be a cycle).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import suppress
from typing import Any

import httpx
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from backend.analysis_state import record_manual_success
from backend.app_state import get_app_state
from backend.approval_queue import ApprovalQueueService
from backend.audit_log import AuditLogService
from backend.background import spawn
from backend.database import AsyncSessionLocal
from backend.manual_analysis import ManualAnalysisService
from backend.models import VisionAnalysisResult
from backend.ollama_queue import OllamaQueue, Priority
from backend.paperless_client import PaperlessNGXClient
from backend.pdf_utils import get_page_count

logger = logging.getLogger(__name__)


class AnalyzeBody(BaseModel):
    document_id: int
    provider: str | None = None
    model: str | None = None


class VisionAnalyzeBody(BaseModel):
    document_id: int
    include_content: bool = False
    max_pages: int | None = None


class UpdateContentBody(BaseModel):
    content: str


def make_router(require_perm: Callable[..., Any], app: FastAPI) -> APIRouter:
    router = APIRouter()

    @router.get("/api/documents/{document_id}/tags", tags=["documents"])
    async def get_document_existing_tags(document_id: int, request: Request) -> list[str]:
        """Fetch the existing tag names for a document from Paperless NGX."""
        pc = get_app_state(request.app).paperless_client
        if not pc:
            raise HTTPException(status_code=503, detail="Paperless NGX not configured.")
        try:
            tag_ids = (await pc.get_document(document_id)).get("tags", [])
            if not tag_ids:
                return []
            # Resolve IDs to names; no names if Paperless refuses the tag list
            id_to_name: dict[int, str] = {}
            with suppress(httpx.HTTPStatusError):
                _, id_to_name = await pc.list_entities_with_map("tags")
            return [id_to_name[tid] for tid in tag_ids if tid in id_to_name]
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))


    @router.get("/api/documents/{document_id}/preview", tags=["documents"])
    async def proxy_document_preview(document_id: int, request: Request) -> Response:
        """Proxy the document preview (PDF/image) from Paperless NGX.

        The frontend fetches this with an Authorization header, creates a Blob URL,
        and embeds it in an iframe — avoiding any direct cross-origin auth issues.
        """
        pc = get_app_state(request.app).paperless_client
        if not pc:
            raise HTTPException(status_code=503, detail="Paperless NGX not configured.")
        try:
            content, content_type = await pc.get_document_preview(document_id)
            return Response(
                content=content,
                media_type=content_type,
                headers={"Content-Disposition": "inline"},
            )
        except httpx.HTTPStatusError as exc:
            raise HTTPException(status_code=exc.response.status_code, detail="Could not fetch preview from Paperless NGX.")
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))


    # ---------------------------------------------------------------------------
    # Manual Analysis endpoints
    # ---------------------------------------------------------------------------


    @router.post("/api/analyze", tags=["analyze"],
              dependencies=[Depends(require_perm("can_analyze"))])
    async def manual_analyze(body: AnalyzeBody, request: Request) -> dict[str, Any]:
        """Trigger manual analysis for a single document with optional overrides.

        Overrides apply to this run only and do not change global settings.
        """
        svc: ManualAnalysisService | None = get_app_state(request.app).manual_analysis_svc
        if svc is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Analysis service not configured. Configure an LLM provider in settings.",
            )
        try:
            queue: OllamaQueue | None = get_app_state(request.app).ollama_queue
            if queue:
                suggestion = await queue.submit(
                    Priority.ANALYSIS,
                    lambda: svc.analyze(
                        document_id=body.document_id,
                        provider_override=body.provider,
                        model_override=body.model,
                    ),
                    label=f"Analyzing doc {body.document_id}",
                )
            else:
                suggestion = await svc.analyze(
                    document_id=body.document_id,
                    provider_override=body.provider,
                    model_override=body.model,
                )
        except ConnectionError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Could not connect to LLM provider: {exc}",
            )
        except Exception as exc:
            logger.exception("Analysis failed for document %d", body.document_id)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Analysis failed: {exc}",
            )

        # Auto-enqueue into approval queue so the suggestion persists
        try:
            async with AsyncSessionLocal() as session:
                queue_svc = ApprovalQueueService(session, get_app_state(app).paperless_client)
                enqueued = await queue_svc.enqueue(suggestion)
                suggestion = enqueued  # use the enqueued version (has DB-assigned fields)
                await record_manual_success(session, body.document_id)
        except Exception:
            logger.warning("Failed to auto-enqueue suggestion for doc %d", body.document_id, exc_info=True)

        # Audit: record analysis trigger
        async def _audit_analyze() -> None:
            try:
                async with AsyncSessionLocal() as _db:
                    actor = getattr(request.state, "user", None)
                    await AuditLogService(_db).record_event(
                        action_type="analysis_triggered",
                        change_source=f"user:{actor}" if actor else "manual_analysis",
                        document_id=body.document_id,
                        document_title=suggestion.title,
                        new_value=f"ocr analysis via {suggestion.llm_provider}/{suggestion.llm_model}",
                    )
            except Exception:
                logger.debug("Analyze audit log failed", exc_info=True)
        spawn(_audit_analyze())

        return suggestion.model_dump(mode="json")


    # ---------------------------------------------------------------------------
    # Vision analysis endpoints
    # ---------------------------------------------------------------------------

    @router.post("/api/analyze/vision", tags=["analyze"],
              dependencies=[Depends(require_perm("can_analyze"))])
    async def vision_analyze(body: VisionAnalyzeBody, request: Request) -> dict[str, Any]:
        """Analyze a document by rendering its pages as images and sending them to the LLM.

        When ``include_content`` is True, the LLM also extracts the full text and
        returns it in ``extracted_content`` alongside the original OCR text for
        the diff modal.
        """
        svc: ManualAnalysisService | None = get_app_state(request.app).manual_analysis_svc
        if svc is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Analysis service not configured. Configure an LLM provider in settings.",
            )

        pc = get_app_state(request.app).paperless_client
        if not pc:
            raise HTTPException(status_code=503, detail="Paperless NGX not configured.")

        try:
            queue: OllamaQueue | None = get_app_state(request.app).ollama_queue
            if queue:
                result: VisionAnalysisResult = await queue.submit(
                    Priority.ANALYSIS,
                    lambda: svc.analyze_vision(
                        document_id=body.document_id,
                        include_content=body.include_content,
                        max_pages=body.max_pages,
                    ),
                    label=f"Vision analysis doc {body.document_id}",
                )
            else:
                result = await svc.analyze_vision(
                    document_id=body.document_id,
                    include_content=body.include_content,
                    max_pages=body.max_pages,
                )
        except ConnectionError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Could not connect to LLM provider: {exc}",
            )
        except Exception as exc:
            logger.exception("Vision analysis failed for document %d", body.document_id)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Vision analysis failed: {exc}",
            )

        # Persist the suggestion to the approval queue
        try:
            async with AsyncSessionLocal() as session:
                queue_svc = ApprovalQueueService(session, get_app_state(app).paperless_client)
                enqueued = await queue_svc.enqueue(result.suggestion)
                result = VisionAnalysisResult(
                    suggestion=enqueued,
                    extracted_content=result.extracted_content,
                    original_ocr_content=result.original_ocr_content,
                    page_count=result.page_count,
                )
                await record_manual_success(session, body.document_id)
        except Exception:
            logger.warning(
                "Failed to enqueue vision suggestion for doc %d", body.document_id, exc_info=True
            )

        return {
            "suggestion": result.suggestion.model_dump(mode="json"),
            "extracted_content": result.extracted_content,
            "original_ocr_content": result.original_ocr_content,
            "page_count": result.page_count,
        }


    @router.get("/api/documents/{document_id}/page-count", tags=["documents"],
             dependencies=[Depends(require_perm("can_analyze"))])
    async def get_document_page_count(document_id: int, request: Request) -> dict[str, Any]:
        """Return the number of pages in a document without rendering it."""
        pc = get_app_state(request.app).paperless_client
        if not pc:
            raise HTTPException(status_code=503, detail="Paperless NGX not configured.")
        try:
            pdf_bytes = await pc.get_document_bytes(document_id)
            return {"page_count": get_page_count(pdf_bytes)}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))


    @router.patch("/api/documents/{document_id}/content", tags=["documents"],
               dependencies=[Depends(require_perm("can_analyze"))])
    async def update_document_content(
        document_id: int, body: UpdateContentBody, request: Request
    ) -> dict[str, Any]:
        """Update the content (OCR text) field of a document in Paperless NGX."""
        pc = get_app_state(request.app).paperless_client
        if not pc:
            raise HTTPException(status_code=503, detail="Paperless NGX not configured.")
        try:
            await pc.patch_document(document_id, {"content": body.content})
            return {"ok": True}
        except httpx.HTTPStatusError as exc:
            raise HTTPException(
                status_code=exc.response.status_code,
                detail="Failed to update document content in Paperless NGX.",
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))


    @router.get("/api/ollama/vision-support", tags=["analyze"],
             dependencies=[Depends(require_perm("can_analyze"))])
    async def ollama_vision_support(request: Request) -> dict[str, Any]:
        """Return whether the configured Ollama model supports vision."""
        from backend.providers.ollama_provider import OllamaProvider
        providers: dict[str, Any] = get_app_state(request.app).providers or {}
        provider = providers.get("ollama")
        if not isinstance(provider, OllamaProvider):
            return {"supported": None, "reason": "Ollama not configured"}
        try:
            supported = await provider.supports_vision()
            return {"supported": supported}
        except Exception:
            return {"supported": None, "reason": "Could not check model capabilities"}


    @router.get("/api/documents", tags=["documents"])
    async def list_documents(
        request: Request,
        tag_ids: list[int] = Query(default=[], description="Filter by one or more tag IDs"),
        correspondent_ids: list[int] = Query(default=[], description="Filter by one or more correspondent IDs"),
        document_type_ids: list[int] = Query(default=[], description="Filter by one or more document type IDs"),
        query: str | None = Query(default=None, alias="query", description="Full-text search"),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=25, ge=1, le=100),
    ) -> dict[str, Any]:
        """List/search documents from Paperless NGX."""
        pc: PaperlessNGXClient | None = get_app_state(request.app).paperless_client
        if pc is None:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                                detail="Paperless NGX not configured. Set PAPERLESS_URL and PAPERLESS_TOKEN.")
        params: dict[str, Any] = {"page": page, "page_size": page_size}
        if tag_ids:
            params["tags__id__in"] = ",".join(str(i) for i in tag_ids)
        if correspondent_ids:
            params["correspondent__id__in"] = ",".join(str(i) for i in correspondent_ids)
        if document_type_ids:
            params["document_type__id__in"] = ",".join(str(i) for i in document_type_ids)
        if query:
            params["query"] = query
        # Forward custom field filters (e.g. custom_fields__5=value) to Paperless NGX
        for key, value in request.query_params.items():
            if key.startswith("custom_fields__"):
                params[key] = value
        try:
            data = await pc.get_documents_page(params)
        except httpx.HTTPStatusError as exc:
            raise HTTPException(
                status_code=exc.response.status_code, detail="Paperless NGX request failed"
            ) from exc
        results = data.get("results", [])
        return {
            "items": [{"id": d["id"], "title": d.get("title", ""), "correspondent": d.get("correspondent"),
                        "document_type": d.get("document_type"), "tags": d.get("tags", []),
                        "created": d.get("created"), "added": d.get("added")} for d in results],
            "total": data.get("count", len(results)),
            "page": page,
            "page_size": page_size,
        }


    # ---------------------------------------------------------------------------
    # Paperless NGX metadata proxy endpoints
    # ---------------------------------------------------------------------------

    async def _paperless_list(
        entity: str,
        extra_fields: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """``PaperlessNGXClient.list_all`` with its errors mapped to HTTP responses."""
        pc: PaperlessNGXClient | None = get_app_state(app).paperless_client
        if pc is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Paperless NGX not configured. Set PAPERLESS_URL and PAPERLESS_TOKEN.",
            )
        try:
            return await pc.list_all(entity, extra_fields or ())
        except httpx.HTTPStatusError as exc:
            raise HTTPException(
                status_code=exc.response.status_code,
                detail=f"Paperless NGX {entity} request failed",
            ) from exc


    @router.get("/api/paperless/tags", tags=["paperless"])
    async def list_tags() -> list[dict[str, Any]]:
        """List all tags from Paperless NGX."""
        return await _paperless_list("tags")


    @router.get("/api/paperless/correspondents", tags=["paperless"])
    async def list_correspondents() -> list[dict[str, Any]]:
        """List all correspondents from Paperless NGX."""
        return await _paperless_list("correspondents")


    @router.get("/api/paperless/document_types", tags=["paperless"])
    async def list_document_types() -> list[dict[str, Any]]:
        """List all document types from Paperless NGX."""
        return await _paperless_list("document_types")


    @router.get("/api/paperless/custom_fields", tags=["paperless"])
    async def list_custom_fields() -> list[dict[str, Any]]:
        """List all custom fields from Paperless NGX."""
        return await _paperless_list("custom_fields", extra_fields=["data_type", "extra_data"])


    @router.get("/api/paperless/storage_paths", tags=["paperless"])
    async def list_storage_paths() -> list[dict[str, Any]]:
        """List all storage paths from Paperless NGX."""
        return await _paperless_list("storage_paths")


    @router.get("/api/paperless/test", tags=["paperless"])
    async def test_paperless_connection() -> JSONResponse:
        """Test connectivity to the configured Paperless NGX instance."""
        pc: PaperlessNGXClient | None = get_app_state(app).paperless_client
        if pc is None:
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={"status": "error", "detail": "Paperless NGX not configured. Set PAPERLESS_URL and PAPERLESS_TOKEN."},
            )

        try:
            resp = await pc.ping()
            resp.raise_for_status()
            result: dict[str, str] = {"status": "ok"}
            try:
                data = resp.json()
                version = data.get("version") or data.get("paperless_version")
                if version:
                    result["version"] = str(version)
            except Exception:
                pass  # 200 OK but non-JSON body — connection is fine, version unknown
            return JSONResponse(content=result)
        except httpx.HTTPStatusError as exc:
            detail = f"Paperless NGX returned HTTP {exc.response.status_code}"
            return JSONResponse(content={"status": "error", "detail": detail})
        except httpx.ConnectError:
            return JSONResponse(content={"status": "error", "detail": "Could not connect to Paperless NGX. Check PAPERLESS_URL."})
        except httpx.TimeoutException:
            return JSONResponse(content={"status": "error", "detail": "Connection to Paperless NGX timed out."})
        except Exception:
            logger.exception("Connection test failed unexpectedly")
            return JSONResponse(content={"status": "error", "detail": "An unexpected error occurred. Check server logs for details."})

    return router
