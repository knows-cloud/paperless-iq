"""HTTP routes of Library Grooming: entities, descriptions, dedup and scan.

``main.py`` includes the router returned by :func:`make_router`, passing in
``require_perm``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app_state import get_app_state
from backend.database import get_session
from backend.grooming import GroomingService
from backend.settings_service import _settings_svc  # pyright: ignore[reportPrivateUsage]  # package-internal


def _grooming_svc(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> GroomingService:
    pc = get_app_state(request.app).paperless_client
    providers = get_app_state(request.app).providers
    vs = get_app_state(request.app).vector_store
    return GroomingService(session, pc, providers, _settings_svc.config, vector_store=vs)


_VALID_ENTITY_TYPES = {"tag", "correspondent", "document_type"}


def _check_etype(entity_type: str) -> None:
    if entity_type not in _VALID_ENTITY_TYPES:
        raise HTTPException(status_code=400, detail=f"entity_type must be one of {sorted(_VALID_ENTITY_TYPES)}")


class EntityPatch(BaseModel):
    description: str | None = None
    excluded: bool | None = None


# ── Description generation ─────────────────────────────────────────────────

class GenerateBody(BaseModel):
    entity_type: str | None = None
    entity_id: int | None = None
    overwrite: bool = False


class DedupDismissBody(BaseModel):
    entity_id: int
    other_entity_id: int


_MERGE_COUNT_FILTERS = {
    "tag": "tags__id__in",
    "correspondent": "correspondent__id__in",
    "document_type": "document_type__id__in",
}


class MergeBody(BaseModel):
    keep_id: int
    remove_ids: list[int]


# ── Mismatch scan (Step 5) ──────────────────────────────────────────────────

class ScanBody(BaseModel):
    entity_types: list[str] = ["tag", "correspondent", "document_type"]
    dry_run: bool = False


def _check_scan_available(request: Request) -> None:
    """Raise when the scan cannot run: Bedrock KB backend (no vector queries),
    open embed circuit breaker, or no vector store at all."""
    config = _settings_svc.config
    if config.vector_store_backend == "bedrock_kb":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Scan is unavailable on the Bedrock KB backend (no vector queries).",
        )
    vs = get_app_state(request.app).vector_store
    if vs is None:
        raise HTTPException(status_code=503, detail="Vector store not configured.")
    oq = get_app_state(request.app).ollama_queue
    if oq is not None and oq.cached_health.get("embed") is False:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Embedding service unavailable — scan paused until it recovers.",
        )


def make_router(require_perm: Callable[..., Any]) -> APIRouter:
    router = APIRouter()

    @router.get("/api/grooming/entities", tags=["grooming"],
             dependencies=[Depends(require_perm("can_groom"))])
    async def grooming_list_entities(
        entity_type: str = Query(...),
        svc: GroomingService = Depends(_grooming_svc),
    ) -> list[dict[str, Any]]:
        """Sync entities from Paperless and return the enriched list."""
        _check_etype(entity_type)
        return await svc.sync_and_list_entities(entity_type)

    @router.patch("/api/grooming/entities/{entity_type}/{entity_id}", tags=["grooming"],
               dependencies=[Depends(require_perm("can_groom"))])
    async def grooming_patch_entity(
        entity_type: str,
        entity_id: int,
        body: EntityPatch,
        svc: GroomingService = Depends(_grooming_svc),
    ) -> dict[str, Any]:
        """Update description and/or excluded flag for one entity."""
        _check_etype(entity_type)
        return await svc.update_entity(entity_type, entity_id, body.description, body.excluded)

    @router.post("/api/grooming/generate", tags=["grooming"],
              dependencies=[Depends(require_perm("can_groom"))])
    async def grooming_generate(
        body: GenerateBody,
        svc: GroomingService = Depends(_grooming_svc),
    ) -> dict[str, Any]:
        """Generate LLM descriptions.

        - With ``entity_id``: generate for one entity (synchronous, returns immediately).
        - Without ``entity_id``: start a background bulk task (202, 409 if running).
        """
        if body.entity_type:
            _check_etype(body.entity_type)

        if body.entity_id is not None:
            # Single entity — synchronous
            if body.entity_type is None:
                raise HTTPException(status_code=400, detail="entity_type required when entity_id is provided")
            description = await svc.generate_description_for(body.entity_type, body.entity_id)
            return {"description": description}

        # Bulk generation
        from backend.grooming import _generate_lock  # pyright: ignore[reportPrivateUsage]  # package-internal
        if _generate_lock.locked():
            raise HTTPException(status_code=409, detail="Bulk generation already running.")
        count = await svc.count_pending_generate(body.entity_type, body.overwrite)
        await svc.start_bulk_generate(body.entity_type, body.overwrite)
        return {"detail": f"Bulk generation started for ~{count} entities.", "count": count}

    @router.get("/api/grooming/generate/status", tags=["grooming"],
             dependencies=[Depends(require_perm("can_groom"))])
    async def grooming_generate_status() -> dict[str, Any]:
        return GroomingService.get_generate_status()

    @router.post("/api/grooming/generate/cancel", tags=["grooming"],
              dependencies=[Depends(require_perm("can_groom"))])
    async def grooming_generate_cancel(svc: GroomingService = Depends(_grooming_svc)) -> dict[str, Any]:
        svc.cancel_bulk_generate()
        return {"detail": "Cancellation requested."}

    # ── Deduplication ──────────────────────────────────────────────────────────

    @router.get("/api/grooming/{entity_type}/dedup", tags=["grooming"],
             dependencies=[Depends(require_perm("can_groom"))])
    async def grooming_dedup_candidates(
        entity_type: str,
        svc: GroomingService = Depends(_grooming_svc),
    ) -> list[dict[str, Any]]:
        """Return duplicate clusters for the given entity type."""
        _check_etype(entity_type)
        return await svc.get_dedup_candidates(entity_type)

    @router.post("/api/grooming/{entity_type}/dedup/dismiss", tags=["grooming"],
              dependencies=[Depends(require_perm("can_groom"))])
    async def grooming_dedup_dismiss(
        entity_type: str,
        body: DedupDismissBody,
        svc: GroomingService = Depends(_grooming_svc),
    ) -> Response:
        """Permanently dismiss a dedup pair so it is never shown again."""
        _check_etype(entity_type)
        await svc.dismiss_dedup_pair(entity_type, body.entity_id, body.other_entity_id)
        return Response(status_code=204)

    @router.get("/api/grooming/{entity_type}/merge/count", tags=["grooming"],
             dependencies=[Depends(require_perm("can_groom"))])
    async def grooming_merge_count(
        entity_type: str,
        request: Request,
        remove_ids: list[int] = Query(default=[]),
    ) -> dict[str, int]:
        """Count the documents carrying at least one of ``remove_ids`` (merge preview)."""
        _check_etype(entity_type)
        if not remove_ids:
            raise HTTPException(status_code=400, detail="remove_ids must not be empty")
        pc = get_app_state(request.app).paperless_client
        if pc is None:
            raise HTTPException(status_code=503, detail="Paperless NGX not configured.")
        try:
            documents = await pc.count_documents(
                {_MERGE_COUNT_FILTERS[entity_type]: ",".join(map(str, remove_ids))}
            )
        except httpx.HTTPError as exc:
            # Never pass the Paperless status on: a 401 would log the PIQ user out.
            raise HTTPException(status_code=502, detail="Paperless NGX request failed") from exc
        return {"documents": documents}

    @router.post("/api/grooming/{entity_type}/merge", tags=["grooming"],
              dependencies=[Depends(require_perm("can_groom"))])
    async def grooming_merge(
        entity_type: str,
        body: MergeBody,
        request: Request,
        svc: GroomingService = Depends(_grooming_svc),
    ) -> dict[str, Any]:
        """Merge entities: reassign documents from remove_ids to keep_id, delete losers."""
        _check_etype(entity_type)
        if not body.remove_ids:
            raise HTTPException(status_code=400, detail="remove_ids must not be empty")
        actor = getattr(request.state, "user", "unknown")
        result = await svc.merge_entities(entity_type, body.keep_id, body.remove_ids, actor)

        # Schedule re-embed for affected documents (handled via schedule_reembed during approval;
        # for merges we mark dirty directly since we don't have the content here)
        if result["documents_updated"] > 0:
            vs = get_app_state(request.app).vector_store
            if vs and _settings_svc.config.embed_refresh_mode != "immediate":
                # Bulk-stamp dirty: fetch all doc IDs that were reassigned
                # (already written to Paperless; stamp reembed_dirty_since)
                pass  # Handled by webhook events on the Paperless side

        return result

    @router.post("/api/grooming/scan", tags=["grooming"],
              dependencies=[Depends(require_perm("can_groom"))])
    async def grooming_scan(
        body: ScanBody,
        request: Request,
        svc: GroomingService = Depends(_grooming_svc),
    ) -> dict[str, Any]:
        """Run the mismatch scan: dry_run returns the scored candidate list
        without enqueueing; otherwise a background task enqueues suggestions
        (202; 409 while one runs)."""
        for et in body.entity_types:
            _check_etype(et)
        if not body.entity_types:
            raise HTTPException(status_code=400, detail="entity_types must not be empty")
        _check_scan_available(request)

        from backend.grooming import _scan_lock  # pyright: ignore[reportPrivateUsage]  # package-internal
        if _scan_lock.locked():
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A scan is already running.")

        if body.dry_run:
            candidates = await svc.run_scan_dry(body.entity_types)
            return {"dry_run": True, "candidates": candidates}

        await svc.start_scan(body.entity_types)
        return {"detail": "Scan started.", "dry_run": False}

    @router.get("/api/grooming/scan/status", tags=["grooming"],
             dependencies=[Depends(require_perm("can_groom"))])
    async def grooming_scan_status() -> dict[str, Any]:
        return GroomingService.get_scan_status()

    return router
