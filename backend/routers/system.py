"""System routes: health, status, reindex, vector migration, webhook, re-embeds.

Includes ``/api/version``, the Paperless webhook and the deferred re-embeds.
``main.py`` includes the router returned by :func:`make_router`, passing in
``require_perm``.
"""

from __future__ import annotations

import asyncio
import json as _json
import logging
import os
import re as _re
import time
from collections.abc import Callable
from typing import Annotated, Any, cast

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app_state import get_app_state
from backend.audit_log import AuditLogService
from backend.auth import _is_auth_required, check_webhook_secret, get_session_user  # pyright: ignore[reportPrivateUsage]  # package-internal
from backend.background import spawn
from backend.database import AsyncSessionLocal, get_session
from backend.indexing import _background_index, _flush_dirty_reembeds, _reindex_document  # pyright: ignore[reportPrivateUsage]  # package-internal
from backend.ollama_queue import OllamaQueue
from backend.orm_models import DocumentTrackingORM, SuggestionORM
from backend.paperless_client import PaperlessNGXClient
from backend.protocols import VectorStore
from backend.provider_registry import _llm_provider, _resolve_embed_provider  # pyright: ignore[reportPrivateUsage]  # package-internal
from backend.routers.audit import _audit_service  # pyright: ignore[reportPrivateUsage]  # package-internal
from backend.settings_service import _settings_svc  # pyright: ignore[reportPrivateUsage]  # package-internal
from backend.vector_migrate import migrate_embeddings, migrate_memories
from backend.version import _get_app_version  # pyright: ignore[reportPrivateUsage]  # package-internal

logger = logging.getLogger(__name__)


_GITHUB_RELEASES_URL = "https://api.github.com/repos/knows-cloud/paperless-iq/releases/latest"
_GITHUB_RELEASES_PAGE = "https://github.com/knows-cloud/paperless-iq/releases"
_version_cache: dict[str, Any] = {}  # keys: latest_version, fetched_at


async def _fetch_latest_release() -> str | None:
    """Return the latest GitHub release tag, cached for 1 hour. None on any error."""
    now = time.monotonic()
    if _version_cache.get("latest_version") and now - _version_cache.get("fetched_at", 0) < 3600:
        return _version_cache["latest_version"]
    try:
        # GitHub release check, not a Paperless call.
        async with httpx.AsyncClient(timeout=5, headers={"User-Agent": "paperless-iq"}) as client:  # noqa: TID251
            resp = await client.get(_GITHUB_RELEASES_URL)
        if resp.status_code == 200:
            tag = resp.json().get("tag_name", "")
            latest = tag.lstrip("v")
            _version_cache["latest_version"] = latest
            _version_cache["fetched_at"] = now
            return latest
    except Exception:
        pass
    return None


class ReindexSinceRequest(BaseModel):
    modified_after: str  # ISO date string, e.g. "2025-01-15"


_PAPERLESS_IQ_WORKFLOW_NAME = "Paperless IQ — Live Reindex"

_embed_flush_lock = asyncio.Lock()


