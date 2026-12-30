"""HTTP routes for settings: read/update, config export/import, prompt translation, theme.

``main.py`` includes the router returned by :func:`make_router`, passing in
``require_perm``.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request, status
from pydantic import BaseModel

from backend.app_state import get_app_state
from backend.contracts.enrich import ContractEnricher
from backend.manual_analysis import ManualAnalysisService
from backend.memory_store import make_memory_store
from backend.ollama_queue import OllamaQueue, Priority
from backend.paperless_client import PaperlessNGXClient
from backend.provider_registry import (
    _llm_provider,  # pyright: ignore[reportPrivateUsage]  # package-internal
    _resolve_embed_provider,  # pyright: ignore[reportPrivateUsage]  # package-internal
    build_providers,
    effective_embed_endpoint,
)
from backend.scheduler import _automation_loop  # pyright: ignore[reportPrivateUsage]  # package-internal
from backend.settings_service import _settings_svc  # pyright: ignore[reportPrivateUsage]  # package-internal
from backend.vector_factory import make_vector_store
from backend.vector_migrate import migrate_embeddings, migrate_memories
from backend.vectors.sparse_language import sparse_language

logger = logging.getLogger(__name__)

_LEGACY_NAV_ICONS = {"🔍", "📋", "💬", "⚡", "📜", "⚙️"}


class TranslatePromptBody(BaseModel):
    text: str
    target_language: str


def make_router(require_perm: Callable[..., Any]) -> APIRouter:
    router = APIRouter()

    @router.get("/api/settings", tags=["settings"],
                dependencies=[Depends(require_perm("can_settings"))])
    async def get_settings() -> dict[str, Any]:
        """Return current settings with credentials masked."""
        return _settings_svc.get_masked()


    @router.put("/api/settings", tags=["settings"],
                dependencies=[Depends(require_perm("can_settings"))])
    async def update_settings(request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Update settings with validation.

        After persisting the new config this endpoint re-wires live services:
        - Rebuilds LLM providers and ManualAnalysisService.
        - Starts or stops inbox/scheduler automation tasks when automation_enabled changes.
        - Rate limiter config could be extended here in the future.
        """
        _old = _settings_svc.config
        old_automation = _old.automation_enabled
        old_backend = _old.vector_store_backend
        old_qdrant_url = _old.qdrant_url
        old_qdrant_mode = _old.qdrant_mode
        old_embed_provider = _old.embed_provider
        old_embedding_model = _old.embedding_model
        old_embed_endpoint = effective_embed_endpoint(_old)
        old_chunk_size = _old.chunk_size
        old_chunk_strategy = _old.chunk_strategy
        old_sparse_language = sparse_language(_old)

        try:
            await _settings_svc.update_and_persist(body)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(exc),
            )

        new_config = _settings_svc.config
        secret_key = os.environ.get("SECRET_KEY", "")

        # A backend switch (or new Qdrant target) points at a different store.
        backend_changed = (
            new_config.vector_store_backend != old_backend
            or (
                new_config.vector_store_backend == "qdrant"
                and (new_config.qdrant_url != old_qdrant_url or new_config.qdrant_mode != old_qdrant_mode)
            )
        )
        # Endpoint is part of the identity of a vector space: the same model name
        # served by a different host produces incompatible vectors, so repointing
        # embeddings must prompt a re-index just like changing the model does.
        embed_changed = (
            new_config.embed_provider != old_embed_provider
            or new_config.embedding_model != old_embedding_model
            or effective_embed_endpoint(new_config) != old_embed_endpoint
        )
        chunk_changed = (
            new_config.chunk_size != old_chunk_size
            or new_config.chunk_strategy != old_chunk_strategy
        )
        # Sparse vectors built with another language no longer match the query terms.
        sparse_changed = (
            new_config.vector_store_backend == "qdrant"
            and new_config.qdrant_hybrid_search
            and sparse_language(new_config) != old_sparse_language
        )
        # Resolved while rebuilding the store below; surfaced to the UI at the end.
        # reindex_reason_code is a stable key the frontend maps to a localized string;
        # reindex_reason carries the English fallback (and dynamic migration messages).
        reindex_required = False
        reindex_reason = ""
        reindex_reason_code = ""

        # Re-build LLM providers with the updated config
        try:
            providers = build_providers(new_config, secret_key)
            get_app_state(request.app).providers = providers
            logger.info("Providers re-built after settings update: %s", list(providers.keys()))

            # Re-create ManualAnalysisService if Paperless client is available
            paperless_client: PaperlessNGXClient | None = get_app_state(request.app).paperless_client
            if paperless_client is not None:
                old_vs = get_app_state(request.app).vector_store
                old_mem = get_app_state(request.app).memory_store
                vs = old_vs
                # Rebuild the vector + memory stores so EVERY setting takes effect
                # live: backend choice, search tuning, reranker, and embed provider.
                try:
                    new_embed = _resolve_embed_provider(new_config, providers)
                    if new_embed is not None:
                        new_ep_name = new_config.embed_provider
                        new_concurrency = new_config.embed_concurrency
                        new_vs = make_vector_store(new_config, new_embed, new_concurrency, providers)
                        new_mem = make_memory_store(new_config, new_embed)

                        # On a backend switch, copy the existing index into the new
                        # store — but only when the embedding model is unchanged
                        # (otherwise the old vectors are stale and a re-index is the
                        # only correct option).
                        if backend_changed:
                            if embed_changed:
                                reindex_required = True
                                reindex_reason_code = "embed_changed_with_backend"
                                reindex_reason = (
                                    "Embedding model changed alongside the backend; existing "
                                    "vectors can't be reused. Re-index to populate the new store."
                                )
                            elif old_vs is not None and new_vs is not None:
                                mig = await migrate_embeddings(old_vs, new_vs)
                                await migrate_memories(old_mem, new_mem)
                                reindex_required = mig.needs_reindex
                                # Dynamic migration message — no stable code; raw string only.
                                reindex_reason = mig.reason if mig.needs_reindex else ""
                                logger.info(
                                    "Backend migration: migrated=%d needs_reindex=%s (%s)",
                                    mig.migrated, mig.needs_reindex, mig.reason,
                                )
                            else:
                                reindex_required = True
                                reindex_reason_code = "no_store_to_migrate"
                                reindex_reason = (
                                    "No existing store to migrate from; re-index to populate "
                                    "the new backend."
                                )
                        elif embed_changed:
                            # Same backend, different embedding model — existing vectors are
                            # stale (and may have a different dimension). Warn the user so
                            # they can trigger a reindex; don't wipe automatically.
                            reindex_required = True
                            reindex_reason_code = "embed_changed"
                            reindex_reason = (
                                "Embedding model changed. Existing vectors are stale and may "
                                "have a different dimension. Re-index the vector store to "
                                "rebuild with the new model."
                            )

                        vs = new_vs
                        get_app_state(request.app).vector_store = new_vs
                        get_app_state(request.app).memory_store = new_mem
                        # New provider/model invalidates any prior embed failure — close
                        # the circuit so indexing retries immediately instead of waiting
                        # out the health-monitor backoff.
                        _oq_reset: OllamaQueue | None = get_app_state(request.app).ollama_queue
                        if _oq_reset is not None:
                            _oq_reset.reset_embed_circuit()
                        logger.info(
                            "Vector + memory stores rebuilt after settings change "
                            "(backend: %s, embed_provider: %s).",
                            new_config.vector_store_backend, new_ep_name,
                        )
                    else:
                        logger.info("Provider '%s' has no embedding support; vector store disabled.", new_config.llm_provider)
                        get_app_state(request.app).vector_store = None
                        get_app_state(request.app).memory_store = None
                        vs = None
                except Exception:
                    logger.warning("Could not rebuild vector store after settings change.", exc_info=True)
                    vs = get_app_state(request.app).vector_store
                get_app_state(request.app).manual_analysis_svc = ManualAnalysisService(
                    new_config, providers, paperless_client, vector_store=vs,
                    enricher=ContractEnricher(lambda: _settings_svc.config, providers, paperless_client),
                )
                logger.info("ManualAnalysisService re-created after settings update.")
        except Exception:
            logger.warning(
                "Could not re-build providers after settings update — analysis may be unavailable.",
                exc_info=True,
            )
            get_app_state(request.app).providers = None
            get_app_state(request.app).manual_analysis_svc = None

        # Toggle the inbox poller when automation_enabled changes. The scheduler and
        # grooming-scan cron loops are always-running and self-gate on config (they
        # re-read schedule_cron / grooming_scan_cron each tick), so they need no
        # start/stop here — a cron edit takes effect within one check interval.
        new_automation = new_config.automation_enabled

        if new_automation and not old_automation:
            inbox_task: asyncio.Task[Any] | None = get_app_state(request.app).inbox_task
            if inbox_task is None or inbox_task.done():
                get_app_state(request.app).inbox_task = asyncio.create_task(
                    _automation_loop(request.app, new_config.poll_interval_seconds)
                )
                logger.info("Inbox polling started after settings update.")

        elif not new_automation and old_automation:
            inbox_task = get_app_state(request.app).inbox_task
            if inbox_task is not None and not inbox_task.done():
                inbox_task.cancel()
                logger.info("Inbox polling cancelled after settings update.")
            get_app_state(request.app).inbox_task = None

        # Rate limiter: currently uses default 60/60. Could be extended here
        # if rate limit fields are added to PaperlessIQConfig.

        result = _settings_svc.get_masked()

        # Auto-migration ran above on a backend switch; only prompt for a re-index
        # when it couldn't carry the embeddings over.
        if reindex_required:
            result["needs_reindex"] = True
            result["reindex_reason_code"] = reindex_reason_code or "backend_changed"
            result["reindex_reason"] = reindex_reason or (
                f"Vector backend is now '{new_config.vector_store_backend}'. "
                "Re-index to populate the new store."
            )
            # Migration (copying vectors without re-embedding) is only valid when the
            # backend changed AND the embedding model is unchanged — otherwise the old
            # vectors are stale / wrong-dimension and only a full re-index is correct.
            result["can_migrate"] = backend_changed and not embed_changed
        elif (chunk_changed or sparse_changed) and not embed_changed:
            result["needs_reindex"] = True
            result["reindex_reason_code"] = "chunk_changed" if chunk_changed else "sparse_language_changed"
            result["reindex_reason"] = (
                "Chunk settings changed. Existing documents keep their old chunk structure "
                "until re-indexed."
                if chunk_changed else
                "Keyword search language changed. Existing sparse vectors no longer match "
                "until re-indexed."
            )
            result["can_migrate"] = False

        return result


    @router.get("/api/config/export", tags=["config"],
                dependencies=[Depends(require_perm("can_settings"))])
    async def export_config() -> dict[str, Any]:
        """Export configuration as JSON with credentials redacted."""
        return _settings_svc.export_config()


    @router.post("/api/config/import", tags=["config"],
                 dependencies=[Depends(require_perm("can_settings"))])
    async def import_config(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Import configuration, skipping unknown/invalid fields."""
        summary = _settings_svc.import_config(body)
        await _settings_svc.persist()
        return summary


    @router.post("/api/translate-prompt", tags=["config"],
                 dependencies=[Depends(require_perm("can_settings"))])
    async def translate_prompt(body: TranslatePromptBody, request: Request) -> dict[str, Any]:
        """Translate a prompt template to the target language using the configured LLM."""
        providers = get_app_state(request.app).providers
        if not providers:
            raise HTTPException(status_code=503, detail="LLM provider not configured.")
        config = _settings_svc.config
        provider = _llm_provider(providers, config)
        if not provider:
            raise HTTPException(status_code=503, detail="LLM provider not available.")

        prompt = (
            f"Translate the following prompt template to {body.target_language}. "
            f"Preserve any {{placeholders}} exactly as they are (e.g. {{{{content}}}}). "
            f"Preserve all JSON structure and key names in English. "
            f"Only translate the natural language instructions and descriptions. "
            f"Return ONLY the translated text, nothing else.\n\n"
            f"Text to translate:\n{body.text}"
        )
        try:
            queue: OllamaQueue | None = get_app_state(request.app).ollama_queue
            if queue:
                translated = await queue.submit(Priority.ANALYSIS, lambda: provider.complete(prompt, 4096))
            else:
                translated = await provider.complete(prompt, 4096)
            return {"translated": translated.strip()}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Translation failed: {exc}")


    @router.get("/api/theme", tags=["theme"])
    async def get_theme() -> dict[str, Any]:
        """Return current theme settings."""
        config = _settings_svc.config
        # Strip legacy emoji nav_icons so existing databases self-heal automatically.
        nav_icons = {k: v for k, v in config.theme_nav_icons.items() if v not in _LEGACY_NAV_ICONS}
        return {
            "primary_color": config.theme_primary_color,
            "sidebar_from": config.theme_sidebar_from,
            "sidebar_to": config.theme_sidebar_to,
            "font": config.theme_font,
            "font_size": config.theme_font_size,
            "text_color": config.theme_text_color,
            "bg_color": config.theme_bg_color,
            "card_color": config.theme_card_color,
            "card_alt_hex": config.theme_card_alt_hex,
            "card_alt_opacity": config.theme_card_alt_opacity,
            "nav_icons": nav_icons,
            "chip_color": config.theme_chip_color,
            "mantine_color": config.mantine_color,
            "color_scheme": config.color_scheme,
        }

    return router