def make_router(require_perm: Callable[..., Any]) -> APIRouter:
    router = APIRouter()

    @router.get("/health", tags=["system"])
    async def health_check() -> dict[str, Any]:
        """Basic health check endpoint."""
        return {"status": "ok", "service": "paperless-iq"}

    @router.get("/api/version", tags=["system"])
    async def get_version() -> dict[str, Any]:
        """Return the running app version and whether a newer release is available."""
        current = _get_app_version()
        latest = await _fetch_latest_release()
        update_available = bool(latest and latest != current)
        result: dict[str, Any] = {"version": current, "update_available": update_available}
        if update_available:
            result["latest_version"] = latest
            result["releases_url"] = _GITHUB_RELEASES_PAGE
        return result

    @router.get("/api/status", tags=["system"])
    async def get_status(request: Request) -> dict[str, Any]:
        """Return system status indicators for the sidebar dashboard."""
        config = _settings_svc.config
        queue: OllamaQueue | None = get_app_state(request.app).ollama_queue

        # /api/status is a public path so require_auth never sets request.state.user.
        # Detect authentication by reading the token directly from the header.
        is_authed = not _is_auth_required()
        if not is_authed:
            auth_header = request.headers.get("Authorization", "")
            if auth_header.startswith("Bearer "):
                is_authed = bool(get_session_user(auth_header[7:]))

        # Use cached health if queue is busy or cache is fresh (< 30s)
        llm_online = False
        embed_online = False
        # None = no rerank endpoint to probe (off, or 'local'/'llm' which the other
        # indicators already cover). The UI shows no dot in that case.
        rerank_online: bool | None = None

        if queue and queue.health_cache_age < 60.0 and queue.cached_health:
            # Cache is fresh (< 60 s) — avoid a live check on every poll
            llm_online = queue.cached_health.get("llm", False)
            embed_online = queue.cached_health.get("embed", False)
            rerank_online = queue.cached_health.get("rerank")
        else:
            # Cache is stale — do a real health check and refresh it
            providers = get_app_state(request.app).providers
            if providers:
                provider = _llm_provider(providers, config)
                if provider:
                    try:
                        llm_online = await asyncio.wait_for(provider.health_check(), timeout=3.0)
                    except Exception:
                        pass
            if queue:
                queue.update_health_cache("llm", llm_online)

            vs = get_app_state(request.app).vector_store
            if vs is not None:
                try:
                    embed_online = await asyncio.wait_for(vs.embed_health_check(), timeout=3.0)
                except Exception:
                    pass
            if queue:
                queue.update_health_cache("embed", embed_online)

            rerank_probe = getattr(vs, "rerank_health_check", None) if vs is not None else None
            if rerank_probe is not None:
                try:
                    rerank_online = await asyncio.wait_for(rerank_probe(), timeout=3.0)
                except Exception:
                    rerank_online = False
            if queue:
                queue.update_health_cache("rerank", rerank_online)

        # 3 & 4. Queue counts
        pending_count = 0
        processing_count = 0
        try:
            async with AsyncSessionLocal() as session:
                r = await session.execute(
                    select(func.count()).select_from(SuggestionORM).where(SuggestionORM.status == "pending")
                )
                pending_count = r.scalar_one()
        except Exception:
            pass

        # 5. Embedding progress
        embedded_count = 0
        total_eligible = 0
        vs_store = get_app_state(request.app).vector_store
        if vs_store:
            try:
                embedded_count = await vs_store.count()
            except Exception:
                pass
        # Count indexable documents in Paperless NGX — excluding inbox-tagged docs,
        # which are never embedded (see _automation_loop), so the indexed/total ratio
        # reflects only curated documents eligible for smart search.
        pc = get_app_state(request.app).paperless_client
        if pc:
            try:
                params: dict[str, Any] = {}
                if _settings_svc.config.inbox_tag_id:
                    params["tags__id__none"] = _settings_svc.config.inbox_tag_id
                total_eligible = await pc.count_documents(params, timeout=10)
            except Exception:
                pass

        base: dict[str, Any] = {
            "llm_online": llm_online,
            "embed_online": embed_online,
            "rerank_online": rerank_online,
        }

        if is_authed:
            base.update({
                "queue_pending": pending_count,
                "queue_processing": processing_count,
                "embedded_chunks": embedded_count,
                "total_documents": total_eligible,
                "processing": queue.processing_status if queue else {},
                "paperless_url": os.getenv("PAPERLESS_URL", ""),
                "paperless_public_url": _settings_svc.config.paperless_public_url or os.getenv("PAPERLESS_URL", ""),
            })

        return base


    @router.post("/api/reindex", tags=["system"],
              dependencies=[Depends(require_perm("can_settings"))])
    async def trigger_reindex(
        request: Request,
        svc: Annotated[AuditLogService, Depends(_audit_service)],
    ) -> dict[str, Any]:
        """Wipe the vector store and re-embed all documents from scratch.

        Always resets the collection first — this is required when the embedding
        model (or its output dimension) has changed since the last index run.
        """
        vs: VectorStore | None = get_app_state(request.app).vector_store
        pc = get_app_state(request.app).paperless_client
        if not vs or not pc:
            raise HTTPException(status_code=503, detail="Vector store or Paperless client not available.")

        actor = getattr(request.state, "user", None)
        change_source = f"user:{actor}" if actor else "system"
        await svc.record_event(
            action_type="reindex",
            change_source=change_source,
            new_value="full reindex started",
        )

        # Reset the collection so the new embedding model can set a fresh dimension
        await vs.reset()

        config = _settings_svc.config
        oq = get_app_state(request.app).ollama_queue
        spawn(_background_index(pc, vs, config, oq))
        return {"detail": "Vector store cleared. Full reindex started in the background."}


    @router.post("/api/vector/migrate", tags=["system"],
              dependencies=[Depends(require_perm("can_settings"))])
    async def migrate_vector_store(
        request: Request,
        svc: Annotated[AuditLogService, Depends(_audit_service)],
    ) -> dict[str, Any]:
        """Copy existing embeddings from the legacy local Chroma store into the
        currently-configured backend — without re-embedding. Use after switching to
        Qdrant to carry the index over, or to retry a migration that didn't complete
        automatically on save.
        """
        from backend.memory_store import ChromaMemoryStore
        from backend.vectors import ChromaVectorStore

        config = _settings_svc.config
        dst = get_app_state(request.app).vector_store
        if dst is None:
            raise HTTPException(status_code=503, detail="Vector store not available.")
        if config.vector_store_backend == "local":
            return {
                "migrated": 0, "memories_migrated": 0, "needs_reindex": False,
                "detail": "The local Chroma store is already the source; nothing to migrate.",
            }

        providers = get_app_state(request.app).providers
        embed_provider = _resolve_embed_provider(config, providers)
        if embed_provider is None:
            raise HTTPException(status_code=503, detail="No embedding provider available.")

        # Legacy source = the local Chroma store on disk.
        src = ChromaVectorStore(embed_provider, persist_directory="/data/chroma")
        src_mem = ChromaMemoryStore(embed_provider, persist_directory="/data/chroma")
        dst_mem = get_app_state(request.app).memory_store

        result = await migrate_embeddings(src, dst)
        mem_result = await migrate_memories(src_mem, dst_mem)

        actor = getattr(request.state, "user", None)
        await svc.record_event(
            action_type="vector_migrate",
            change_source=f"user:{actor}" if actor else "system",
            new_value=(
                f"migrated {result.migrated} vectors, {mem_result.migrated} memories "
                f"(needs_reindex={result.needs_reindex})"
            ),
        )
        return {
            "migrated": result.migrated,
            "memories_migrated": mem_result.migrated,
            "needs_reindex": result.needs_reindex,
            "detail": result.reason or "Migration complete.",
        }

    @router.post("/api/reindex/since", tags=["system"],
              dependencies=[Depends(require_perm("can_settings"))])
    async def trigger_reindex_since(
        request: Request,
        body: ReindexSinceRequest,
        svc: Annotated[AuditLogService, Depends(_audit_service)],
    ) -> dict[str, Any]:
        """Re-embed only documents modified on or after the given date.

        Useful for catching up after a period without live webhook re-indexing.
        Does NOT wipe the existing vector store — only updates changed docs.
        """
        vs: VectorStore | None = get_app_state(request.app).vector_store
        pc: PaperlessNGXClient | None = get_app_state(request.app).paperless_client
        if not vs or not pc:
            raise HTTPException(status_code=503, detail="Vector store or Paperless client not available.")

        modified_after = body.modified_after
        # Collect matching document IDs from Paperless NGX
        params = {"page_size": 100, "ordering": "-modified", "modified__date__gte": modified_after}
        try:
            doc_ids = [d["id"] async for page in pc.document_pages(params) for d in page]
        except httpx.HTTPStatusError as exc:
            raise HTTPException(
                status_code=502,
                detail=f"Paperless NGX returned {exc.response.status_code} when listing documents.",
            ) from exc

        if not doc_ids:
            return {"detail": f"No documents modified on or after {modified_after}.", "count": 0}

        actor = getattr(request.state, "user", None)
        change_source = f"user:{actor}" if actor else "system"
        await svc.record_event(
            action_type="reindex",
            change_source=change_source,
            new_value=f"reindex-since {modified_after} ({len(doc_ids)} docs)",
        )

        oq: OllamaQueue | None = get_app_state(request.app).ollama_queue

        async def _reindex_batch() -> None:
            total = len(doc_ids)
            if oq:
                oq.set_embedding_progress(total, 0)
            for i, doc_id in enumerate(doc_ids, 1):
                await _reindex_document(doc_id, vs, pc, oq)
                if oq:
                    oq.set_embedding_progress(total, i)
            if oq:
                oq.set_embedding_progress(total, total)
            logger.info("Reindex-since %s complete: %d documents re-indexed.", modified_after, total)

        spawn(_reindex_batch())
        return {
            "detail": f"Re-indexing {len(doc_ids)} documents modified since {modified_after} in the background.",
            "count": len(doc_ids),
        }

    @router.post("/api/webhook/register", tags=["system"],
              dependencies=[Depends(require_perm("can_settings"))])
    async def register_webhook(request: Request) -> dict[str, Any]:
        """Create or update the 'Paperless IQ — Live Reindex' workflow in Paperless NGX.

        Idempotent: if a workflow with that exact name already exists it is updated
        with the current callback URL; otherwise a new one is created.
        """
        pc: PaperlessNGXClient | None = get_app_state(request.app).paperless_client
        if not pc:
            raise HTTPException(status_code=503, detail="Paperless NGX client not available.")

        config = _settings_svc.config
        base_url = (
            config.paperless_iq_internal_url.rstrip("/")
            if config.paperless_iq_internal_url
            else str(request.base_url).rstrip("/")
        )
        secret = _settings_svc.config.webhook_secret
        callback_url = f"{base_url}/api/webhook/paperless?key={secret}" if secret else f"{base_url}/api/webhook/paperless"

        # Fetch existing workflows to check for duplicates
        try:
            existing = await pc.list_workflows()
        except httpx.HTTPStatusError as exc:
            raise HTTPException(
                status_code=502,
                detail=f"Could not list Paperless NGX workflows: HTTP {exc.response.status_code}",
            ) from exc
        existing_wf: dict[str, Any] | None = next(
            (w for w in existing if w.get("name") == _PAPERLESS_IQ_WORKFLOW_NAME),
            None,
        )
        existing_id: int | None = existing_wf["id"] if existing_wf else None

        # When updating, preserve existing trigger/action IDs so Paperless NGX
        # patches in place rather than deleting and recreating them.
        triggers: list[dict[str, Any]] = [
            {"type": 2, "sources": [1, 2, 3]},  # document_added
            {"type": 3, "sources": [1, 2, 3]},  # document_updated
        ]
        actions: list[dict[str, Any]] = [
            {
                "type": 4,
                "webhook": {
                    "url": callback_url,
                    "include_document": False,
                    "use_params": False,
                    "as_json": True,
                    "body": '{"doc_url": "{{doc_url}}"}',
                },
            }
        ]
        if existing_wf:
            # Thread existing IDs back in so Paperless updates rather than recreates
            for i, t in enumerate(existing_wf.get("triggers", [])):
                if i < len(triggers) and t.get("id"):
                    triggers[i]["id"] = t["id"]
            for i, a in enumerate(existing_wf.get("actions", [])):
                if i < len(actions) and a.get("id"):
                    actions[i]["id"] = a["id"]
                    # Also preserve the existing webhook sub-object ID
                    existing_webhook: dict[str, Any] = a.get("webhook") or {}
                    if existing_webhook.get("id"):
                        actions[i]["webhook"]["id"] = existing_webhook["id"]

        payload = {
            "name": _PAPERLESS_IQ_WORKFLOW_NAME,
            "order": 100,
            "enabled": True,
            "triggers": triggers,
            "actions": actions,
        }

        logger.info(
            "Webhook register — name=%r triggers=%d actions=%d existing_id=%s",
            _PAPERLESS_IQ_WORKFLOW_NAME, len(triggers), len(actions), existing_id,
        )

        verb = "updated" if existing_id is not None else "created"
        try:
            stored = await pc.save_workflow(payload, existing_id)
        except httpx.HTTPStatusError as exc:
            code, text = exc.response.status_code, exc.response.text
            logger.error("Webhook register — Paperless NGX responded HTTP %d: %s", code, text[:2000])
            raise HTTPException(
                status_code=502,
                detail=f"Paperless NGX workflow {verb} failed: HTTP {code} — {text[:300]}",
            ) from exc

        for action in stored.get("actions", []):
            logger.info(
                "Webhook register — stored action id=%s type=%s",
                action.get("id"), action.get("type"),
            )

        logger.info("Webhook workflow %s.", verb)
        return {
            "detail": f"Workflow '{_PAPERLESS_IQ_WORKFLOW_NAME}' {verb}.",
            "callback_url": callback_url,
            "stored_workflow": stored,
        }


    @router.post("/api/webhook/paperless", tags=["system"])
    async def paperless_webhook(request: Request) -> dict[str, Any]:
        """Receive a Paperless NGX webhook and re-index the affected document.

        This endpoint is intentionally unauthenticated so Paperless NGX can call it
        without a Paperless IQ session token. Configure a webhook secret in
        Settings → Automation → Webhook Security to restrict access.
        """
        logger.info("Webhook received from %s", request.client)

        expected = _settings_svc.config.webhook_secret or os.environ.get("WEBHOOK_SECRET", "")
        if not check_webhook_secret(request, expected):
            logger.warning(
                "Webhook rejected — key mismatch. URL key=%r, expected length=%d",
                request.query_params.get("key", "")[:8] + "…",
                len(expected),
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid or missing webhook secret.",
            )

        vs: VectorStore | None = get_app_state(request.app).vector_store
        pc: PaperlessNGXClient | None = get_app_state(request.app).paperless_client
        if not vs or not pc:
            logger.warning("Webhook received but vector store or paperless client not available; skipped.")
            return {"detail": "Vector store not available; skipped."}

        content_type = request.headers.get("content-type", "")
        doc_id: int | None = None

        if "multipart/form-data" in content_type:
            # Paperless NGX sends multipart when include_document=True.
            # Parse all form fields and log them; look for a document ID in any field.
            try:
                form = await request.form()
                fields: dict[str, str] = {}
                for key, val in form.multi_items():
                    if hasattr(val, "read"):
                        fields[key] = f"<file: {getattr(val, 'filename', '?')}>"
                    else:
                        fields[key] = str(val)[:500]
                logger.info("Webhook multipart fields: %s", fields)

                for key in ("document_id", "id", "pk"):
                    if key in form and not hasattr(form[key], "read"):
                        doc_id = int(form[key])  # pyright: ignore[reportArgumentType]  # not a file, checked above
                        break
                if doc_id is None:
                    doc_json_str = form.get("document")
                    if doc_json_str and not hasattr(doc_json_str, "read"):
                        try:
                            doc_data = _json.loads(doc_json_str)  # pyright: ignore[reportArgumentType]  # not a file
                            doc_id = doc_data.get("id") or doc_data.get("document_id")
                        except Exception:
                            pass
            except Exception:
                logger.warning("Webhook: failed to parse multipart form.", exc_info=True)
        else:
            raw = await request.body()
            logger.info(
                "Webhook raw body (%d bytes) Content-Type=%r: %r",
                len(raw), content_type, raw[:500],
            )
            try:
                body: object = _json.loads(raw) if raw else {}
                # Paperless NGX double-encodes the body template as a JSON string.
                if isinstance(body, str):
                    body = _json.loads(body)
            except Exception:
                logger.warning("Webhook received but body is not valid JSON.")
                return {"detail": "Invalid JSON; skipped."}
            if not isinstance(body, dict):
                logger.warning("Webhook body parsed to unexpected type %s: %r", type(body), body)
                return {"detail": "Unexpected payload type; skipped."}
            body = cast(dict[str, Any], body)
            logger.info("Webhook payload: %s", body)
            raw_id = body.get("document_id") or body.get("id")
            if raw_id:
                doc_id = int(raw_id)
            elif body.get("doc_url"):
                m = _re.search(r"/documents/(\d+)", body["doc_url"])
                doc_id = int(m.group(1)) if m else None
                logger.info("Webhook extracted doc_id=%s from doc_url=%r", doc_id, body["doc_url"])

        if not doc_id:
            logger.warning("Webhook received but could not extract document_id.")
            return {"detail": "No document_id; skipped."}

        logger.info("Webhook queuing reindex of document %s.", doc_id)
        _oq: OllamaQueue | None = get_app_state(request.app).ollama_queue
        spawn(_reindex_document(doc_id, vs, pc, _oq))

        # Fire-and-forget audit event — uses its own session to avoid coupling with request lifecycle.
        async def _audit_webhook() -> None:
            try:
                doc_title: str | None = None
                try:
                    doc_meta = await pc.get_document(doc_id)
                    doc_title = doc_meta.get("title") or None
                except Exception:
                    pass
                async with AsyncSessionLocal() as _db:
                    await AuditLogService(_db).record_event(
                        action_type="webhook_received",
                        change_source="webhook",
                        document_id=doc_id,
                        document_title=doc_title,
                        new_value="reindex queued",
                    )
            except Exception:
                logger.debug("Webhook audit log failed", exc_info=True)
        spawn(_audit_webhook())

        return {"detail": f"Reindex of document {doc_id} queued."}

    @router.get("/api/embeddings/pending", tags=["embeddings"],
             dependencies=[Depends(require_perm("can_settings"))])
    async def get_pending_reembeds(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
        """Return count and oldest dirty timestamp for deferred re-embeds."""
        result = await session.execute(
            select(DocumentTrackingORM).where(DocumentTrackingORM.reembed_dirty_since.isnot(None))
        )
        rows = result.scalars().all()
        oldest = min((r.reembed_dirty_since for r in rows if r.reembed_dirty_since), default=None)
        return {
            "count": len(rows),
            "oldest_dirty_since": oldest.isoformat() if oldest else None,
        }

    @router.post("/api/embeddings/refresh", tags=["embeddings"],
              dependencies=[Depends(require_perm("can_settings"))])
    async def trigger_embed_refresh(request: Request) -> dict[str, Any]:
        """Flush all deferred re-embeds now (409 if a flush is already running)."""
        if _embed_flush_lock.locked():
            raise HTTPException(status_code=409, detail="Re-embed flush already running.")
        vs = get_app_state(request.app).vector_store
        pc = get_app_state(request.app).paperless_client
        if not vs or not pc:
            raise HTTPException(status_code=503, detail="Vector store or Paperless client unavailable.")

        async def _flush_bg() -> None:
            async with _embed_flush_lock:
                await _flush_dirty_reembeds(vs, pc)

        spawn(_flush_bg())
        return {"detail": "Re-embed flush started."}

    return router
