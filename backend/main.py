"""FastAPI application entry point for Paperless IQ."""

from __future__ import annotations

import asyncio
import importlib.metadata
import json as _json
import logging
import os
import re as _re
import time

# Configure application logging so INFO messages from all backend modules appear
# in the container log alongside uvicorn's own access log.
logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s:%(name)s: %(message)s",
    force=True,  # override any handler uvicorn may have added first
)
from collections.abc import AsyncGenerator, Callable, Coroutine
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID, uuid4

import httpx
from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import delete as sa_delete
from sqlalchemy import func, select
from sqlalchemy import update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.analyzer import PaperlessNGXClient


def _get_app_version() -> str:
    """Read the package version from installed metadata or pyproject.toml fallback."""
    try:
        return importlib.metadata.version("paperless-iq")
    except importlib.metadata.PackageNotFoundError:
        import tomllib
        pyproject = Path(__file__).parent.parent / "pyproject.toml"
        with open(pyproject, "rb") as f:
            return tomllib.load(f)["project"]["version"]
from backend.approval_queue import ApprovalQueueService, creation_policy_map
from backend.audit_log import AuditLogService, rows_to_csv
from backend.auth import (
    PaperlessUnreachableError,
    _is_auth_required,
    check_login_rate_limit,
    check_webhook_secret,
    create_session,
    get_session_user,
    require_auth,
    revoke_session,
    validate_paperless_credentials,
)
from backend.database import AsyncSessionLocal, get_session
from backend.firefly.router import make_router as _make_firefly_router
from backend.grooming import GroomingService
from backend.inbox_monitor import InboxMonitor, Scheduler
from backend.keystore import get_machine_key
from backend.manual_analysis import ManualAnalysisService
from backend.memory_store import make_memory_store
from backend.models import MetadataSuggestion, VisionAnalysisResult
from backend.ollama_queue import OllamaQueue, Priority
from backend.orm_models import (
    ConversationSessionORM,
    DocumentTrackingORM,
    SuggestionORM,
    UserMemoryORM,
    UserPermissionsORM,
)
from backend.paperless_paging import next_page_url
from backend.pdf_utils import get_page_count
from backend.protocols import VectorStore
from backend.provider_registry import (
    build_providers,
    effective_embed_endpoint,
    resolve_embed_provider,
)
from backend.rate_limiter import RateLimiter
from backend.settings_service import SettingsService
from backend.vector_factory import make_vector_store
from backend.vector_migrate import migrate_embeddings, migrate_memories

logger = logging.getLogger(__name__)

# Global settings service instance
_settings_svc = SettingsService()


def _resolve_embed_provider(config: Any, providers: Any) -> Any | None:
    """Resolve the embedding provider for ``config``.

    Delegates to the registry's role accessor when given a
    :class:`ProviderRegistry` (so the result is cached with the config
    snapshot), and falls back to plain resolution for bare dicts — tests and
    older callers still pass those.
    """
    for_embed = getattr(providers, "for_embed", None)
    if for_embed is not None:
        return for_embed()
    return resolve_embed_provider(config, providers)


def _llm_provider(providers: Any, config: Any) -> Any | None:
    """Resolve the chat provider from a registry or a bare name-keyed dict."""
    if not providers:
        return None
    for_llm = getattr(providers, "for_llm", None)
    if for_llm is not None:
        return for_llm()
    return providers.get(config.llm_provider)


async def _fetch_all_inbox_doc_ids(
    paperless_client: Any,
    inbox_tag_id: int | None,
) -> list[int]:
    """Fetch ALL document IDs with the inbox tag, following pagination."""
    all_ids: list[int] = []
    base_url = f"{paperless_client._base_url}/api/documents/"
    params: dict[str, Any] = {"page_size": 100}
    if inbox_tag_id is not None:
        params["tags__id__in"] = inbox_tag_id
    async with httpx.AsyncClient(headers=paperless_client._headers, timeout=30) as client:
        first = True
        url: str | None = base_url
        while url:
            if first:
                resp = await client.get(url, params=params)
                first = False
            else:
                resp = await client.get(url)
            resp.raise_for_status()
            data = resp.json()
            all_ids.extend(d["id"] for d in data.get("results", []))
            url = next_page_url(url, data)
    return all_ids


def _make_analysis_callbacks(app: FastAPI, session: AsyncSession, label: str):
    """Build the ``(fetch_inbox_docs, submit_for_analysis)`` closures shared by
    the inbox poller and the scheduled (cron) batch run."""
    config = _settings_svc.config
    paperless_client: PaperlessNGXClient | None = app.state.paperless_client
    manual_svc: ManualAnalysisService | None = app.state.manual_analysis_svc
    inbox_tag_id = config.inbox_tag_id

    async def fetch_inbox_docs() -> list[int]:
        return await _fetch_all_inbox_doc_ids(paperless_client, inbox_tag_id)

    async def submit_for_analysis(doc_id: int) -> Any:
        try:
            oq = getattr(app.state, "ollama_queue", None)
            if oq:
                suggestion = await oq.submit(
                    Priority.ANALYSIS,
                    lambda did=doc_id: manual_svc.analyze(did),
                    label=f"Auto-analyzing doc {doc_id}",
                )
            else:
                suggestion = await manual_svc.analyze(doc_id)
            queue_svc = ApprovalQueueService(session)
            enqueued = await queue_svc.enqueue(suggestion)
            if config.auto_apply:
                # LLM now outputs the complete desired tag set (current state
                # was passed to it), so merge_tags=False is correct.
                # creation policies filter unknown entities before enqueue;
                # allow_new policies leave them for creation at approve time.
                # Each entity type is gated on its own policy — see D-25.
                await queue_svc.approve(
                    enqueued.id,
                    merge_tags=False,
                    create_missing=creation_policy_map(config),
                    change_source="automation",
                )
                logger.info("%s auto-approved suggestion for doc %d.", label, doc_id)
            else:
                logger.info("%s enqueued suggestion for doc %d.", label, doc_id)
        except Exception:
            logger.exception("%s analysis failed for doc %d", label, doc_id)

    return fetch_inbox_docs, submit_for_analysis


async def _automation_loop(app: FastAPI, poll_interval: int) -> None:
    """Inbox monitor: process every inbox-tagged document on each poll.

    Scheduled *batch* analysis is no longer driven from here — it runs on the
    ``schedule_cron`` cron loop (see ``_run_scheduler_batch`` / ``_cron_loop``).
    """
    while True:
        try:
            async with AsyncSessionLocal() as session:
                paperless_client: PaperlessNGXClient | None = app.state.paperless_client
                manual_svc: ManualAnalysisService | None = app.state.manual_analysis_svc
                if paperless_client is None or manual_svc is None:
                    logger.warning("Inbox polling skipped: services not configured.")
                    await asyncio.sleep(poll_interval)
                    continue
                fetch_inbox_docs, submit_for_analysis = _make_analysis_callbacks(
                    app, session, "Inbox polling"
                )
                monitor = InboxMonitor(session, fetch_inbox_docs, submit_for_analysis)
                submitted = await monitor.poll()
                if submitted:
                    logger.info("Inbox poll submitted %d documents.", len(submitted))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if _is_transient_paperless_error(exc):
                logger.warning(
                    "Inbox polling: Paperless unavailable (%s); will retry next poll.",
                    type(exc).__name__,
                )
            else:
                logger.exception("Inbox polling loop error")

        await asyncio.sleep(poll_interval)


async def _run_scheduler_batch(app: FastAPI) -> None:
    """One scheduled batch-analysis run (cron-driven via ``schedule_cron``)."""
    async with AsyncSessionLocal() as session:
        paperless_client: PaperlessNGXClient | None = app.state.paperless_client
        manual_svc: ManualAnalysisService | None = app.state.manual_analysis_svc
        if paperless_client is None or manual_svc is None:
            logger.warning("Scheduled batch skipped: services not configured.")
            return
        batch_size = _settings_svc.config.batch_size
        fetch_inbox_docs, submit_for_analysis = _make_analysis_callbacks(
            app, session, "Scheduler"
        )
        scheduler = Scheduler(session, fetch_inbox_docs, submit_for_analysis, batch_size)
        batches = await scheduler.run_batch()
        if batches:
            total = sum(len(b) for b in batches)
            logger.info("Scheduler processed %d documents in %d batches.", total, len(batches))


# ── Cron-driven scheduling (shared by schedule_cron and grooming_scan_cron) ──

def _cron_next(expr: str, after: datetime) -> datetime | None:
    """Next fire time strictly after ``after`` (read in ``after``'s time zone),
    or None if ``expr`` is not a valid cron expression."""
    try:
        from croniter import croniter
        return croniter(expr, after).get_next(datetime)
    except Exception:
        return None


async def _cron_loop(
    name: str,
    get_expr: Callable[[], str | None],
    run_job: Callable[[], Coroutine[Any, Any, None]],
    *,
    check_interval: int = 30,
    get_tz: Callable[[], str] | None = None,
) -> None:
    """Generic cron-driven loop.

    Re-reads the cron expression every tick (via ``get_expr``) so a settings
    change takes effect without a restart. Idle when the expression is
    None/empty; logs once and stays idle when it is invalid. Fires ``run_job``
    once each time the schedule comes due. ``check_interval`` bounds firing
    latency (cron schedules are coarse, so 30s is plenty). The expression is
    read in UTC, or in the IANA zone ``get_tz`` returns (DST-aware).
    """
    cur_key: tuple[str | None, str] = (None, "UTC")
    next_run: datetime | None = None

    def zone(tz_name: str) -> Any:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(tz_name)
        except Exception:
            return UTC

    while True:
        try:
            expr = (get_expr() or "").strip() or None
            tz_name = (get_tz() if get_tz else "UTC") or "UTC"
            if (expr, tz_name) != cur_key:
                cur_key = (expr, tz_name)
                next_run = _cron_next(expr, datetime.now(zone(tz_name))) if expr else None
                if expr and next_run is None:
                    logger.warning("%s: invalid cron %r — schedule disabled.", name, expr)
                elif expr:
                    logger.info("%s: scheduled (next run %s).", name, next_run.isoformat())
            if next_run is not None and datetime.now(UTC) >= next_run:
                logger.info("%s: cron due — running.", name)
                await run_job()
                next_run = _cron_next(cur_key[0] or "", datetime.now(zone(cur_key[1])))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("%s: cron loop error", name)

        await asyncio.sleep(check_interval)


async def _run_scheduled_grooming_scan(app: FastAPI) -> None:
    """One scheduled grooming scan (cron-driven via ``grooming_scan_cron``).

    Incremental: only entities that are new, whose description changed, or whose
    documents were re-embedded since their last scan are re-examined (see
    ``collect_scan_candidates(incremental=True)``).
    Respects the same guards as the manual scan route — disabled on bedrock_kb,
    skipped while the embed circuit breaker is open or a scan already runs."""
    config = _settings_svc.config
    if not getattr(config, "grooming_enabled", False):
        return
    if getattr(config, "vector_store_backend", "local") == "bedrock_kb":
        logger.info("Scheduled grooming scan skipped: unavailable on bedrock_kb backend.")
        return
    vs = getattr(app.state, "vector_store", None)
    if vs is None:
        logger.info("Scheduled grooming scan skipped: vector store not configured.")
        return
    oq = getattr(app.state, "ollama_queue", None)
    if oq is not None and oq.cached_health.get("embed") is False:
        logger.info("Scheduled grooming scan skipped: embed circuit breaker open.")
        return

    from backend.grooming import _scan_lock
    if _scan_lock.locked():
        logger.info("Scheduled grooming scan skipped: a scan is already running.")
        return

    entity_types = getattr(
        config, "grooming_entity_types", ["tag", "correspondent", "document_type"]
    )
    pc = getattr(app.state, "paperless_client", None)
    providers = getattr(app.state, "providers", None)
    async with AsyncSessionLocal() as session:
        svc = GroomingService(session, pc, providers, config, vector_store=vs)
        await svc.start_scan(entity_types, incremental=True)
    logger.info("Scheduled grooming scan started (incremental) for %s.", entity_types)


async def _heal_dim_mismatch(vs: Any, embed_provider: Any) -> bool:
    """Auto-reset the vector store if its stored dimension differs from the embed model.

    Must be called *before* _background_index so the indexer starts with an empty
    already_indexed set rather than skipping all documents thinking they are current.
    Returns True if a reset was performed.
    """
    get_dim = getattr(vs, "get_collection_dim", None)
    if get_dim is None:
        return False
    existing_dim = await get_dim()
    if existing_dim is None:
        return False
    try:
        test_emb = await asyncio.wait_for(embed_provider.embed("test"), timeout=15.0)
        expected_dim = len(test_emb)
    except Exception:
        logger.debug("_heal_dim_mismatch: test embed failed, skipping check.", exc_info=True)
        return False
    if existing_dim == expected_dim:
        return False
    logger.warning(
        "Vector store dimension mismatch: collection has %d-dim vectors but the current "
        "embedding model produces %d dims. Auto-resetting — full reindex will follow.",
        existing_dim, expected_dim,
    )
    await vs.reset()
    return True


async def _background_index(
    paperless_client: PaperlessNGXClient,
    vector_store: VectorStore,
    config: Any,
    queue: OllamaQueue | None = None,
) -> None:
    """Index processed documents into the vector store in the background.

    Fetches all documents from Paperless NGX (excluding the inbox tag),
    and upserts those not already in the store.
    """
    try:
        existing_count = await vector_store.count()
        logger.info("Vector store has %d chunks. Starting background index...", existing_count)

        base = paperless_client._base_url
        headers = paperless_client._headers
        inbox_tag_id = config.inbox_tag_id
        indexed = 0
        total_to_index = 0

        # Fetch entity name lookups for metadata enrichment
        tag_id_to_name: dict[int, str] = {}
        corr_id_to_name: dict[int, str] = {}
        dt_id_to_name: dict[int, str] = {}
        cf_id_to_name: dict[int, str] = {}

        async with httpx.AsyncClient(headers=headers, timeout=30) as lookup_client:
            for entity, lookup in [
                ("tags", tag_id_to_name),
                ("correspondents", corr_id_to_name),
                ("document_types", dt_id_to_name),
                ("custom_fields", cf_id_to_name),
            ]:
                eurl: str | None = f"{base}/api/{entity}/?page_size=100"
                while eurl:
                    r = await lookup_client.get(eurl)
                    if r.status_code != 200:
                        break
                    d = r.json()
                    for item in d.get("results", []):
                        lookup[item["id"]] = item.get("name", "")
                    eurl = next_page_url(eurl, d)

        # Get total count first for progress tracking
        async with httpx.AsyncClient(headers=headers, timeout=30) as count_client:
            r = await count_client.get(f"{base}/api/documents/", params={"page_size": 1})
            if r.status_code == 200:
                total_to_index = r.json().get("count", 0)

        # Get already-indexed document IDs to skip re-embedding
        # Also checks chunk completeness: if a doc has fewer chunks than expected, re-index it
        already_indexed: set[int] = set()
        try:
            # Count chunks per document and check against expected total
            doc_chunk_counts, doc_expected_chunks = await vector_store.get_indexed_chunk_counts()

            incomplete = 0
            for doc_id_part, count in doc_chunk_counts.items():
                expected = doc_expected_chunks.get(doc_id_part, count)
                if count >= expected:
                    already_indexed.add(doc_id_part)
                else:
                    incomplete += 1

            logger.info(
                "Vector store: %d documents fully indexed, %d incomplete (will re-index).",
                len(already_indexed), incomplete,
            )
        except Exception:
            logger.debug("Could not read existing index; will re-index all.", exc_info=True)

        # Initialise progress at the already-indexed count so the UI doesn't
        # misleadingly show 0/N on every restart when most docs are done.
        already_done = len(already_indexed)
        if queue:
            queue.set_embedding_progress(total_to_index, already_done)

        # inbox_skipped: docs seen in this run that are excluded by the inbox tag
        # (they are NOT in already_indexed, so we add them on top of already_done)
        inbox_skipped = 0
        # Process documents concurrently. The vector store's embed semaphore is the
        # real throttle on simultaneous API calls (shared across all in-flight docs),
        # so matching the doc-level limit to embed_concurrency overlaps documents
        # without ever exceeding the configured embedding budget. For local Ollama
        # (concurrency 1) this stays effectively sequential.
        doc_concurrency = max(1, getattr(vector_store, "embed_concurrency", 1))
        doc_sem = asyncio.Semaphore(doc_concurrency)
        # Set once on a dimension mismatch: every remaining doc would fail the same
        # way, so we stop the whole run rather than retry-storm through the archive.
        fatal_mismatch = False

        async def _process_doc(doc_id: int, content: str, meta: dict) -> None:
            nonlocal indexed, fatal_mismatch
            async with doc_sem:
                for _attempt in range(1, 4):
                    if fatal_mismatch:
                        return
                    try:
                        if queue:
                            await queue.await_embed_available()
                        await vector_store.upsert(doc_id, content, meta)
                        if queue:
                            queue.record_embed_success()
                        await _record_document_embed(
                            doc_id, meta.get("title"), "system:index", tag_ids=meta.get("tag_ids"),
                        )
                        indexed += 1
                        if queue:
                            queue.set_embedding_progress(
                                total_to_index, already_done + indexed + inbox_skipped
                            )
                        return  # success — move to next document
                    except Exception as exc:
                        exc_str = str(exc)
                        if "dimension" in exc_str.lower() and "got" in exc_str.lower():
                            logger.warning(
                                "Embedding dimension mismatch while indexing document %d: %s\n"
                                "  → The vector store was built with a different embedding model.\n"
                                "  → Go to Settings → Processing and click 'Reindex Vector Store' to rebuild it.",
                                doc_id, exc_str,
                            )
                            fatal_mismatch = True  # stop — every remaining document will fail too
                            return
                        if queue:
                            queue.record_embed_failure(exc_str)
                        if _attempt < 3:
                            logger.warning(
                                "Embed attempt %d/3 failed for document %d (%s), retrying in %ds.",
                                _attempt, doc_id, exc_str, _attempt * 2,
                            )
                            await asyncio.sleep(float(_attempt * 2))
                        else:
                            logger.warning(
                                "All 3 embed attempts failed for document %d (%s). "
                                "Tasks will pause until the embed service recovers or the "
                                "embedding settings are fixed.",
                                doc_id, exc_str,
                            )

        url: str | None = f"{base}/api/documents/?page_size=50&ordering=-added"
        async with httpx.AsyncClient(headers=headers, timeout=60) as client:
            while url:
                resp = await client.get(url)
                if resp.status_code != 200:
                    break
                data = resp.json()
                pending: list = []
                for doc in data.get("results", []):
                    doc_id = doc["id"]
                    doc_tags = doc.get("tags", [])
                    # Skip docs with the inbox tag (unprocessed); count them so
                    # progress can still reach total_to_index at the end
                    if inbox_tag_id and inbox_tag_id in doc_tags:
                        inbox_skipped += 1
                        if queue:
                            queue.set_embedding_progress(
                                total_to_index, already_done + indexed + inbox_skipped
                            )
                        continue
                    # Already indexed — don't double-count vs. already_done
                    if doc_id in already_indexed:
                        continue
                    content = doc.get("content", "")
                    if not content:
                        continue
                    # Resolve tag/correspondent/doctype/custom-field names for metadata
                    raw_cfs = doc.get("custom_fields") or []
                    custom_fields: dict[str, Any] = {}
                    for cf_entry in raw_cfs:
                        fid = cf_entry.get("field")
                        val = cf_entry.get("value")
                        name = cf_id_to_name.get(fid, "") if fid is not None else ""
                        if name and val is not None:
                            custom_fields[name] = val
                    meta = {
                        "title": doc.get("title", ""),
                        "tags": [tag_id_to_name.get(tid, "") for tid in doc_tags if tag_id_to_name.get(tid)],
                        "tag_ids": doc_tags,
                        "correspondent": corr_id_to_name.get(doc.get("correspondent") or 0, ""),
                        "document_type": dt_id_to_name.get(doc.get("document_type") or 0, ""),
                        "custom_fields": custom_fields,
                    }
                    pending.append(_process_doc(doc_id, content, meta))

                # Embed this page's documents concurrently (bounded by doc_sem).
                if pending:
                    await asyncio.gather(*pending)
                if fatal_mismatch:
                    return  # dimension mismatch — abort the whole run
                url = next_page_url(url, data)
                # Yield to event loop between pages
                await asyncio.sleep(0.1)

        logger.info("Background indexing complete: %d new documents indexed, %d inbox-skipped, %d already indexed.", indexed, inbox_skipped, already_done)
        if queue:
            queue.set_embedding_progress(total_to_index, total_to_index)  # mark complete
    except Exception as exc:
        if _is_transient_paperless_error(exc):
            logger.warning(
                "Background indexing: Paperless unavailable (%s); will retry later.",
                type(exc).__name__,
            )
        else:
            logger.warning("Background indexing failed.", exc_info=True)


async def _embed_health_monitor(app: FastAPI, queue: OllamaQueue) -> None:
    """Restore the embed circuit-breaker when the service comes back online.

    When the circuit is closed this loop is essentially free — it sleeps 30s
    and checks a local flag. When the circuit is open it sends a real minimal
    embed call (same path as production embeds) with exponential backoff:
    30 s → 60 → 120 → 240 → 300 s cap. Using a real call means recovery is
    confirmed by the actual embed endpoint, not just credential presence.
    """
    _MIN_INTERVAL = 30
    _MAX_INTERVAL = 300
    poll_interval = _MIN_INTERVAL

    while True:
        try:
            await asyncio.sleep(poll_interval)
            if queue.embed_available:
                poll_interval = _MIN_INTERVAL  # reset when healthy
                continue
            vs = getattr(app.state, "vector_store", None)
            if vs is None:
                continue
            ok = await asyncio.wait_for(vs.embed_probe(), timeout=10.0)
            if ok:
                queue.record_embed_success()  # resets failure counter + closes circuit
                poll_interval = _MIN_INTERVAL
            else:
                poll_interval = min(poll_interval * 2, _MAX_INTERVAL)
                logger.debug(
                    "Embed health check failed — circuit still open. Next check in %ds.",
                    poll_interval,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Embed health monitor error.", exc_info=True)


async def _audit_cleanup_loop() -> None:
    """Delete audit log entries older than the configured retention period.

    Runs once at startup and then every 24 hours. Honours the
    ``audit_retention_days`` setting (default 180 days).
    """
    while True:
        try:
            retention = _settings_svc.config.audit_retention_days
            async with AsyncSessionLocal() as db:
                deleted = await AuditLogService(db).cleanup(retention)
                if deleted:
                    logger.info("Audit log cleanup: removed %d entries older than %d days.", deleted, retention)
        except Exception:
            logger.warning("Audit log cleanup loop error", exc_info=True)
        await asyncio.sleep(86400)  # once per day


async def _session_expiry_loop(app: FastAPI) -> None:
    """Extract memories from sessions older than 24 hours, then delete them.

    Runs immediately at startup (to catch sessions that expired while the app
    was down) and then every hour. Memory extraction is skipped gracefully if
    providers are unavailable or memory is disabled.
    """
    while True:
        try:
            config = _settings_svc.config
            providers = getattr(app.state, "providers", None)
            memory_store = getattr(app.state, "memory_store", None)

            cutoff = datetime.now(UTC) - timedelta(hours=24)
            async with AsyncSessionLocal() as db:
                result = await db.execute(
                    select(ConversationSessionORM).where(
                        ConversationSessionORM.updated_at < cutoff
                    )
                )
                expired = result.scalars().all()

            if expired:
                logger.info("Session expiry: processing %d expired session(s)", len(expired))
                provider = _llm_provider(providers, config)
                for session in expired:
                    if provider and memory_store:
                        try:
                            await _extract_memories_from_session(session, provider, memory_store, config)
                        except Exception:
                            logger.warning(
                                "Session expiry: memory extraction failed for session %s",
                                session.id, exc_info=True,
                            )
                    async with AsyncSessionLocal() as db:
                        await db.execute(
                            sa_delete(ConversationSessionORM).where(
                                ConversationSessionORM.id == session.id
                            )
                        )
                        await db.commit()
        except Exception:
            logger.warning("Session expiry loop error", exc_info=True)

        await asyncio.sleep(3600)


async def _record_document_embed(
    doc_id: int, title: str | None, source: str, tag_ids: list[int] | None = None,
) -> None:
    """Stamp ``last_embedded_at``/``last_tag_ids_json`` and write an ``embedded`` audit event.

    Called after every successful document embed so the audit log carries a
    full embed history (with the document title) — making double-embeds
    (e.g. webhook-on-add + post-approval) visible — and so the content-drift
    reindex has a per-document "vector last refreshed at" to compare against.
    ``source`` is the trigger: ``"system:index"``, ``"approval"``, ``"webhook"``,
    ``"system:flush"``, ``"drift"``, ``"tag_drift"``, …

    ``tag_ids`` snapshots the tag IDs embedded *this* time, so the tag-drift
    reindex can later detect a removal (bulk-edit or a whole tag deletion)
    that fired neither the webhook nor a ``modified`` bump. Pass it whenever
    the caller has the document's current tags to hand; omit it only where
    they're genuinely unavailable — a missing snapshot just means the
    tag-drift scan skips that document rather than treating it as changed.
    """
    try:
        async with AsyncSessionLocal() as db:
            tracking = await db.get(DocumentTrackingORM, doc_id)
            now = datetime.now(UTC)
            if tracking is None:
                tracking = DocumentTrackingORM(document_id=doc_id, first_seen_at=now)
                db.add(tracking)
            tracking.last_embedded_at = now
            if tag_ids is not None:
                tracking.last_tag_ids_json = _json.dumps(sorted(set(tag_ids)))
            await AuditLogService(db).record_event(
                action_type="embedded",
                change_source=source,
                document_id=doc_id,
                document_title=title or None,
                new_value=f"document embedded ({source})",
                changed_at=now,
            )  # record_event commits — flushes the tracking stamp too
    except Exception:
        logger.debug("Embed audit/stamp failed for doc %d", doc_id, exc_info=True)


async def schedule_reembed(
    doc_id: int,
    content: str,
    meta: dict,
    vs: Any,
    source: str = "system",
) -> None:
    """Re-embed a document, deferring if embed_refresh_mode != 'immediate'.

    - immediate: calls vs.upsert() right away (current behaviour, default),
      then records the embed (audit event + last_embedded_at).
    - daily/manual: stamps reembed_dirty_since and returns.  The daily flush
      loop (or the manual /api/embeddings/refresh route) does the actual
      re-embed later and records it then.

    First-time indexing (in _background_index) bypasses this and calls
    vs.upsert() directly — deferred re-embedding only applies to re-embeds
    of already-indexed documents.  ``source`` labels the trigger in the audit
    log (e.g. "approval", "webhook", "drift").
    """
    mode = getattr(_settings_svc.config, "embed_refresh_mode", "immediate")
    if mode == "immediate":
        await vs.upsert(doc_id, content, meta)
        await _record_document_embed(doc_id, meta.get("title"), source, tag_ids=meta.get("tag_ids"))
        return

    # Stamp dirty for later flush
    async with AsyncSessionLocal() as db:
        tracking = await db.get(DocumentTrackingORM, doc_id)
        if tracking and tracking.reembed_dirty_since is None:
            tracking.reembed_dirty_since = datetime.now(UTC)
            await db.commit()


async def _daily_reembed_loop(app: FastAPI) -> None:
    """Flush dirty documents once per day at embed_refresh_hour (UTC).

    Only active when embed_refresh_mode == "daily".  Skips gracefully if
    the vector store or Paperless client is unavailable.
    """
    while True:
        await asyncio.sleep(60)  # check every minute whether it's flush time
        try:
            config = _settings_svc.config
            if getattr(config, "embed_refresh_mode", "immediate") != "daily":
                continue
            now_utc = datetime.now(UTC)
            flush_hour = getattr(config, "embed_refresh_hour", 3)
            if now_utc.hour != flush_hour or now_utc.minute != 0:
                continue
            vs = getattr(app.state, "vector_store", None)
            pc = getattr(app.state, "paperless_client", None)
            if vs and pc:
                await _flush_dirty_reembeds(vs, pc)
        except Exception:
            logger.warning("Daily re-embed loop error", exc_info=True)


def _is_transient_paperless_error(exc: BaseException) -> bool:
    """True when *exc* reflects a temporary Paperless-NGX outage rather than a
    bug — connection failures, timeouts, and 5xx responses.

    Paperless-NGX is briefly unreachable while it restarts or runs its nightly
    maintenance tasks. Those blips are expected and self-heal on the next tick,
    so callers log a single concise warning instead of a full traceback and
    keep retrying. Genuine/unexpected errors still surface loudly.
    """
    if isinstance(exc, httpx.TransportError):
        # ConnectError ("All connection attempts failed"), timeouts, protocol
        # errors, pool exhaustion — all subclasses of TransportError.
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500
    return False


async def _purge_deleted_document(vs: Any, doc_id: int) -> None:
    """Remove all local trace of a document that no longer exists in Paperless.

    Called when a re-embed flush gets a 404 for the document: the document was
    deleted in Paperless-NGX, so its vector and its tracking row are stale.
    Dropping both stops the row being retried forever (it would re-log the same
    404 on every daily flush) and keeps the deleted document out of Discovery
    search results.
    """
    try:
        await vs.delete(doc_id)
    except Exception:
        logger.warning("Failed to purge vector for deleted doc %d", doc_id, exc_info=True)
    async with AsyncSessionLocal() as db:
        t = await db.get(DocumentTrackingORM, doc_id)
        if t:
            await db.delete(t)
            await db.commit()
    logger.info(
        "Re-embed flush: document %d no longer exists in Paperless — "
        "dropped stale tracking row and vector.",
        doc_id,
    )


async def _flush_dirty_reembeds(vs: Any, pc: Any) -> None:
    """Re-embed all documents marked dirty (reembed_dirty_since IS NOT NULL)."""
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(DocumentTrackingORM).where(DocumentTrackingORM.reembed_dirty_since.isnot(None))
        )
        dirty_rows = result.scalars().all()

    if not dirty_rows:
        return

    base_url = pc._base_url
    headers = pc._headers

    # Resolve entity ID → name lookups once. The Paperless document endpoint
    # returns integer IDs for tags/correspondent/document_type; _build_embed_prefix
    # needs names (joining raw ints raises TypeError), so mirror the indexing path.
    tag_id_to_name: dict[int, str] = {}
    corr_id_to_name: dict[int, str] = {}
    dt_id_to_name: dict[int, str] = {}
    cf_id_to_name: dict[int, str] = {}
    async with httpx.AsyncClient(headers=headers, timeout=30) as lookup_client:
        for entity, lookup in [
            ("tags", tag_id_to_name),
            ("correspondents", corr_id_to_name),
            ("document_types", dt_id_to_name),
            ("custom_fields", cf_id_to_name),
        ]:
            eurl: str | None = f"{base_url}/api/{entity}/?page_size=100"
            while eurl:
                r = await lookup_client.get(eurl)
                if r.status_code != 200:
                    break
                d = r.json()
                for item in d.get("results", []):
                    lookup[item["id"]] = item.get("name", "")
                eurl = next_page_url(eurl, d)

    logger.info("Re-embed flush: processing %d dirty document(s).", len(dirty_rows))
    flushed = 0
    purged = 0
    for tracking in dirty_rows:
        doc_id = tracking.document_id
        try:
            content = await pc.get_document_ocr_text(doc_id)
            if not content:
                continue
            # Fetch current metadata
            async with httpx.AsyncClient(headers=headers, timeout=30) as client:
                r = await client.get(f"{base_url}/api/documents/{doc_id}/")
                if r.status_code != 200:
                    continue
                doc = r.json()
            doc_tags = doc.get("tags") or []
            custom_fields: dict[str, Any] = {}
            for cf_entry in doc.get("custom_fields") or []:
                fid = cf_entry.get("field")
                val = cf_entry.get("value")
                name = cf_id_to_name.get(fid, "") if fid is not None else ""
                if name and val is not None:
                    custom_fields[name] = val
            meta = {
                "title": doc.get("title", ""),
                "tags": [tag_id_to_name.get(tid, "") for tid in doc_tags if tag_id_to_name.get(tid)],
                "tag_ids": doc_tags,
                "correspondent": corr_id_to_name.get(doc.get("correspondent") or 0, ""),
                "document_type": dt_id_to_name.get(doc.get("document_type") or 0, ""),
                "custom_fields": custom_fields,
            }
            await vs.upsert(doc_id, content, meta)
            async with AsyncSessionLocal() as db:
                t = await db.get(DocumentTrackingORM, doc_id)
                if t:
                    t.reembed_dirty_since = None
                    await db.commit()
            await _record_document_embed(doc_id, doc.get("title"), "system:flush", tag_ids=doc_tags)
            flushed += 1
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                # Document deleted in Paperless — drop the stale row + vector so
                # it stops being retried on every flush.
                await _purge_deleted_document(vs, doc_id)
                purged += 1
            elif _is_transient_paperless_error(exc):
                logger.warning(
                    "Re-embed flush: Paperless returned %d for doc %d; will retry.",
                    exc.response.status_code, doc_id,
                )
            else:
                logger.warning("Re-embed flush failed for doc %d", doc_id, exc_info=True)
        except Exception as exc:
            if _is_transient_paperless_error(exc):
                logger.warning(
                    "Re-embed flush: Paperless unreachable for doc %d (%s); will retry.",
                    doc_id, type(exc).__name__,
                )
            else:
                logger.warning("Re-embed flush failed for doc %d", doc_id, exc_info=True)
    logger.info(
        "Re-embed flush complete: %d/%d re-embedded, %d stale document(s) purged.",
        flushed, len(dirty_rows), purged,
    )


def _parse_paperless_dt(value: str | None) -> datetime | None:
    """Parse a Paperless ISO timestamp to an aware UTC datetime, or None."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


async def _run_content_drift_reindex(app: FastAPI) -> None:
    """Re-embed documents whose Paperless ``modified`` is newer than our last
    embed — a safety net for content/OCR edits that didn't fire the webhook.

    Queries a window slightly wider than the configured interval, then re-embeds
    only documents whose vector is actually stale (``modified`` after
    ``last_embedded_at``), so it never double-embeds unchanged documents.
    """
    config = _settings_svc.config
    days = getattr(config, "content_drift_reindex_days", 0)
    if days <= 0:
        return
    vs = getattr(app.state, "vector_store", None)
    pc = getattr(app.state, "paperless_client", None)
    if not vs or not pc:
        return

    base, headers = pc._base_url, pc._headers
    cutoff = (datetime.now(UTC) - timedelta(days=days + 1)).date().isoformat()

    # id→name lookups so the re-embedded vector keeps its D-18 metadata prefix.
    tag_names: dict[int, str] = {}
    corr_names: dict[int, str] = {}
    dt_names: dict[int, str] = {}
    cf_names: dict[int, str] = {}
    async with httpx.AsyncClient(headers=headers, timeout=30) as lc:
        for entity, lookup in (
            ("tags", tag_names), ("correspondents", corr_names),
            ("document_types", dt_names), ("custom_fields", cf_names),
        ):
            eurl: str | None = f"{base}/api/{entity}/?page_size=100"
            while eurl:
                r = await lc.get(eurl)
                if r.status_code != 200:
                    break
                d = r.json()
                for item in d.get("results", []):
                    lookup[item["id"]] = item.get("name", "")
                eurl = next_page_url(eurl, d)

    checked = reembedded = 0
    url: str | None = (
        f"{base}/api/documents/?page_size=100&ordering=-modified"
        f"&modified__date__gte={cutoff}"
    )
    async with httpx.AsyncClient(headers=headers, timeout=60) as client:
        while url:
            r = await client.get(url)
            if r.status_code != 200:
                logger.warning("Content-drift reindex: Paperless returned %d.", r.status_code)
                break
            data = r.json()
            for doc in data.get("results", []):
                doc_id = doc["id"]
                checked += 1
                modified = _parse_paperless_dt(doc.get("modified"))
                async with AsyncSessionLocal() as db:
                    t = await db.get(DocumentTrackingORM, doc_id)
                    last = t.last_embedded_at if t else None
                if last is not None:
                    if last.tzinfo is None:
                        last = last.replace(tzinfo=UTC)
                    if modified is not None and last >= modified:
                        continue  # vector already at/after the content change
                content = doc.get("content", "")
                if not content:
                    continue
                raw_cfs = doc.get("custom_fields") or []
                custom_fields: dict[str, Any] = {}
                for cf_entry in raw_cfs:
                    fid = cf_entry.get("field")
                    val = cf_entry.get("value")
                    name = cf_names.get(fid, "") if fid is not None else ""
                    if name and val is not None:
                        custom_fields[name] = val
                doc_tags = doc.get("tags", [])
                meta = {
                    "title": doc.get("title", ""),
                    "tags": [tag_names.get(tid, "") for tid in doc_tags if tag_names.get(tid)],
                    "tag_ids": doc_tags,
                    "correspondent": corr_names.get(doc.get("correspondent") or 0, ""),
                    "document_type": dt_names.get(doc.get("document_type") or 0, ""),
                    "custom_fields": custom_fields,
                }
                try:
                    await schedule_reembed(doc_id, content, meta, vs, source="drift")
                    reembedded += 1
                except Exception:
                    logger.warning("Content-drift re-embed failed for doc %d", doc_id, exc_info=True)
            url = next_page_url(url, data)
    logger.info(
        "Content-drift reindex: checked %d doc(s) modified since %s, re-embedded %d.",
        checked, cutoff, reembedded,
    )


async def _run_tag_drift_reindex(app: FastAPI) -> None:
    """Re-embed documents whose current tags no longer match what was embedded —
    a safety net for tag removals that content-drift can't see.

    Paperless NGX's bulk-edit ``remove_tag``/``modify_tags`` (and, by extension,
    deleting a tag outright, which cascades through every document that carried
    it) does neither of the two things this app otherwise relies on to notice a
    change: it doesn't fire the ``document_updated`` webhook trigger (that only
    fires for the single-document edit path), and it doesn't bump the
    document's ``modified`` timestamp (the tag M2M is changed without a model
    ``.save()``). So a bulk tag removal is invisible to both the webhook and
    the content-drift reindex above, and stale tags linger forever in already-
    embedded chunks (D-18's metadata prefix).

    This scans *every* document's current tag IDs — not just recently-modified
    ones, since "recently modified" is exactly what a tag-only bulk edit isn't —
    and compares them against ``document_tracking.last_tag_ids_json``, the
    snapshot taken at the document's last embed. A mismatch schedules a
    re-embed. Documents with no snapshot yet (pre-migration embeds) are
    skipped rather than treated as changed; they get a snapshot the next time
    anything re-embeds them.
    """
    config = _settings_svc.config
    days = getattr(config, "content_drift_reindex_days", 0)
    if days <= 0:
        return
    vs = getattr(app.state, "vector_store", None)
    pc = getattr(app.state, "paperless_client", None)
    if not vs or not pc:
        return

    base, headers = pc._base_url, pc._headers

    tag_names: dict[int, str] = {}
    corr_names: dict[int, str] = {}
    dt_names: dict[int, str] = {}
    cf_names: dict[int, str] = {}
    async with httpx.AsyncClient(headers=headers, timeout=30) as lc:
        for entity, lookup in (
            ("tags", tag_names), ("correspondents", corr_names),
            ("document_types", dt_names), ("custom_fields", cf_names),
        ):
            eurl: str | None = f"{base}/api/{entity}/?page_size=100"
            while eurl:
                r = await lc.get(eurl)
                if r.status_code != 200:
                    break
                d = r.json()
                for item in d.get("results", []):
                    lookup[item["id"]] = item.get("name", "")
                eurl = next_page_url(eurl, d)

    checked = reembedded = 0
    url: str | None = f"{base}/api/documents/?page_size=100"
    async with httpx.AsyncClient(headers=headers, timeout=60) as client:
        while url:
            r = await client.get(url)
            if r.status_code != 200:
                logger.warning("Tag-drift reindex: Paperless returned %d.", r.status_code)
                break
            data = r.json()
            for doc in data.get("results", []):
                doc_id = doc["id"]
                checked += 1
                doc_tags = doc.get("tags") or []
                current = _json.dumps(sorted(set(doc_tags)))
                async with AsyncSessionLocal() as db:
                    t = await db.get(DocumentTrackingORM, doc_id)
                    last_snapshot = t.last_tag_ids_json if t else None
                if last_snapshot is None or last_snapshot == current:
                    continue  # no baseline yet, or tags unchanged since last embed

                content = doc.get("content", "")
                if not content:
                    continue
                raw_cfs = doc.get("custom_fields") or []
                custom_fields: dict[str, Any] = {}
                for cf_entry in raw_cfs:
                    fid = cf_entry.get("field")
                    val = cf_entry.get("value")
                    name = cf_names.get(fid, "") if fid is not None else ""
                    if name and val is not None:
                        custom_fields[name] = val
                meta = {
                    "title": doc.get("title", ""),
                    "tags": [tag_names.get(tid, "") for tid in doc_tags if tag_names.get(tid)],
                    "tag_ids": doc_tags,
                    "correspondent": corr_names.get(doc.get("correspondent") or 0, ""),
                    "document_type": dt_names.get(doc.get("document_type") or 0, ""),
                    "custom_fields": custom_fields,
                }
                try:
                    await schedule_reembed(doc_id, content, meta, vs, source="tag_drift")
                    reembedded += 1
                except Exception:
                    logger.warning("Tag-drift re-embed failed for doc %d", doc_id, exc_info=True)
            url = next_page_url(url, data)
    logger.info(
        "Tag-drift reindex: checked %d doc(s), re-embedded %d with changed tags.",
        checked, reembedded,
    )


async def _content_drift_loop(app: FastAPI) -> None:
    """Periodic content- and tag-drift safety net. Idles when
    content_drift_reindex_days <= 0. First run one interval after startup,
    then every interval — the webhook stays the primary, real-time re-embed
    path for both content edits and single-document tag edits; this loop only
    catches what it missed (OCR/content edits with no bumped webhook, and bulk
    tag removals/deletions, which bump neither `modified` nor the webhook)."""
    days0 = getattr(_settings_svc.config, "content_drift_reindex_days", 7) or 7
    next_run = datetime.now(UTC) + timedelta(days=days0)
    while True:
        await asyncio.sleep(3600)  # hourly check is plenty for a weekly job
        try:
            days = getattr(_settings_svc.config, "content_drift_reindex_days", 0)
            if days <= 0:
                continue
            if datetime.now(UTC) >= next_run:
                await _run_content_drift_reindex(app)
                await _run_tag_drift_reindex(app)
                next_run = datetime.now(UTC) + timedelta(days=days)
        except Exception:
            logger.warning("Content-drift loop error", exc_info=True)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application lifespan: startup and shutdown hooks."""
    logger.info("Paperless IQ starting up")

    # Fail closed: authentication is enforced only when PAPERLESS_URL is set
    # (login validates credentials against Paperless). Without it the app would
    # serve every page with no login at all. Refuse to start rather than run
    # open — a misconfiguration must never silently disable auth.
    if not os.environ.get("PAPERLESS_URL", "").strip():
        logger.critical(
            "PAPERLESS_URL is not set. Paperless IQ will not start without it: "
            "authentication depends on Paperless, and starting anyway would leave "
            "every page reachable with no login. Set PAPERLESS_URL (and "
            "PAPERLESS_TOKEN) and restart."
        )
        raise RuntimeError(
            "PAPERLESS_URL is required — refusing to start without authentication configured."
        )

    # Bring the database schema to head via Alembic. Existing pre-Alembic and
    # stale-revision databases are auto-adopted (stamped at the matching
    # baseline) on first run — see backend/db_migrate.py.
    from backend.db_migrate import run_migrations
    await run_migrations()

    # Load persisted settings from DB (seeds from env vars on first run)
    await _settings_svc.load_from_db()

    # Auto-generate webhook secret on first run so the callback URL is always authenticated.
    if not _settings_svc.config.webhook_secret:
        import secrets as _secrets
        await _settings_svc.update_and_persist({"webhook_secret": _secrets.token_urlsafe(24)})
        logger.info("Generated webhook secret (embedded in callback URL when webhook is registered).")

    # Initialize all app.state attributes to safe defaults
    app.state.providers = None
    app.state.paperless_client = None
    app.state.manual_analysis_svc = None
    app.state.rate_limiter = RateLimiter()
    app.state.inbox_task = None
    app.state.scheduler_task = None
    app.state.grooming_scan_task = None
    app.state.firefly_rematch_task = None
    app.state.firefly_merge_task = None
    app.state.session_expiry_task = None
    app.state.vector_store = None
    app.state.ollama_queue = None
    app.state.memory_store = None

    config = _settings_svc.config
    secret_key = get_machine_key()

    # Build LLM providers (graceful degradation if credentials missing)
    providers: dict[str, Any] | None = None
    try:
        providers = build_providers(config, secret_key)
        app.state.providers = providers
        logger.info("LLM providers initialized: %s", list(providers.keys()))
    except Exception:
        logger.warning("Could not initialize LLM providers — analysis will be unavailable.", exc_info=True)

    # Create Paperless NGX client (graceful degradation if env vars missing)
    paperless_url = os.environ.get("PAPERLESS_URL", "")
    paperless_token = os.environ.get("PAPERLESS_TOKEN", "")
    paperless_client: PaperlessNGXClient | None = None
    try:
        if paperless_url and paperless_token:
            paperless_client = PaperlessNGXClient(paperless_url, paperless_token)
            app.state.paperless_client = paperless_client
            logger.info("Paperless NGX client initialized for %s", paperless_url)
        else:
            # Name exactly which variable is missing — the two have different
            # consequences and the generic "URL or TOKEN" message hides which.
            missing = [
                name for name, val in
                (("PAPERLESS_URL", paperless_url), ("PAPERLESS_TOKEN", paperless_token))
                if not val
            ]
            logger.warning(
                "Paperless NGX integration disabled — missing env var(s): %s.",
                ", ".join(missing),
            )
    except Exception:
        logger.warning("Could not create Paperless NGX client.", exc_info=True)

    # PAPERLESS_URL is guaranteed set (startup guard above). A missing token
    # still leaves auth enforced but breaks every Paperless operation, so warn
    # loudly rather than fail — the deployment is secure but non-functional.
    if not paperless_token:
        logger.warning(
            "PAPERLESS_TOKEN is not set — login is enforced, but Paperless "
            "operations (search, metadata writes, indexing) will fail until it "
            "is configured."
        )

    # Create ManualAnalysisService if both providers and client are available
    if providers and paperless_client:
        # Initialize vector store for smart entity selection
        try:
            embed_provider = _resolve_embed_provider(config, providers)
            if embed_provider is None:
                raise ValueError(
                    f"Provider '{config.llm_provider}' does not support embeddings; "
                    "smart entity selection disabled."
                )
            ep_name = getattr(config, "embed_provider", "ollama")
            vector_store = make_vector_store(
                config, embed_provider, getattr(config, "embed_concurrency", 1), providers
            )
            app.state.vector_store = vector_store
            if vector_store is not None:
                logger.info(
                    "Vector store initialized (backend: %s, embed_provider: %s).",
                    config.vector_store_backend, ep_name,
                )
            else:
                logger.warning(
                    "Vector store not initialized for backend '%s'.", config.vector_store_backend
                )
        except Exception:
            logger.warning("Could not initialize vector store — smart entity selection disabled.", exc_info=True)
            vector_store = None

        # Initialize the Ollama request queue
        ollama_queue = OllamaQueue(max_concurrency=1)
        ollama_queue.start()
        app.state.ollama_queue = ollama_queue

        try:
            app.state.manual_analysis_svc = ManualAnalysisService(
                config, providers, paperless_client, vector_store=vector_store
            )
            logger.info("ManualAnalysisService initialized.")
        except Exception:
            logger.warning("Could not create ManualAnalysisService.", exc_info=True)

        # Start background indexing of existing processed documents
        if vector_store and paperless_client:
            await _heal_dim_mismatch(vector_store, embed_provider)
            asyncio.create_task(_background_index(paperless_client, vector_store, config, ollama_queue))
            app.state.embed_health_monitor_task = asyncio.create_task(
                _embed_health_monitor(app, ollama_queue)
            )

        # Initialise long-term memory store (matches the configured vector backend)
        try:
            app.state.memory_store = make_memory_store(config, embed_provider)
            logger.info(
                "Memory store initialised (backend: %s, embed_provider: %s).",
                config.vector_store_backend, ep_name,
            )
        except Exception:
            logger.warning("Could not initialise memory store.", exc_info=True)

    # Inbox poller — continuous; started only when automation is enabled and
    # toggled with it (see the settings-update handler).
    if config.automation_enabled:
        logger.info("Automation enabled — starting inbox monitor.")
        app.state.inbox_task = asyncio.create_task(
            _automation_loop(app, config.poll_interval_seconds)
        )

    # Scheduled batch analysis — cron loop honouring schedule_cron. Always
    # running; self-gates on automation_enabled + a valid cron, and re-reads
    # config each tick so settings changes apply without a restart.
    app.state.scheduler_task = asyncio.create_task(
        _cron_loop(
            "Scheduler",
            lambda: _settings_svc.config.schedule_cron if _settings_svc.config.automation_enabled else None,
            lambda: _run_scheduler_batch(app),
        )
    )

    # Scheduled grooming scan — cron loop honouring grooming_scan_cron. Always
    # running; self-gates on grooming_enabled + a valid cron.
    app.state.grooming_scan_task = asyncio.create_task(
        _cron_loop(
            "Grooming scan",
            lambda: _settings_svc.config.grooming_scan_cron if _settings_svc.config.grooming_enabled else None,
            lambda: _run_scheduled_grooming_scan(app),
        )
    )

    # Firefly re-match — cron loop honouring firefly_rematch_cron (bank bookings
    # often arrive days after the order upload). Self-gates on firefly_enabled.
    app.state.firefly_rematch_task = asyncio.create_task(
        _cron_loop(
            "Firefly re-match",
            lambda: _settings_svc.config.firefly_rematch_cron if _settings_svc.config.firefly_enabled else None,
            lambda: _firefly_router.scheduled_match(),
            get_tz=lambda: _settings_svc.config.firefly_timezone,
        )
    )

    # Firefly post-import automation — cron loop honouring firefly_automation_cron.
    app.state.firefly_merge_task = asyncio.create_task(
        _cron_loop(
            "Firefly automation",
            lambda: _settings_svc.config.firefly_automation_cron if _settings_svc.config.firefly_enabled else None,
            lambda: _firefly_router.scheduled_automation(),
            get_tz=lambda: _settings_svc.config.firefly_timezone,
        )
    )

    # Always run the session expiry loop — extracts memories then deletes expired sessions
    app.state.session_expiry_task = asyncio.create_task(_session_expiry_loop(app))

    # Audit log cleanup loop — runs daily, honours audit_retention_days setting
    app.state.audit_cleanup_task = asyncio.create_task(_audit_cleanup_loop())

    # Daily re-embed flush loop (no-op when embed_refresh_mode != "daily")
    app.state.daily_reembed_task = asyncio.create_task(_daily_reembed_loop(app))

    # Weekly content-drift reindex (no-op when content_drift_reindex_days <= 0)
    app.state.content_drift_task = asyncio.create_task(_content_drift_loop(app))

    yield

    # Shutdown: cancel automation tasks
    for task_name in ("inbox_task", "scheduler_task", "grooming_scan_task", "firefly_rematch_task", "firefly_merge_task", "session_expiry_task", "audit_cleanup_task", "embed_health_monitor_task", "daily_reembed_task", "content_drift_task"):
        task: asyncio.Task[Any] | None = getattr(app.state, task_name, None)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            logger.info("Cancelled %s.", task_name)

    # Stop the Ollama queue
    oq = getattr(app.state, "ollama_queue", None)
    if oq:
        oq.stop()

    logger.info("Paperless IQ shutting down")


app = FastAPI(
    title="Paperless IQ",
    description="AI-powered metadata suggestions for Paperless NGX",
    version=_get_app_version(),
    lifespan=lifespan,
)

# CORS — restrict to configured origins in production.
# Set CORS_ALLOWED_ORIGINS to a comma-separated list of origins
# (e.g. "https://piq.example.com") for production deployments.
# Defaults to "*" for local dev / first-run convenience.
_cors_origins_raw = os.environ.get("CORS_ALLOWED_ORIGINS", "*")
_cors_origins = [o.strip() for o in _cors_origins_raw.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=_cors_origins != ["*"],  # credentials + wildcard is invalid
    allow_methods=["*"],
    allow_headers=["*"],
)


_AUTH_EXEMPT_PATHS = {"/api/auth/login", "/api/auth/me", "/api/webhook/paperless"}


async def _check_can_access(username: str) -> bool:
    """Return True if *username* has at least can_access permission.

    NG admins bypass individual flags when sync_ng_admins is enabled.
    Called from middleware — uses a fresh session, not Depends.
    """
    config = _settings_svc.config
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(UserPermissionsORM).where(UserPermissionsORM.username == username)
        )
        perms = result.scalar_one_or_none()
        if perms is None:
            return False
        if perms.ng_admin and config.sync_ng_admins:
            return True
        return bool(perms.can_access)


# Permissions that belong to an optional module are only effective while the
# module is enabled: perm → (config flag, message when disabled).
_MODULE_PERMS: dict[str, tuple[str, str]] = {
    "can_groom": ("grooming_enabled", "Grooming is not enabled. Enable it in Settings → AI Provider."),
    "can_firefly": ("firefly_enabled", "The Firefly III module is not enabled. Enable it in Settings → Firefly III."),
}


def _module_disabled_detail(perm: str, config: Any) -> str:
    """Return the 403 message if *perm* belongs to a disabled module, else ''."""
    gate = _MODULE_PERMS.get(perm)
    if gate and not getattr(config, gate[0], False):
        return gate[1]
    return ""


def require_perm(*perms: str):
    """Return a FastAPI dependency that checks one or more permission flags.

    The user is granted access if ANY of the listed permissions is True,
    or if they are an NG admin with sync_ng_admins enabled.
    """
    async def _dep(
        request: Request,
        session: AsyncSession = Depends(get_session),
    ) -> None:
        if not _is_auth_required():
            return
        username = getattr(request.state, "user", None)
        if not username:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authenticated")
        result = await session.execute(
            select(UserPermissionsORM).where(UserPermissionsORM.username == username)
        )
        perms_row = result.scalar_one_or_none()
        config = _settings_svc.config
        if perms_row and perms_row.ng_admin and config.sync_ng_admins:
            # ng_admin bypass, but module permissions stay gated on their module switch
            if len(perms) == 1 and _module_disabled_detail(perms[0], config):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=_module_disabled_detail(perms[0], config),
                )
            return
        if perms_row and any(getattr(perms_row, p, False) for p in perms):
            for p in perms:
                if detail := _module_disabled_detail(p, config):
                    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
            return
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Requires permission: {' or '.join(perms)}",
        )
    return _dep


async def _upsert_user_permissions(username: str, is_ng_admin: bool) -> None:
    """Create or update the user_permissions row for *username* after login.

    When sync_ng_admins is enabled and the user is an NG admin, they are
    automatically granted all permissions.  Existing explicit grants are never
    downgraded — only ng_admin cache is refreshed for non-admin users.
    """
    config = _settings_svc.config
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(UserPermissionsORM).where(UserPermissionsORM.username == username)
        )
        perms = result.scalar_one_or_none()
        now = datetime.now(UTC)

        if perms is None:
            if is_ng_admin and config.sync_ng_admins:
                perms = UserPermissionsORM(
                    username=username, ng_admin=True,
                    can_access=True, can_view_queue=True, can_approve=True,
                    can_analyze=True, can_discover=True, can_settings=True,
                    updated_at=now,
                )
            else:
                perms = UserPermissionsORM(
                    username=username, ng_admin=is_ng_admin, updated_at=now
                )
            session.add(perms)
        else:
            perms.ng_admin = is_ng_admin
            perms.updated_at = now
            # Auto-upgrade when a user gains NG admin status and sync is on
            if is_ng_admin and config.sync_ng_admins and not perms.can_access:
                perms.can_access = True
                perms.can_view_queue = True
                perms.can_approve = True
                perms.can_analyze = True
                perms.can_discover = True
                perms.can_settings = True

        await session.commit()


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    """Authenticate and check base access for all /api/* routes."""
    path = request.url.path
    if path.startswith("/api/") and path not in _AUTH_EXEMPT_PATHS:
        try:
            await require_auth(request)
        except Exception:
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"detail": "Authentication required"},
                headers={"WWW-Authenticate": "Bearer"},
            )
        # After valid token: check can_access (only when auth is enforced)
        if _is_auth_required():
            username = getattr(request.state, "user", None)
            if username and not await _check_can_access(username):
                return JSONResponse(
                    status_code=status.HTTP_403_FORBIDDEN,
                    content={"detail": "Access to Paperless IQ has not been granted for your account. Contact an administrator."},
                )
    return await call_next(request)


@app.middleware("http")
async def rate_limit_middleware(request: Request, call_next):
    """Rate-limit requests to Paperless NGX proxy and document endpoints."""
    path = request.url.path
    if path.startswith("/api/paperless/") or path == "/api/documents":
        rate_limiter: RateLimiter | None = getattr(request.app.state, "rate_limiter", None)
        if rate_limiter is not None:
            client_ip = request.client.host if request.client else "unknown"
            allowed, retry_after = rate_limiter.check(client_ip)
            if not allowed:
                return JSONResponse(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    content={"detail": "Rate limit exceeded"},
                    headers={"Retry-After": str(retry_after)},
                )
    return await call_next(request)


# Optional feature modules (D-28): each ships an APIRouter package; main.py only includes it.
_firefly_router = _make_firefly_router(
    lambda: _settings_svc.config,
    require_perm,
    get_llm=lambda: _llm_provider(getattr(app.state, "providers", None), _settings_svc.config),
)
app.include_router(_firefly_router)


@app.get("/health", tags=["system"])
async def health_check() -> dict:
    """Basic health check endpoint."""
    return {"status": "ok", "service": "paperless-iq"}


# ---------------------------------------------------------------------------
# Auth endpoints
# ---------------------------------------------------------------------------

class LoginBody(BaseModel):
    username: str
    password: str


@app.post("/api/auth/login", tags=["auth"])
async def login(body: LoginBody, request: Request) -> dict:
    """Validate credentials against Paperless NGX and issue a session token.

    Returns ``{"token": "...", "user": "..."}`` on success.
    Returns HTTP 401 on invalid credentials.
    Returns HTTP 502 when Paperless NGX cannot be reached.
    Returns HTTP 429 when the per-IP login rate limit is exceeded.
    """
    client_ip = request.client.host if request.client else "unknown"
    if not check_login_rate_limit(client_ip):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many login attempts. Please wait a few minutes and try again.",
        )

    try:
        ok, _ng_token, is_ng_admin = await validate_paperless_credentials(body.username, body.password)
    except PaperlessUnreachableError as exc:
        # Don't disguise a network/config problem as a credential error.
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=(
                f"Cannot reach Paperless NGX at {exc.url}. Check that PAPERLESS_URL "
                "is correct and that Paperless is reachable from this container."
            ),
        )
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
        )

    await _upsert_user_permissions(body.username, is_ng_admin)

    token = create_session(body.username)
    return {"token": token, "user": body.username}


@app.post("/api/auth/logout", tags=["auth"])
async def logout(request: Request) -> dict:
    """Revoke the current session token."""
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        revoke_session(auth_header[7:])
    return {"detail": "Logged out"}


@app.get("/api/auth/me", tags=["auth"])
async def auth_me(request: Request) -> dict:
    """Return current auth state.

    Response shape: ``{"user": str | null, "auth_required": bool}``

    - ``auth_required`` is True when PAPERLESS_URL is configured.
    - ``user`` is the authenticated username, or null when not logged in / open mode.
    """
    auth_required = bool(os.environ.get("PAPERLESS_URL", "").strip())
    user: str | None = None
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        user = get_session_user(auth_header[7:])
    return {"user": user, "auth_required": auth_required}


# ---------------------------------------------------------------------------
# Approval Queue endpoints
# ---------------------------------------------------------------------------

class ApproveBody(BaseModel):
    edits: dict[str, Any] | None = None
    apply_content: bool = False


class BulkIdsBody(BaseModel):
    ids: list[UUID]


def _queue_service(session: Annotated[AsyncSession, Depends(get_session)]) -> ApprovalQueueService:
    return ApprovalQueueService(session)


def _audit_service(session: Annotated[AsyncSession, Depends(get_session)]) -> AuditLogService:
    return AuditLogService(session)


@app.post("/api/queue", tags=["queue"], response_model=MetadataSuggestion,
          dependencies=[Depends(require_perm("can_analyze"))])
async def enqueue_suggestion(
    suggestion: MetadataSuggestion,
    svc: Annotated[ApprovalQueueService, Depends(_queue_service)],
) -> MetadataSuggestion:
    """Enqueue a metadata suggestion for review."""
    return await svc.enqueue(suggestion)


@app.get("/api/queue", tags=["queue"],
         dependencies=[Depends(require_perm("can_view_queue", "can_approve"))])
async def list_queue(
    svc: Annotated[ApprovalQueueService, Depends(_queue_service)],
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> dict:
    """List queue entries, optionally filtered by status."""
    items, total = await svc.list(status=status, page=page, page_size=page_size)
    return {
        "items": [s.model_dump(mode="json") for s in items],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@app.post("/api/queue/{suggestion_id}/approve", tags=["queue"], response_model=MetadataSuggestion,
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
    vs = getattr(request.app.state, "vector_store", None)
    pc = getattr(request.app.state, "paperless_client", None)
    if vs and pc:
        async def _index_bg() -> None:
            try:
                content = await pc.get_document_ocr_text(result.document_id)
                if content:
                    meta = {
                        "title": result.title or "",
                        "tags": result.tags,
                        "correspondent": result.correspondent or "",
                        "document_type": result.document_type or "",
                        "custom_fields": result.custom_fields or {},
                    }
                    await schedule_reembed(result.document_id, content, meta, vs, source="approval")
            except Exception:
                logger.debug("Post-approve indexing failed for doc %d", result.document_id, exc_info=True)
        asyncio.create_task(_index_bg())

    return result


@app.post("/api/queue/{suggestion_id}/reject", tags=["queue"], response_model=MetadataSuggestion,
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


@app.post("/api/queue/bulk-approve", tags=["queue"],
          dependencies=[Depends(require_perm("can_approve"))])
async def bulk_approve(
    body: BulkIdsBody,
    request: Request,
    svc: Annotated[ApprovalQueueService, Depends(_queue_service)],
) -> dict:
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


@app.post("/api/queue/bulk-reject", tags=["queue"],
          dependencies=[Depends(require_perm("can_approve"))])
async def bulk_reject(
    body: BulkIdsBody,
    svc: Annotated[ApprovalQueueService, Depends(_queue_service)],
) -> dict:
    """Bulk-reject a list of suggestions."""
    try:
        results = await svc.bulk_reject(body.ids)
        return {"rejected": [s.model_dump(mode="json") for s in results]}
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@app.post("/api/queue/empty", tags=["queue"],
          dependencies=[Depends(require_perm("can_approve"))])
async def empty_queue(
    svc: Annotated[ApprovalQueueService, Depends(_queue_service)],
) -> dict:
    """Reject all pending suggestions (empty the queue).

    Clutter-clearing, not judgment: grooming dismissal memory is NOT written,
    so a later scan may re-suggest what was wiped here.
    """
    pending, _total = await svc.list(status="pending", page=1, page_size=10000)
    rejected = 0
    for s in pending:
        try:
            await svc.reject(s.id, record_dismissals=False)
            rejected += 1
        except ValueError:
            pass
    return {"rejected_count": rejected}


@app.get("/api/tracking/stats", tags=["queue"],
         dependencies=[Depends(require_perm("can_view_queue", "can_approve"))])
async def tracking_stats(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict:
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
    }


@app.post("/api/tracking/reset", tags=["queue"],
          dependencies=[Depends(require_perm("can_settings"))])
async def reset_tracking(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict:
    """Clear the document tracking table so all inbox documents are re-processed.

    Does NOT delete suggestions — only resets the 'seen' status so the
    inbox monitor will pick up documents again.
    """
    result = await session.execute(sa_delete(DocumentTrackingORM))
    await session.commit()
    cleared = result.rowcount
    logger.info("Reset document tracking: cleared %d entries.", cleared)
    return {"cleared": cleared}


@app.post("/api/tracking/reset-rejected", tags=["queue"],
          dependencies=[Depends(require_perm("can_settings"))])
async def reset_rejected(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict:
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
    deleted_suggestions = del_result.rowcount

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


class ReanalyzeBody(BaseModel):
    suggestion_id: UUID


@app.post("/api/queue/reanalyze", tags=["queue"],
          dependencies=[Depends(require_perm("can_analyze"))])
async def reanalyze_queue_item(
    body: ReanalyzeBody,
    request: Request,
    svc: Annotated[ApprovalQueueService, Depends(_queue_service)],
) -> dict:
    """Re-analyze a queued document: analyze fresh first, then reject old and enqueue new."""
    manual_svc: ManualAnalysisService | None = request.app.state.manual_analysis_svc
    if manual_svc is None:
        raise HTTPException(status_code=503, detail="Analysis service not configured.")

    # Get the old suggestion to find the document ID
    row = await svc._session.get(SuggestionORM, str(body.suggestion_id))
    if row is None:
        raise HTTPException(status_code=404, detail="Suggestion not found.")
    doc_id = row.document_id

    # Analyze fresh FIRST — if this fails, the old suggestion stays
    try:
        queue: OllamaQueue | None = getattr(request.app.state, "ollama_queue", None)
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
    # judgment — don't record grooming dismissals.
    try:
        await svc.reject(body.suggestion_id, record_dismissals=False)
    except ValueError:
        pass

    enqueued = await svc.enqueue(suggestion)
    return enqueued.model_dump(mode="json")


@app.post("/api/queue/reanalyze-all", tags=["queue"],
          dependencies=[Depends(require_perm("can_analyze"))])
async def reanalyze_all_queue(
    request: Request,
    svc: Annotated[ApprovalQueueService, Depends(_queue_service)],
) -> dict:
    """Re-analyze all pending queue items in the background.

    Each item is re-analyzed individually: the old suggestion is only
    rejected after the new analysis succeeds.
    """
    manual_svc: ManualAnalysisService | None = request.app.state.manual_analysis_svc
    if manual_svc is None:
        raise HTTPException(status_code=503, detail="Analysis service not configured.")

    pending, _ = await svc.list(status="pending", page=1, page_size=10000)
    items = [(s.id, s.document_id) for s in pending]

    oq: OllamaQueue | None = getattr(request.app.state, "ollama_queue", None)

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
                    q = ApprovalQueueService(session)
                    # Reject old only after successful analysis — a swap, not
                    # a judgment: don't record grooming dismissals.
                    try:
                        await q.reject(old_id, record_dismissals=False)
                    except ValueError:
                        pass
                    await q.enqueue(suggestion)
                    logger.info("Re-analyzed doc %d successfully.", doc_id)
            except Exception:
                logger.exception("Re-analysis failed for doc %d (original kept)", doc_id)

    asyncio.create_task(_reanalyze_bg())
    return {"detail": f"Re-analyzing {len(items)} documents in background."}


@app.get("/api/documents/{document_id}/tags", tags=["documents"])
async def get_document_existing_tags(document_id: int, request: Request) -> list[str]:
    """Fetch the existing tag names for a document from Paperless NGX."""
    pc = getattr(request.app.state, "paperless_client", None)
    if not pc:
        raise HTTPException(status_code=503, detail="Paperless NGX not configured.")
    try:
        async with httpx.AsyncClient(headers=pc._headers, timeout=15) as client:
            resp = await client.get(f"{pc._base_url}/api/documents/{document_id}/")
            resp.raise_for_status()
            doc = resp.json()
            tag_ids = doc.get("tags", [])
            if not tag_ids:
                return []
            # Resolve IDs to names
            tag_names: list[str] = []
            all_tags = (await client.get(f"{pc._base_url}/api/tags/?page_size=1000")).json().get("results", [])
            id_to_name = {t["id"]: t["name"] for t in all_tags}
            for tid in tag_ids:
                name = id_to_name.get(tid)
                if name:
                    tag_names.append(name)
            return tag_names
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/documents/{document_id}/preview", tags=["documents"])
async def proxy_document_preview(document_id: int, request: Request) -> Response:
    """Proxy the document preview (PDF/image) from Paperless NGX.

    The frontend fetches this with an Authorization header, creates a Blob URL,
    and embeds it in an iframe — avoiding any direct cross-origin auth issues.
    """
    pc = getattr(request.app.state, "paperless_client", None)
    if not pc:
        raise HTTPException(status_code=503, detail="Paperless NGX not configured.")
    try:
        async with httpx.AsyncClient(headers=pc._headers, timeout=60) as client:
            resp = await client.get(f"{pc._base_url}/api/documents/{document_id}/preview/")
            resp.raise_for_status()
            content_type = resp.headers.get("content-type", "application/octet-stream")
            return Response(
                content=resp.content,
                media_type=content_type,
                headers={"Content-Disposition": "inline"},
            )
    except httpx.HTTPStatusError as exc:
        raise HTTPException(status_code=exc.response.status_code, detail="Could not fetch preview from Paperless NGX.")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


# ---------------------------------------------------------------------------
# Audit Log endpoints
# ---------------------------------------------------------------------------


@app.get("/api/audit", tags=["audit"])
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
) -> dict:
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


@app.get("/api/audit/export", tags=["audit"],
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


# ---------------------------------------------------------------------------
# Semantic Search endpoint
# ---------------------------------------------------------------------------


@app.get("/api/search", tags=["search"],
         dependencies=[Depends(require_perm("can_discover"))])
async def semantic_search(
    request: Request,
    q: str = Query(..., min_length=1, description="Natural language query"),
    top_n: int = Query(default=5, ge=1, le=50),
) -> dict:
    """Search the document archive using semantic similarity."""
    vs = getattr(request.app.state, "vector_store", None)
    if vs is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Vector store not configured. Enable smart entity selection in settings.",
        )
    try:
        results = await vs.query(q, top_n)
        return {
            "results": [r.model_dump(mode="json") for r in results],
            "query": q,
            "top_n": top_n,
        }
    except Exception as exc:
        logger.exception("Semantic search failed")
        raise HTTPException(status_code=500, detail=f"Search failed: {exc}")


# How many recent turns to keep verbatim before compressing older ones.
_DISCOVER_VERBATIM_WINDOW = 8

_DISCOVERY_DEFAULT_SYSTEM_PROMPT = (
    "You are an expert document analyst helping a user research their personal document archive. "
    "Answer questions using ONLY the provided document excerpts — do not use outside knowledge.\n\n"
    "Formatting rules:\n"
    "- Use **bold** for key names, amounts, dates, and important terms\n"
    "- Use bullet lists when enumerating multiple items or conditions\n"
    "- Use > blockquote for direct quotes from documents\n"
    "- Cite sources inline with bracketed numbers, e.g. [1], [2][3]\n"
    "- For contracts: identify parties, obligations, dates, amounts, termination clauses, and conditions\n"
    "- If documents partially answer the question, say what IS found and what is missing\n"
    "- If nothing relevant is found, say so directly"
)


async def _extract_memories_from_session(session, provider, memory_store, config) -> int:
    """Extract memorable facts from a conversation session and persist them.

    Called from two paths: explicit session close (DELETE /api/discover/sessions/{id})
    and the periodic _session_expiry_loop (sessions older than 24 hours).
    Returns the number of memories created or updated.
    """
    if not getattr(config, "memory_enabled", True):
        return 0
    if memory_store is None:
        return 0

    # Build the full conversation text (summary + verbatim turns)
    parts: list[str] = []
    if getattr(session, "summary", None):
        parts.append(f"[Earlier summary]: {session.summary}")
    for t in (session.turns or []):
        role = "User" if t.get("role") == "user" else "Assistant"
        parts.append(f"{role}: {t.get('content', '')[:600]}")

    if not parts:
        return 0

    # Build language instruction — mirror analyzer.py pattern
    lang = (getattr(config, "target_language", None) or "").strip()
    lang_instruction = (
        f"Write every fact in {lang}.\n"
        if lang
        else ""
    )

    extraction_prompt = (
        "Analyze this conversation and extract memorable facts about the user's document archive.\n"
        "Output ONLY concrete, specific facts useful for future conversations — one per line.\n"
        "Rules for each fact:\n"
        "- Keep it atomic and under 150 characters.\n"
        "- Include the source document title or type in parentheses when it is clear from the\n"
        "  conversation (e.g. \"(Telekom invoice)\", \"(Allianz policy letter)\").\n"
        "- Include key identifiers: contract numbers, dates, amounts, parties.\n"
        "- Skip questions, greetings, navigational turns, and vague statements.\n"
        + lang_instruction +
        "If no memorable facts were established, output exactly: NONE\n\n"
        "Good examples:\n"
        "- Mobile contract ends 2025-08, 24 months, €30/month (Telekom invoice)\n"
        "- Home insurance policy #AH-123456, renews annually in March (Allianz letter)\n"
        "- Landlord is Meyer Immobilien GmbH (rental contract)\n"
        "- Net salary €3 420/month as of 2024-01 (pay slip Jan 2024)\n\n"
        f"Conversation:\n{chr(10).join(parts)}\n\nFacts:"
    )

    try:
        raw = (await provider.complete(extraction_prompt, 400)).strip()
    except Exception:
        logger.warning("Memory extraction: LLM call failed", exc_info=True)
        return 0

    if not raw or raw.upper().startswith("NONE"):
        return 0

    facts = [
        line.strip().lstrip("-•*·▸→").strip()
        for line in raw.splitlines()
        if len(line.strip().lstrip("-•*·▸→").strip()) > 5
    ]
    if not facts:
        return 0

    count = 0
    async with AsyncSessionLocal() as db:
        for fact in facts:
            try:
                existing_id = await memory_store.find_similar(fact)
                if existing_id:
                    await db.execute(
                        sa_update(UserMemoryORM)
                        .where(UserMemoryORM.id == existing_id)
                        .values(text=fact, updated_at=datetime.now(UTC))
                    )
                    await db.commit()
                    await memory_store.upsert(existing_id, fact)
                else:
                    mem = UserMemoryORM(
                        text=fact,
                        source_session_id=getattr(session, "id", None),
                        embedding_stored=True,
                    )
                    db.add(mem)
                    await db.commit()
                    await db.refresh(mem)
                    await memory_store.upsert(mem.id, fact)
                count += 1
            except Exception:
                logger.warning("Memory extraction: failed to store fact %r", fact, exc_info=True)

    logger.info("Memory extraction: %d fact(s) from session %s", count, getattr(session, "id", "?"))
    return count


class DiscoverBody(BaseModel):
    question: str
    top_n: int = 5
    # Session-based memory (Phase 2).  When provided the backend loads history
    # from the DB and persists the new turn automatically.
    session_id: str | None = None
    # Inline history fallback (Phase 1).  Used when session_id is absent.
    # Capped server-side to the last 8 entries (4 Q&A pairs).
    history: list[dict[str, str]] = []


# ---------------------------------------------------------------------------
# Discovery session management
# ---------------------------------------------------------------------------

@app.delete("/api/discover/sessions/{session_id}", tags=["search"],
            dependencies=[Depends(require_perm("can_discover"))])
async def delete_discover_session(session_id: str, request: Request) -> dict:
    """Close a Discovery session: extract long-term memories, then delete."""
    config = _settings_svc.config
    providers = getattr(request.app.state, "providers", None)
    memory_store = getattr(request.app.state, "memory_store", None)

    async with AsyncSessionLocal() as db:
        session = await db.get(ConversationSessionORM, session_id)
        if session and providers and memory_store:
            provider = _llm_provider(providers, config)
            if provider:
                try:
                    await _extract_memories_from_session(session, provider, memory_store, config)
                except Exception:
                    logger.warning("Session close: memory extraction failed", exc_info=True)

        await db.execute(
            sa_delete(ConversationSessionORM).where(ConversationSessionORM.id == session_id)
        )
        await db.commit()

    return {"deleted": session_id}


# ---------------------------------------------------------------------------
# Long-term memory management
# ---------------------------------------------------------------------------

class MemoryUpdateBody(BaseModel):
    text: str


@app.get("/api/memories", tags=["memory"],
         dependencies=[Depends(require_perm("can_discover"))])
async def list_memories(
    db: Annotated[AsyncSession, Depends(get_session)],
) -> list[dict]:
    """Return all stored long-term memory facts, newest first."""
    rows = await db.execute(select(UserMemoryORM).order_by(UserMemoryORM.created_at.desc()))
    return [
        {
            "id": m.id,
            "text": m.text,
            "created_at": m.created_at.isoformat(),
            "updated_at": m.updated_at.isoformat(),
            "source_session_id": m.source_session_id,
        }
        for m in rows.scalars()
    ]


@app.put("/api/memories/{memory_id}", tags=["memory"],
         dependencies=[Depends(require_perm("can_discover"))])
async def update_memory(
    memory_id: str,
    body: MemoryUpdateBody,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> dict:
    """Edit the text of a memory and re-embed it."""
    memory_store = getattr(request.app.state, "memory_store", None)
    mem = await db.get(UserMemoryORM, memory_id)
    if mem is None:
        raise HTTPException(status_code=404, detail="Memory not found.")
    await db.execute(
        sa_update(UserMemoryORM)
        .where(UserMemoryORM.id == memory_id)
        .values(text=body.text.strip(), updated_at=datetime.now(UTC))
    )
    await db.commit()
    if memory_store:
        try:
            await memory_store.upsert(memory_id, body.text.strip())
        except Exception:
            logger.warning("Failed to re-embed memory %s", memory_id, exc_info=True)
    return {"id": memory_id, "text": body.text.strip()}


@app.delete("/api/memories/{memory_id}", tags=["memory"],
            dependencies=[Depends(require_perm("can_discover"))])
async def delete_memory(
    memory_id: str,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> dict:
    """Delete a single memory from both the DB and the vector store."""
    memory_store = getattr(request.app.state, "memory_store", None)
    await db.execute(sa_delete(UserMemoryORM).where(UserMemoryORM.id == memory_id))
    await db.commit()
    if memory_store:
        try:
            await memory_store.delete(memory_id)
        except Exception:
            logger.warning("Failed to delete memory %s from vector store", memory_id, exc_info=True)
    return {"deleted": memory_id}


@app.delete("/api/memories", tags=["memory"],
            dependencies=[Depends(require_perm("can_discover"))])
async def clear_all_memories(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> dict:
    """Delete every long-term memory from both the DB and the vector store."""
    memory_store = getattr(request.app.state, "memory_store", None)
    await db.execute(sa_delete(UserMemoryORM))
    await db.commit()
    if memory_store:
        try:
            await memory_store.delete_all()
        except Exception:
            logger.warning("Failed to clear memory vector store", exc_info=True)
    return {"cleared": True}


# ---------------------------------------------------------------------------
# Document discovery (RAG)
# ---------------------------------------------------------------------------

@app.post("/api/discover", tags=["search"],
          dependencies=[Depends(require_perm("can_discover"))])
async def discover(body: DiscoverBody, request: Request) -> dict:
    """RAG-powered document discovery: find relevant docs and answer the question.

    1. Embeds the question and finds similar documents via vector store
    2. Builds a context from the top-N document passages
    3. Sends the question + context to the LLM for a grounded answer with quotes
    """
    # An empty/whitespace question would be sent to the embedder as empty text,
    # which some backends (e.g. Bedrock Titan/Cohere) reject with an opaque
    # "Malformed request" ValidationException. Reject it up front instead.
    if not body.question or not body.question.strip():
        raise HTTPException(status_code=400, detail="Question must not be empty.")

    vs = getattr(request.app.state, "vector_store", None)
    if vs is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Vector store not available.",
        )
    providers = getattr(request.app.state, "providers", None)
    if not providers:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="LLM provider not configured.",
        )

    config = _settings_svc.config
    provider = _llm_provider(providers, config)
    if provider is None:
        raise HTTPException(status_code=503, detail="LLM provider not available.")

    # ── Retrieve relevant long-term memories ────────────────────────────────
    memory_store = getattr(request.app.state, "memory_store", None)
    injected_memories: list[str] = []
    if memory_store and getattr(config, "memory_enabled", True):
        try:
            mem_pairs = await memory_store.query(body.question, top_n=5)
            relevant_ids = [mid for mid, score in mem_pairs if score > 0.50]
            if relevant_ids:
                async with AsyncSessionLocal() as db:
                    rows = await db.execute(
                        select(UserMemoryORM).where(UserMemoryORM.id.in_(relevant_ids))
                    )
                    injected_memories = [row.text for row in rows.scalars()]
        except Exception:
            logger.warning("Discovery: memory retrieval failed", exc_info=True)

    # ── Load session (Phase 2) or fall back to inline history (Phase 1) ──────
    session_id: str | None = body.session_id
    stored_turns: list[dict[str, str]] = []
    stored_summary: str | None = None

    if session_id:
        async with AsyncSessionLocal() as db:
            sess_row = await db.get(ConversationSessionORM, session_id)
            if sess_row:
                stored_turns = sess_row.turns or []
                stored_summary = sess_row.summary
            # else: unknown session ID — treat as a fresh session with that ID

        history = stored_turns
    else:
        # Phase 1 fallback: inline history from request body
        history = [
            h for h in body.history[-_DISCOVER_VERBATIM_WINDOW:]
            if h.get("role") in ("user", "assistant") and h.get("content", "").strip()
        ]

    # ── Search: raw question first, reformulate only as a no-results fallback ──
    # Reformulation (which requires an LLM call) is deferred: we only spend it
    # when the raw question returns nothing AND there is conversation history that
    # suggests this is a follow-up ("when does it expire?"). If the raw search
    # already finds relevant chunks, no LLM call is needed before the answer.
    search_question = body.question
    context_for_rewrite = history or stored_turns
    _MIN_SCORE = float(getattr(config, "search_min_score", 0.0))

    async def _search(q: str) -> list[dict]:
        try:
            raw = await vs.query_chunks(q, body.top_n * 4)
        except Exception as exc:
            exc_str = str(exc)
            if "dimension" in exc_str.lower() and (
                "expected" in exc_str.lower() or "got" in exc_str.lower()
            ):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Vector dimension mismatch: the embedding model was changed after "
                        "the index was built. Go to Settings → Processing and click "
                        "'Re-index Vector Store' to rebuild with the new model."
                    ),
                )
            raise HTTPException(status_code=500, detail=f"Vector search failed: {exc}")
        return [c for c in raw if c["score"] >= _MIN_SCORE]

    chunks = await _search(search_question)

    # No results on the raw question — try reformulation if we have history.
    if not chunks and context_for_rewrite:
        try:
            parts: list[str] = []
            if stored_summary:
                parts.append(f"[Earlier context]: {stored_summary}")
            parts.extend(
                f"{'User' if h['role'] == 'user' else 'Assistant'}: {h['content'][:400]}"
                for h in context_for_rewrite[-6:]
            )
            rewrite_prompt = (
                "Rewrite the latest user question as a self-contained search query "
                "for a document archive. Output ONLY the search query, nothing else.\n\n"
                f"Conversation:\n{chr(10).join(parts)}\n\n"
                f"Latest question: {body.question}\n\n"
                "Search query:"
            )
            _rewrite_timeout = getattr(config, "llm_timeout_seconds", 120) or None
            reformulated = (
                await asyncio.wait_for(
                    provider.complete(rewrite_prompt, 60), timeout=_rewrite_timeout
                )
            ).strip().strip('*"`#_ \t\n').strip("'")
            if reformulated and len(reformulated) <= 300:
                search_question = reformulated
                logger.info("Discovery: reformulated %r → %r (no raw results)", body.question, reformulated)
                chunks = await _search(search_question)
        except HTTPException:
            raise
        except Exception:
            logger.warning("Discovery: query reformulation failed", exc_info=True)

    logger.info("Discovery: %d chunks after score filter %.2f", len(chunks), _MIN_SCORE)
    for c in chunks[:body.top_n]:
        logger.info("  chunk: doc_id=%s score=%.3f title=%r", c.get("document_id"), c.get("score", 0), c.get("title", ""))

    if not chunks:
        lang = (config.target_language or "").strip()
        no_results_msg = (
            "Keine relevanten Dokumente für Ihre Frage gefunden." if lang.startswith("de")
            else "No relevant documents found for your question."
        )
        return {
            "answer": no_results_msg,
            "sources": [],
            "question": body.question,
            "session_id": session_id,
        }

    # Determine the public base URL for browser-facing deeplinks.
    # PAPERLESS_URL is the internal Docker network address; paperless_public_url is what
    # the user's browser can actually reach.
    internal_base = os.getenv("PAPERLESS_URL", "").rstrip("/")
    public_base = (config.paperless_public_url or "").rstrip("/")

    def _public_deeplink(url: str) -> str:
        """Rewrite an internal deeplink to use the public base URL."""
        if public_base and internal_base and url.startswith(internal_base):
            return public_base + url[len(internal_base):]
        return url

    # Build numbered context from the best chunks (may include multiple from same doc).
    # seen_doc_ids tracks insertion order — citation [N] always refers to seen_doc_ids[N-1].
    context_parts: list[str] = []
    seen_doc_ids: list[int] = []
    # Best chunk per document (for snippet and score in the sources panel)
    best_chunk_per_doc: dict[int, dict] = {}
    for chunk in chunks[:body.top_n * 2]:
        doc_id = chunk["document_id"]
        passage = chunk["passage"] or ""
        if not passage:
            continue
        if doc_id not in seen_doc_ids:
            seen_doc_ids.append(doc_id)
        # Keep the highest-scoring chunk per doc for the sources panel
        if doc_id not in best_chunk_per_doc or chunk["score"] > best_chunk_per_doc[doc_id]["score"]:
            best_chunk_per_doc[doc_id] = chunk
        cite_n = seen_doc_ids.index(doc_id) + 1
        context_parts.append(f"[{cite_n}] {chunk['title']} (ID {doc_id})\n{passage}")

    # Build source list in citation order so [1] → sources[0], [2] → sources[1], etc.
    # This guarantees the panel always has exactly as many entries as the highest citation number.
    sources: list[dict] = []
    for doc_id in seen_doc_ids:
        info = best_chunk_per_doc[doc_id]
        sources.append({
            "document_id": doc_id,
            "title": info.get("title", ""),
            "score": round(info.get("score", 0.0), 3),
            "deeplink_url": _public_deeplink(info.get("deeplink_url", "")),
            "snippet": (info.get("passage", ""))[:1500],
        })

    context = "\n\n".join(context_parts)
    lang = (config.target_language or "").strip()
    lang_rule = (
        f"- Always write your answer in {lang}.\n"
        if lang
        else "- Respond in the same language the user used for their question.\n"
    )

    # ── Build multi-turn messages ────────────────────────────────────────────
    # System message holds the persistent instructions + any rolling summary of
    # turns that were compressed away in earlier rounds.
    prompt_body = (config.discovery_system_prompt or "").strip() or _DISCOVERY_DEFAULT_SYSTEM_PROMPT
    system_content = lang_rule + prompt_body
    if injected_memories:
        system_content += (
            "\n\nWhat I already know about your documents (from past conversations):\n"
            + "\n".join(f"- {m}" for m in injected_memories)
        )
    if stored_summary:
        system_content += (
            "\n\nContext from earlier in this conversation "
            "(summary of prior exchanges):\n" + stored_summary
        )

    # Current user message: fresh document context + the actual question
    current_user_msg = f"Documents:\n{context}\n\nQuestion: {body.question}"

    llm_messages: list[dict[str, str]] = [{"role": "system", "content": system_content}]
    llm_messages.extend(history)
    llm_messages.append({"role": "user", "content": current_user_msg})

    try:
        _llm_timeout = getattr(config, "llm_timeout_seconds", 120) or None
        answer = await asyncio.wait_for(provider.chat(llm_messages, 2048), timeout=_llm_timeout)
    except TimeoutError:
        raise HTTPException(
            status_code=504,
            detail=(
                f"LLM did not respond within {getattr(config, 'llm_timeout_seconds', 120)}s. "
                "The model may be loading or the response is very long. "
                "Increase 'LLM Timeout' in Settings → AI Provider, or try a smaller model."
            ),
        )
    except Exception as exc:
        logger.exception("Discovery LLM call failed")
        raise HTTPException(status_code=500, detail=f"LLM call failed: {exc}")

    # ── Persist session ──────────────────────────────────────────────────────
    # Auto-create a session ID on the first turn so memory extraction works
    # even when the frontend didn't explicitly create a session upfront.
    if session_id is None:
        session_id = str(uuid4())

    if session_id is not None:
        new_turns: list[dict[str, str]] = [
            *stored_turns,
            {"role": "user", "content": body.question},
            {"role": "assistant", "content": answer},
        ]
        new_summary = stored_summary

        # When the verbatim window overflows, compress the oldest turns.
        if len(new_turns) > _DISCOVER_VERBATIM_WINDOW:
            to_compress = new_turns[:-_DISCOVER_VERBATIM_WINDOW]
            new_turns   = new_turns[-_DISCOVER_VERBATIM_WINDOW:]
            try:
                compress_parts: list[str] = []
                if stored_summary:
                    compress_parts.append(f"[Prior summary]: {stored_summary}")
                compress_parts.append("\n".join(
                    f"{'User' if t['role'] == 'user' else 'Assistant'}: {t['content'][:500]}"
                    for t in to_compress
                ))
                summarize_prompt = (
                    "Summarize this conversation excerpt in 4-6 concise sentences. "
                    "Focus on what was asked, which documents were referenced, and any "
                    "key facts established (names, dates, amounts, contract terms). "
                    "Output ONLY the summary.\n\n"
                    + "\n\n".join(compress_parts)
                    + "\n\nSummary:"
                )
                new_summary = (await provider.complete(summarize_prompt, 300)).strip() or stored_summary
                logger.info("Discovery: compressed %d turns into summary", len(to_compress))
            except Exception:
                logger.warning("Discovery: summarisation failed, keeping old summary", exc_info=True)
                new_summary = stored_summary

        try:
            async with AsyncSessionLocal() as db:
                existing = await db.get(ConversationSessionORM, session_id)
                if existing:
                    await db.execute(
                        sa_update(ConversationSessionORM)
                        .where(ConversationSessionORM.id == session_id)
                        .values(
                            turns=new_turns,
                            summary=new_summary,
                            updated_at=datetime.now(UTC),
                        )
                    )
                else:
                    db.add(ConversationSessionORM(
                        id=session_id,
                        turns=new_turns,
                        summary=new_summary,
                    ))
                await db.commit()
        except Exception:
            logger.warning("Discovery: failed to persist session %s", session_id, exc_info=True)

    return {
        "answer": answer,
        "sources": sources,
        "question": body.question,
        "session_id": session_id,
    }


# ---------------------------------------------------------------------------
# Manual Analysis endpoints
# ---------------------------------------------------------------------------


class AnalyzeBody(BaseModel):
    document_id: int
    provider: str | None = None
    model: str | None = None


@app.post("/api/analyze", tags=["analyze"],
          dependencies=[Depends(require_perm("can_analyze"))])
async def manual_analyze(body: AnalyzeBody, request: Request) -> dict:
    """Trigger manual analysis for a single document with optional overrides.

    Overrides apply to this run only and do not change global settings.
    """
    svc: ManualAnalysisService | None = request.app.state.manual_analysis_svc
    if svc is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Analysis service not configured. Configure an LLM provider in settings.",
        )
    try:
        queue: OllamaQueue | None = getattr(request.app.state, "ollama_queue", None)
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
            queue_svc = ApprovalQueueService(session)
            enqueued = await queue_svc.enqueue(suggestion)
            suggestion = enqueued  # use the enqueued version (has DB-assigned fields)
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
    asyncio.create_task(_audit_analyze())

    return suggestion.model_dump(mode="json")


# ---------------------------------------------------------------------------
# Vision analysis endpoints
# ---------------------------------------------------------------------------

class VisionAnalyzeBody(BaseModel):
    document_id: int
    include_content: bool = False
    max_pages: int | None = None


@app.post("/api/analyze/vision", tags=["analyze"],
          dependencies=[Depends(require_perm("can_analyze"))])
async def vision_analyze(body: VisionAnalyzeBody, request: Request) -> dict:
    """Analyze a document by rendering its pages as images and sending them to the LLM.

    When ``include_content`` is True, the LLM also extracts the full text and
    returns it in ``extracted_content`` alongside the original OCR text for
    the diff modal.
    """
    svc: ManualAnalysisService | None = request.app.state.manual_analysis_svc
    if svc is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Analysis service not configured. Configure an LLM provider in settings.",
        )

    pc = getattr(request.app.state, "paperless_client", None)
    if not pc:
        raise HTTPException(status_code=503, detail="Paperless NGX not configured.")

    try:
        queue: OllamaQueue | None = getattr(request.app.state, "ollama_queue", None)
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
            queue_svc = ApprovalQueueService(session)
            enqueued = await queue_svc.enqueue(result.suggestion)
            result = VisionAnalysisResult(
                suggestion=enqueued,
                extracted_content=result.extracted_content,
                original_ocr_content=result.original_ocr_content,
                page_count=result.page_count,
            )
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


@app.get("/api/documents/{document_id}/page-count", tags=["documents"],
         dependencies=[Depends(require_perm("can_analyze"))])
async def get_document_page_count(document_id: int, request: Request) -> dict:
    """Return the number of pages in a document without rendering it."""
    pc = getattr(request.app.state, "paperless_client", None)
    if not pc:
        raise HTTPException(status_code=503, detail="Paperless NGX not configured.")
    try:
        pdf_bytes = await pc.get_document_bytes(document_id)
        return {"page_count": get_page_count(pdf_bytes)}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


class UpdateContentBody(BaseModel):
    content: str


@app.patch("/api/documents/{document_id}/content", tags=["documents"],
           dependencies=[Depends(require_perm("can_analyze"))])
async def update_document_content(
    document_id: int, body: UpdateContentBody, request: Request
) -> dict:
    """Update the content (OCR text) field of a document in Paperless NGX."""
    pc = getattr(request.app.state, "paperless_client", None)
    if not pc:
        raise HTTPException(status_code=503, detail="Paperless NGX not configured.")
    try:
        async with httpx.AsyncClient(headers=pc._headers, timeout=30) as client:
            resp = await client.patch(
                f"{pc._base_url}/api/documents/{document_id}/",
                json={"content": body.content},
            )
            resp.raise_for_status()
        return {"ok": True}
    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            status_code=exc.response.status_code,
            detail="Failed to update document content in Paperless NGX.",
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/ollama/vision-support", tags=["analyze"],
         dependencies=[Depends(require_perm("can_analyze"))])
async def ollama_vision_support(request: Request) -> dict:
    """Return whether the configured Ollama model supports vision."""
    from backend.providers.ollama_provider import OllamaProvider
    providers: dict = getattr(request.app.state, "providers", {})
    provider = providers.get("ollama")
    if not isinstance(provider, OllamaProvider):
        return {"supported": None, "reason": "Ollama not configured"}
    try:
        supported = await provider.supports_vision()
        return {"supported": supported}
    except Exception:
        return {"supported": None, "reason": "Could not check model capabilities"}


@app.get("/api/documents", tags=["documents"])
async def list_documents(
    request: Request,
    tag_ids: list[int] = Query(default=[], description="Filter by one or more tag IDs"),
    correspondent_ids: list[int] = Query(default=[], description="Filter by one or more correspondent IDs"),
    document_type_ids: list[int] = Query(default=[], description="Filter by one or more document type IDs"),
    query: str | None = Query(default=None, alias="query", description="Full-text search"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
) -> dict:
    """List/search documents from Paperless NGX."""
    paperless_url = os.getenv("PAPERLESS_URL", "")
    paperless_token = os.getenv("PAPERLESS_TOKEN", "")
    if not paperless_url or not paperless_token:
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
    async with httpx.AsyncClient(headers={"Authorization": f"Token {paperless_token}"}, timeout=30) as client:
        resp = await client.get(f"{paperless_url.rstrip('/')}/api/documents/", params=params)
        if resp.status_code != 200:
            raise HTTPException(status_code=resp.status_code, detail="Paperless NGX request failed")
        data = resp.json()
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
) -> list[dict]:
    """Fetch all entities of a given type from Paperless NGX with pagination.

    ``extra_fields`` names additional JSON keys to include alongside ``id``
    and ``name`` (e.g. ``["data_type"]`` for custom fields).
    """
    paperless_url = os.getenv("PAPERLESS_URL", "")
    paperless_token = os.getenv("PAPERLESS_TOKEN", "")
    if not paperless_url or not paperless_token:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Paperless NGX not configured. Set PAPERLESS_URL and PAPERLESS_TOKEN.",
        )
    items: list[dict] = []
    url: str | None = f"{paperless_url.rstrip('/')}/api/{entity}/?page_size=100"
    async with httpx.AsyncClient(
        headers={"Authorization": f"Token {paperless_token}"}, timeout=30
    ) as client:
        while url:
            resp = await client.get(url)
            if resp.status_code != 200:
                raise HTTPException(
                    status_code=resp.status_code,
                    detail=f"Paperless NGX {entity} request failed",
                )
            data = resp.json()
            for item in data.get("results", []):
                entry: dict = {"id": item["id"], "name": item.get("name", "")}
                for field in (extra_fields or []):
                    entry[field] = item.get(field, "")
                items.append(entry)
            url = next_page_url(url, data)
    return items


@app.get("/api/paperless/tags", tags=["paperless"])
async def list_tags() -> list[dict]:
    """List all tags from Paperless NGX."""
    return await _paperless_list("tags")


@app.get("/api/paperless/correspondents", tags=["paperless"])
async def list_correspondents() -> list[dict]:
    """List all correspondents from Paperless NGX."""
    return await _paperless_list("correspondents")


@app.get("/api/paperless/document_types", tags=["paperless"])
async def list_document_types() -> list[dict]:
    """List all document types from Paperless NGX."""
    return await _paperless_list("document_types")


@app.get("/api/paperless/custom_fields", tags=["paperless"])
async def list_custom_fields() -> list[dict]:
    """List all custom fields from Paperless NGX."""
    return await _paperless_list("custom_fields", extra_fields=["data_type", "extra_data"])


@app.get("/api/paperless/storage_paths", tags=["paperless"])
async def list_storage_paths() -> list[dict]:
    """List all storage paths from Paperless NGX."""
    return await _paperless_list("storage_paths")


@app.get("/api/paperless/test", tags=["paperless"])
async def test_paperless_connection() -> JSONResponse:
    """Test connectivity to the configured Paperless NGX instance."""
    paperless_url = os.getenv("PAPERLESS_URL", "")
    paperless_token = os.getenv("PAPERLESS_TOKEN", "")
    if not paperless_url or not paperless_token:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "error", "detail": "Paperless NGX not configured. Set PAPERLESS_URL and PAPERLESS_TOKEN."},
        )

    try:
        async with httpx.AsyncClient(
            headers={"Authorization": f"Token {paperless_token}"},
            timeout=15,
            follow_redirects=True,
        ) as client:
            resp = await client.get(f"{paperless_url.rstrip('/')}/api/")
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


# ---------------------------------------------------------------------------
# Settings endpoints
# ---------------------------------------------------------------------------


@app.get("/api/settings", tags=["settings"],
         dependencies=[Depends(require_perm("can_settings"))])
async def get_settings() -> dict:
    """Return current settings with credentials masked."""
    return _settings_svc.get_masked()


@app.put("/api/settings", tags=["settings"],
         dependencies=[Depends(require_perm("can_settings"))])
async def update_settings(request: Request, body: dict[str, Any] = Body(...)) -> dict:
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
    # Resolved while rebuilding the store below; surfaced to the UI at the end.
    # reindex_reason_code is a stable key the frontend maps to a localized string;
    # reindex_reason carries the English fallback (and dynamic migration messages).
    reindex_required = False
    reindex_reason = ""
    reindex_reason_code = ""

    # Re-build LLM providers with the updated config
    try:
        providers = build_providers(new_config, secret_key)
        request.app.state.providers = providers
        logger.info("Providers re-built after settings update: %s", list(providers.keys()))

        # Re-create ManualAnalysisService if Paperless client is available
        paperless_client: PaperlessNGXClient | None = getattr(
            request.app.state, "paperless_client", None
        )
        if paperless_client is not None:
            old_vs = getattr(request.app.state, "vector_store", None)
            old_mem = getattr(request.app.state, "memory_store", None)
            vs = old_vs
            # Rebuild the vector + memory stores so EVERY setting takes effect
            # live: backend choice, search tuning, reranker, and embed provider.
            try:
                new_embed = _resolve_embed_provider(new_config, providers)
                if new_embed is not None:
                    new_ep_name = getattr(new_config, "embed_provider", "ollama")
                    new_concurrency = getattr(new_config, "embed_concurrency", 1)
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
                    request.app.state.vector_store = new_vs
                    request.app.state.memory_store = new_mem
                    # New provider/model invalidates any prior embed failure — close
                    # the circuit so indexing retries immediately instead of waiting
                    # out the health-monitor backoff.
                    _oq_reset: OllamaQueue | None = getattr(request.app.state, "ollama_queue", None)
                    if _oq_reset is not None:
                        _oq_reset.reset_embed_circuit()
                    logger.info(
                        "Vector + memory stores rebuilt after settings change "
                        "(backend: %s, embed_provider: %s).",
                        new_config.vector_store_backend, new_ep_name,
                    )
                else:
                    logger.info("Provider '%s' has no embedding support; vector store disabled.", new_config.llm_provider)
                    request.app.state.vector_store = None
                    request.app.state.memory_store = None
                    vs = None
            except Exception:
                logger.warning("Could not rebuild vector store after settings change.", exc_info=True)
                vs = getattr(request.app.state, "vector_store", None)
            request.app.state.manual_analysis_svc = ManualAnalysisService(
                new_config, providers, paperless_client, vector_store=vs
            )
            logger.info("ManualAnalysisService re-created after settings update.")
    except Exception:
        logger.warning(
            "Could not re-build providers after settings update — analysis may be unavailable.",
            exc_info=True,
        )
        request.app.state.providers = None
        request.app.state.manual_analysis_svc = None

    # Toggle the inbox poller when automation_enabled changes. The scheduler and
    # grooming-scan cron loops are always-running and self-gate on config (they
    # re-read schedule_cron / grooming_scan_cron each tick), so they need no
    # start/stop here — a cron edit takes effect within one check interval.
    new_automation = new_config.automation_enabled

    if new_automation and not old_automation:
        inbox_task: asyncio.Task[Any] | None = getattr(request.app.state, "inbox_task", None)
        if inbox_task is None or inbox_task.done():
            request.app.state.inbox_task = asyncio.create_task(
                _automation_loop(request.app, new_config.poll_interval_seconds)
            )
            logger.info("Inbox polling started after settings update.")

    elif not new_automation and old_automation:
        inbox_task = getattr(request.app.state, "inbox_task", None)
        if inbox_task is not None and not inbox_task.done():
            inbox_task.cancel()
            logger.info("Inbox polling cancelled after settings update.")
        request.app.state.inbox_task = None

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
    elif chunk_changed and not embed_changed:
        result["needs_reindex"] = True
        result["reindex_reason_code"] = "chunk_changed"
        result["reindex_reason"] = (
            "Chunk settings changed. Existing documents keep their old chunk structure "
            "until re-indexed."
        )
        result["can_migrate"] = False

    return result


# ---------------------------------------------------------------------------
# Config Import/Export endpoints
# ---------------------------------------------------------------------------


@app.get("/api/config/export", tags=["config"],
         dependencies=[Depends(require_perm("can_settings"))])
async def export_config() -> dict:
    """Export configuration as JSON with credentials redacted."""
    return _settings_svc.export_config()


@app.post("/api/config/import", tags=["config"],
          dependencies=[Depends(require_perm("can_settings"))])
async def import_config(body: dict[str, Any] = Body(...)) -> dict:
    """Import configuration, skipping unknown/invalid fields."""
    summary = _settings_svc.import_config(body)
    await _settings_svc._persist()
    return summary


class TranslatePromptBody(BaseModel):
    text: str
    target_language: str


@app.post("/api/translate-prompt", tags=["config"],
          dependencies=[Depends(require_perm("can_settings"))])
async def translate_prompt(body: TranslatePromptBody, request: Request) -> dict:
    """Translate a prompt template to the target language using the configured LLM."""
    providers = getattr(request.app.state, "providers", None)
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
        queue: OllamaQueue | None = getattr(request.app.state, "ollama_queue", None)
        if queue:
            translated = await queue.submit(Priority.ANALYSIS, lambda: provider.complete(prompt, 4096))
        else:
            translated = await provider.complete(prompt, 4096)
        return {"translated": translated.strip()}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Translation failed: {exc}")


# ---------------------------------------------------------------------------
# Version endpoint
# ---------------------------------------------------------------------------

_GITHUB_RELEASES_URL = "https://api.github.com/repos/knows-cloud/paperless-iq/releases/latest"
_GITHUB_RELEASES_PAGE = "https://github.com/knows-cloud/paperless-iq/releases"
_version_cache: dict[str, Any] = {}  # keys: latest_version, fetched_at


async def _fetch_latest_release() -> str | None:
    """Return the latest GitHub release tag, cached for 1 hour. None on any error."""
    now = time.monotonic()
    if _version_cache.get("latest_version") and now - _version_cache.get("fetched_at", 0) < 3600:
        return _version_cache["latest_version"]
    try:
        async with httpx.AsyncClient(timeout=5, headers={"User-Agent": "paperless-iq"}) as client:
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


@app.get("/api/version", tags=["system"])
async def get_version() -> dict:
    """Return the running app version and whether a newer release is available."""
    current = _get_app_version()
    latest = await _fetch_latest_release()
    update_available = bool(latest and latest != current)
    result: dict[str, Any] = {"version": current, "update_available": update_available}
    if update_available:
        result["latest_version"] = latest
        result["releases_url"] = _GITHUB_RELEASES_PAGE
    return result


# Status & Reindex endpoints
# ---------------------------------------------------------------------------


@app.get("/api/status", tags=["system"])
async def get_status(request: Request) -> dict:
    """Return system status indicators for the sidebar dashboard."""
    config = _settings_svc.config
    queue: OllamaQueue | None = getattr(request.app.state, "ollama_queue", None)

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
        providers = getattr(request.app.state, "providers", None)
        if providers:
            provider = _llm_provider(providers, config)
            if provider:
                try:
                    llm_online = await asyncio.wait_for(provider.health_check(), timeout=3.0)
                except Exception:
                    pass
        if queue:
            queue.update_health_cache("llm", llm_online)

        vs = getattr(request.app.state, "vector_store", None)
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
    vs_store = getattr(request.app.state, "vector_store", None)
    if vs_store:
        try:
            embedded_count = await vs_store.count()
        except Exception:
            pass
    # Count indexable documents in Paperless NGX — excluding inbox-tagged docs,
    # which are never embedded (see _automation_loop), so the indexed/total ratio
    # reflects only curated documents eligible for smart search.
    pc = getattr(request.app.state, "paperless_client", None)
    if pc:
        try:
            params: dict[str, Any] = {"page_size": 1}
            if _settings_svc.config.inbox_tag_id:
                params["tags__id__none"] = _settings_svc.config.inbox_tag_id
            async with httpx.AsyncClient(headers=pc._headers, timeout=10) as client:
                resp = await client.get(
                    f"{pc._base_url}/api/documents/",
                    params=params,
                )
                if resp.status_code == 200:
                    total_eligible = resp.json().get("count", 0)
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


@app.post("/api/reindex", tags=["system"],
          dependencies=[Depends(require_perm("can_settings"))])
async def trigger_reindex(
    request: Request,
    svc: Annotated[AuditLogService, Depends(_audit_service)],
) -> dict:
    """Wipe the vector store and re-embed all documents from scratch.

    Always resets the collection first — this is required when the embedding
    model (or its output dimension) has changed since the last index run.
    """
    vs: VectorStore | None = getattr(request.app.state, "vector_store", None)
    pc = getattr(request.app.state, "paperless_client", None)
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
    oq = getattr(request.app.state, "ollama_queue", None)
    asyncio.create_task(_background_index(pc, vs, config, oq))
    return {"detail": "Vector store cleared. Full reindex started in the background."}


@app.post("/api/vector/migrate", tags=["system"],
          dependencies=[Depends(require_perm("can_settings"))])
async def migrate_vector_store(
    request: Request,
    svc: Annotated[AuditLogService, Depends(_audit_service)],
) -> dict:
    """Copy existing embeddings from the legacy local Chroma store into the
    currently-configured backend — without re-embedding. Use after switching to
    Qdrant to carry the index over, or to retry a migration that didn't complete
    automatically on save.
    """
    from backend.memory_store import ChromaMemoryStore
    from backend.vector_store import ChromaVectorStore

    config = _settings_svc.config
    dst = getattr(request.app.state, "vector_store", None)
    if dst is None:
        raise HTTPException(status_code=503, detail="Vector store not available.")
    if config.vector_store_backend == "local":
        return {
            "migrated": 0, "memories_migrated": 0, "needs_reindex": False,
            "detail": "The local Chroma store is already the source; nothing to migrate.",
        }

    providers = getattr(request.app.state, "providers", None)
    embed_provider = _resolve_embed_provider(config, providers)
    if embed_provider is None:
        raise HTTPException(status_code=503, detail="No embedding provider available.")

    # Legacy source = the local Chroma store on disk.
    src = ChromaVectorStore(embed_provider, persist_directory="/data/chroma")
    src_mem = ChromaMemoryStore(embed_provider, persist_directory="/data/chroma")
    dst_mem = getattr(request.app.state, "memory_store", None)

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


class ReindexSinceRequest(BaseModel):
    modified_after: str  # ISO date string, e.g. "2025-01-15"


@app.post("/api/reindex/since", tags=["system"],
          dependencies=[Depends(require_perm("can_settings"))])
async def trigger_reindex_since(
    request: Request,
    body: ReindexSinceRequest,
    svc: Annotated[AuditLogService, Depends(_audit_service)],
) -> dict:
    """Re-embed only documents modified on or after the given date.

    Useful for catching up after a period without live webhook re-indexing.
    Does NOT wipe the existing vector store — only updates changed docs.
    """
    vs: VectorStore | None = getattr(request.app.state, "vector_store", None)
    pc: PaperlessNGXClient | None = getattr(request.app.state, "paperless_client", None)
    if not vs or not pc:
        raise HTTPException(status_code=503, detail="Vector store or Paperless client not available.")

    modified_after = body.modified_after
    base = pc._base_url
    headers = pc._headers

    # Collect matching document IDs from Paperless NGX
    doc_ids: list[int] = []
    url: str | None = (
        f"{base}/api/documents/?page_size=100&ordering=-modified"
        f"&modified__date__gte={modified_after}"
    )
    async with httpx.AsyncClient(headers=headers, timeout=30) as client:
        while url:
            r = await client.get(url)
            if r.status_code != 200:
                raise HTTPException(
                    status_code=502,
                    detail=f"Paperless NGX returned {r.status_code} when listing documents.",
                )
            data = r.json()
            doc_ids.extend(d["id"] for d in data.get("results", []))
            url = next_page_url(url, data)

    if not doc_ids:
        return {"detail": f"No documents modified on or after {modified_after}.", "count": 0}

    actor = getattr(request.state, "user", None)
    change_source = f"user:{actor}" if actor else "system"
    await svc.record_event(
        action_type="reindex",
        change_source=change_source,
        new_value=f"reindex-since {modified_after} ({len(doc_ids)} docs)",
    )

    oq: OllamaQueue | None = getattr(request.app.state, "ollama_queue", None)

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

    asyncio.create_task(_reindex_batch())
    return {
        "detail": f"Re-indexing {len(doc_ids)} documents modified since {modified_after} in the background.",
        "count": len(doc_ids),
    }


# ---------------------------------------------------------------------------
# Webhook: Paperless NGX live re-index on document update
# ---------------------------------------------------------------------------

_PAPERLESS_IQ_WORKFLOW_NAME = "Paperless IQ — Live Reindex"


async def _reindex_document(doc_id: int, vs: VectorStore, pc: PaperlessNGXClient, queue: OllamaQueue | None = None) -> None:
    """Fetch current document metadata from Paperless NGX and upsert into the vector store."""
    base = pc._base_url
    headers = pc._headers

    async with httpx.AsyncClient(headers=headers, timeout=30) as client:
        # Fetch entity name lookups
        tag_id_to_name: dict[int, str] = {}
        corr_id_to_name: dict[int, str] = {}
        dt_id_to_name: dict[int, str] = {}
        cf_id_to_name: dict[int, str] = {}
        for entity, lookup in [
            ("tags", tag_id_to_name),
            ("correspondents", corr_id_to_name),
            ("document_types", dt_id_to_name),
            ("custom_fields", cf_id_to_name),
        ]:
            url: str | None = f"{base}/api/{entity}/?page_size=200"
            while url:
                r = await client.get(url)
                if r.status_code != 200:
                    break
                d = r.json()
                for item in d.get("results", []):
                    lookup[item["id"]] = item.get("name", "")
                url = next_page_url(url, d)

        # Fetch document metadata
        r = await client.get(f"{base}/api/documents/{doc_id}/")
        if r.status_code != 200:
            logger.warning("Webhook reindex: document %d not found (HTTP %d).", doc_id, r.status_code)
            return
        doc = r.json()

    content = doc.get("content", "")
    if not content:
        logger.info("Webhook reindex: document %d has no OCR content, skipping.", doc_id)
        return

    doc_tags = doc.get("tags", [])
    raw_cfs = doc.get("custom_fields") or []
    custom_fields: dict[str, Any] = {}
    for cf_entry in raw_cfs:
        fid = cf_entry.get("field")
        val = cf_entry.get("value")
        name = cf_id_to_name.get(fid, "") if fid is not None else ""
        if name and val is not None:
            custom_fields[name] = val
    meta = {
        "title": doc.get("title", ""),
        "tags": [tag_id_to_name.get(tid, "") for tid in doc_tags if tag_id_to_name.get(tid)],
        "tag_ids": doc_tags,
        "correspondent": corr_id_to_name.get(doc.get("correspondent") or 0, ""),
        "document_type": dt_id_to_name.get(doc.get("document_type") or 0, ""),
        "custom_fields": custom_fields,
    }
    for _attempt in range(1, 4):
        if queue:
            await queue.await_embed_available()
        try:
            await schedule_reembed(doc_id, content, meta, vs, source="webhook")
            if queue:
                queue.record_embed_success()
            logger.info("Webhook reindex: document %d re-indexed.", doc_id)
            return
        except Exception as exc:
            exc_str = str(exc)
            if queue:
                queue.record_embed_failure(exc_str)
            if _attempt < 3:
                logger.warning(
                    "Reindex attempt %d/3 failed for document %d (%s), retrying in %ds.",
                    _attempt, doc_id, exc_str, _attempt * 2,
                )
                await asyncio.sleep(float(_attempt * 2))
            else:
                logger.warning(
                    "All 3 reindex attempts failed for document %d (%s) — "
                    "will resume when embed service recovers or settings are fixed.",
                    doc_id, exc_str,
                )


@app.post("/api/webhook/register", tags=["system"],
          dependencies=[Depends(require_perm("can_settings"))])
async def register_webhook(request: Request) -> dict:
    """Create or update the 'Paperless IQ — Live Reindex' workflow in Paperless NGX.

    Idempotent: if a workflow with that exact name already exists it is updated
    with the current callback URL; otherwise a new one is created.
    """
    pc: PaperlessNGXClient | None = getattr(request.app.state, "paperless_client", None)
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

    paperless_base = pc._base_url
    headers = {**pc._headers, "Content-Type": "application/json"}

    async with httpx.AsyncClient(headers=headers, timeout=15) as client:
        # Fetch existing workflows to check for duplicates
        r = await client.get(f"{paperless_base}/api/workflows/?page_size=100")
        if r.status_code != 200:
            raise HTTPException(
                status_code=502,
                detail=f"Could not list Paperless NGX workflows: HTTP {r.status_code}",
            )
        existing = r.json().get("results", [])
        existing_wf: dict | None = next(
            (w for w in existing if w.get("name") == _PAPERLESS_IQ_WORKFLOW_NAME),
            None,
        )
        existing_id: int | None = existing_wf["id"] if existing_wf else None

        # When updating, preserve existing trigger/action IDs so Paperless NGX
        # patches in place rather than deleting and recreating them.
        triggers: list[dict] = [
            {"type": 2, "sources": [1, 2, 3]},  # document_added
            {"type": 3, "sources": [1, 2, 3]},  # document_updated
        ]
        actions: list[dict] = [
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
                    existing_webhook = a.get("webhook") or {}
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

        if existing_id is not None:
            r = await client.put(
                f"{paperless_base}/api/workflows/{existing_id}/",
                json=payload,
            )
            verb = "updated"
        else:
            r = await client.post(f"{paperless_base}/api/workflows/", json=payload)
            verb = "created"

        if r.status_code not in (200, 201):
            logger.error(
                "Webhook register — Paperless NGX responded HTTP %d: %s",
                r.status_code, r.text[:2000],
            )
            raise HTTPException(
                status_code=502,
                detail=f"Paperless NGX workflow {verb} failed: HTTP {r.status_code} — {r.text[:300]}",
            )

        stored = r.json()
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


@app.post("/api/webhook/paperless", tags=["system"])
async def paperless_webhook(request: Request) -> dict:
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

    vs: VectorStore | None = getattr(request.app.state, "vector_store", None)
    pc: PaperlessNGXClient | None = getattr(request.app.state, "paperless_client", None)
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
                    doc_id = int(form[key])
                    break
            if doc_id is None:
                doc_json_str = form.get("document")
                if doc_json_str and not hasattr(doc_json_str, "read"):
                    try:
                        doc_data = _json.loads(doc_json_str)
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
            body = _json.loads(raw) if raw else {}
            # Paperless NGX double-encodes the body template as a JSON string.
            if isinstance(body, str):
                body = _json.loads(body)
        except Exception:
            logger.warning("Webhook received but body is not valid JSON.")
            return {"detail": "Invalid JSON; skipped."}
        if not isinstance(body, dict):
            logger.warning("Webhook body parsed to unexpected type %s: %r", type(body), body)
            return {"detail": "Unexpected payload type; skipped."}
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
    _oq: OllamaQueue | None = getattr(request.app.state, "ollama_queue", None)
    asyncio.create_task(_reindex_document(doc_id, vs, pc, _oq))

    # Fire-and-forget audit event — uses its own session to avoid coupling with request lifecycle.
    async def _audit_webhook() -> None:
        try:
            doc_title: str | None = None
            try:
                doc_meta = await pc.get_document_metadata(doc_id)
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
    asyncio.create_task(_audit_webhook())

    return {"detail": f"Reindex of document {doc_id} queued."}


# ---------------------------------------------------------------------------
# User permissions management (/api/piq-users)
# ---------------------------------------------------------------------------

@app.get("/api/piq-users/me", tags=["users"])
async def get_my_permissions(request: Request) -> dict:
    """Return the effective permissions for the currently authenticated user.

    When auth is not required (no PAPERLESS_URL), returns a fully-permissive
    response so unauthenticated dev mode works without front-end guards.
    """
    grooming_enabled = getattr(_settings_svc.config, "grooming_enabled", False)
    firefly_enabled = getattr(_settings_svc.config, "firefly_enabled", False)
    if not _is_auth_required():
        return {
            "username": "anonymous",
            "ng_admin": True,
            "can_access": True,
            "can_view_queue": True,
            "can_approve": True,
            "can_analyze": True,
            "can_discover": True,
            "can_settings": True,
            "can_groom": grooming_enabled,
            "can_firefly": firefly_enabled,
        }

    username = getattr(request.state, "user", None)
    if not username:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")

    async with AsyncSessionLocal() as db:
        row = await db.get(UserPermissionsORM, username)
        if row is None:
            return {
                "username": username,
                "ng_admin": False,
                "can_access": False,
                "can_view_queue": False,
                "can_approve": False,
                "can_analyze": False,
                "can_discover": False,
                "can_settings": False,
                "can_groom": False,
                "can_firefly": False,
            }
        config = _settings_svc.config
        effective_all = row.ng_admin and config.sync_ng_admins
        grooming_enabled = getattr(config, "grooming_enabled", False)
        firefly_enabled = getattr(config, "firefly_enabled", False)
        return {
            "username": row.username,
            "ng_admin": row.ng_admin,
            "can_access": effective_all or row.can_access,
            "can_view_queue": effective_all or row.can_view_queue,
            "can_approve": effective_all or row.can_approve,
            "can_analyze": effective_all or row.can_analyze,
            "can_discover": effective_all or row.can_discover,
            "can_settings": effective_all or row.can_settings,
            "can_groom": ((effective_all or row.can_groom) and grooming_enabled),
            "can_firefly": ((effective_all or row.can_firefly) and firefly_enabled),
        }


@app.get("/api/piq-users", tags=["users"],
         dependencies=[Depends(require_perm("can_settings"))])
async def list_piq_users(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> list[dict]:
    """List all user permission records, merged with all Paperless NGX users.

    Users who have never logged into PIQ appear with deny-all defaults and
    has_piq_record=false so the UI can distinguish them.
    """
    result = await session.execute(select(UserPermissionsORM))
    rows = result.scalars().all()
    config = _settings_svc.config

    piq_records: dict[str, dict] = {}
    for row in rows:
        effective_all = row.ng_admin and config.sync_ng_admins
        piq_records[row.username] = {
            "username": row.username,
            "ng_admin": row.ng_admin,
            "can_access": effective_all or row.can_access,
            "can_view_queue": effective_all or row.can_view_queue,
            "can_approve": effective_all or row.can_approve,
            "can_analyze": effective_all or row.can_analyze,
            "can_discover": effective_all or row.can_discover,
            "can_settings": effective_all or row.can_settings,
            "can_groom": effective_all or row.can_groom,
            "can_firefly": effective_all or row.can_firefly,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            "has_piq_record": True,
        }

    # Merge with all Paperless NGX users so admins can pre-set permissions
    # before a user's first login. Gracefully skipped if NG is unavailable.
    pc: PaperlessNGXClient | None = getattr(request.app.state, "paperless_client", None)
    if pc:
        try:
            async with httpx.AsyncClient(headers=pc._headers, timeout=10) as client:
                url: str | None = f"{pc._base_url}/api/users/?page_size=200"
                while url:
                    r = await client.get(url)
                    if r.status_code != 200:
                        break
                    data = r.json()
                    for ng_user in data.get("results", []):
                        uname = ng_user.get("username", "")
                        if uname and uname not in piq_records:
                            piq_records[uname] = {
                                "username": uname,
                                "ng_admin": bool(ng_user.get("is_superuser") or ng_user.get("is_staff")),
                                "can_access": False,
                                "can_view_queue": False,
                                "can_approve": False,
                                "can_analyze": False,
                                "can_discover": False,
                                "can_settings": False,
                                "can_groom": False,
                                "can_firefly": False,
                                "updated_at": None,
                                "has_piq_record": False,
                            }
                    url = next_page_url(url, data)
        except Exception:
            logger.debug("Could not fetch Paperless NGX user list for merging.", exc_info=True)

    return sorted(piq_records.values(), key=lambda u: u["username"].lower())


class PiqUserUpdate(BaseModel):
    can_access: bool = False
    can_view_queue: bool = False
    can_approve: bool = False
    can_analyze: bool = False
    can_discover: bool = False
    can_settings: bool = False
    can_groom: bool = False
    can_firefly: bool = False


@app.put("/api/piq-users/{username}", tags=["users"],
         dependencies=[Depends(require_perm("can_settings"))])
async def update_piq_user(
    username: str,
    body: PiqUserUpdate,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Create or update permission flags for a user (upsert)."""
    row = await session.get(UserPermissionsORM, username)
    if row is None:
        row = UserPermissionsORM(username=username)
        session.add(row)
    row.can_access = body.can_access
    row.can_view_queue = body.can_view_queue
    row.can_approve = body.can_approve
    row.can_analyze = body.can_analyze
    row.can_discover = body.can_discover
    row.can_settings = body.can_settings
    row.can_groom = body.can_groom
    row.can_firefly = body.can_firefly
    row.updated_at = datetime.now(UTC)
    await session.commit()
    return {"detail": f"Permissions updated for '{username}'."}


@app.delete("/api/piq-users/{username}", tags=["users"],
            dependencies=[Depends(require_perm("can_settings"))])
async def delete_piq_user(
    username: str,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Delete a user's permission record (they will be denied all access on next login)."""
    row = await session.get(UserPermissionsORM, username)
    if row is None:
        raise HTTPException(status_code=404, detail=f"User '{username}' not found.")
    await session.delete(row)
    await session.commit()
    return {"detail": f"Permission record for '{username}' deleted."}


# ---------------------------------------------------------------------------
# Embeddings — deferred re-embed management (Step 0)
# ---------------------------------------------------------------------------

@app.get("/api/embeddings/pending", tags=["embeddings"],
         dependencies=[Depends(require_perm("can_settings"))])
async def get_pending_reembeds(session: AsyncSession = Depends(get_session)) -> dict:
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


_embed_flush_lock = asyncio.Lock()


@app.post("/api/embeddings/refresh", tags=["embeddings"],
          dependencies=[Depends(require_perm("can_settings"))])
async def trigger_embed_refresh(request: Request) -> dict:
    """Flush all deferred re-embeds now (409 if a flush is already running)."""
    if _embed_flush_lock.locked():
        raise HTTPException(status_code=409, detail="Re-embed flush already running.")
    vs = getattr(request.app.state, "vector_store", None)
    pc = getattr(request.app.state, "paperless_client", None)
    if not vs or not pc:
        raise HTTPException(status_code=503, detail="Vector store or Paperless client unavailable.")

    async def _flush_bg() -> None:
        async with _embed_flush_lock:
            await _flush_dirty_reembeds(vs, pc)

    asyncio.create_task(_flush_bg())
    return {"detail": "Re-embed flush started."}


# ---------------------------------------------------------------------------
# Library Grooming — entities, descriptions, generation, dedup (Steps 1–4)
# ---------------------------------------------------------------------------

def _grooming_svc(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> GroomingService:
    pc = getattr(request.app.state, "paperless_client", None)
    providers = getattr(request.app.state, "providers", None)
    vs = getattr(request.app.state, "vector_store", None)
    return GroomingService(session, pc, providers, _settings_svc.config, vector_store=vs)


_VALID_ENTITY_TYPES = {"tag", "correspondent", "document_type"}


def _check_etype(entity_type: str) -> None:
    if entity_type not in _VALID_ENTITY_TYPES:
        raise HTTPException(status_code=400, detail=f"entity_type must be one of {sorted(_VALID_ENTITY_TYPES)}")


@app.get("/api/grooming/entities", tags=["grooming"],
         dependencies=[Depends(require_perm("can_groom"))])
async def grooming_list_entities(
    entity_type: str = Query(...),
    svc: GroomingService = Depends(_grooming_svc),
) -> list[dict]:
    """Sync entities from Paperless and return the enriched list."""
    _check_etype(entity_type)
    return await svc.sync_and_list_entities(entity_type)


class EntityPatch(BaseModel):
    description: str | None = None
    excluded: bool | None = None


@app.patch("/api/grooming/entities/{entity_type}/{entity_id}", tags=["grooming"],
           dependencies=[Depends(require_perm("can_groom"))])
async def grooming_patch_entity(
    entity_type: str,
    entity_id: int,
    body: EntityPatch,
    svc: GroomingService = Depends(_grooming_svc),
) -> dict:
    """Update description and/or excluded flag for one entity."""
    _check_etype(entity_type)
    return await svc.update_entity(entity_type, entity_id, body.description, body.excluded)


# ── Description generation ─────────────────────────────────────────────────

class GenerateBody(BaseModel):
    entity_type: str | None = None
    entity_id: int | None = None
    overwrite: bool = False


@app.post("/api/grooming/generate", tags=["grooming"],
          dependencies=[Depends(require_perm("can_groom"))])
async def grooming_generate(
    body: GenerateBody,
    svc: GroomingService = Depends(_grooming_svc),
) -> dict:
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
    from backend.grooming import _generate_lock
    if _generate_lock.locked():
        raise HTTPException(status_code=409, detail="Bulk generation already running.")
    count = await svc.count_pending_generate(body.entity_type, body.overwrite)
    await svc.start_bulk_generate(body.entity_type, body.overwrite)
    return {"detail": f"Bulk generation started for ~{count} entities.", "count": count}


@app.get("/api/grooming/generate/status", tags=["grooming"],
         dependencies=[Depends(require_perm("can_groom"))])
async def grooming_generate_status() -> dict:
    return GroomingService.get_generate_status()


@app.post("/api/grooming/generate/cancel", tags=["grooming"],
          dependencies=[Depends(require_perm("can_groom"))])
async def grooming_generate_cancel(svc: GroomingService = Depends(_grooming_svc)) -> dict:
    svc.cancel_bulk_generate()
    return {"detail": "Cancellation requested."}


# ── Deduplication ──────────────────────────────────────────────────────────

@app.get("/api/grooming/{entity_type}/dedup", tags=["grooming"],
         dependencies=[Depends(require_perm("can_groom"))])
async def grooming_dedup_candidates(
    entity_type: str,
    svc: GroomingService = Depends(_grooming_svc),
) -> list[dict]:
    """Return duplicate clusters for the given entity type."""
    _check_etype(entity_type)
    return await svc.get_dedup_candidates(entity_type)


class DedupDismissBody(BaseModel):
    entity_id: int
    other_entity_id: int


@app.post("/api/grooming/{entity_type}/dedup/dismiss", tags=["grooming"],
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


class MergeBody(BaseModel):
    keep_id: int
    remove_ids: list[int]


@app.post("/api/grooming/{entity_type}/merge", tags=["grooming"],
          dependencies=[Depends(require_perm("can_groom"))])
async def grooming_merge(
    entity_type: str,
    body: MergeBody,
    request: Request,
    svc: GroomingService = Depends(_grooming_svc),
) -> dict:
    """Merge entities: reassign documents from remove_ids to keep_id, delete losers."""
    _check_etype(entity_type)
    if not body.remove_ids:
        raise HTTPException(status_code=400, detail="remove_ids must not be empty")
    actor = getattr(request.state, "user", "unknown")
    result = await svc.merge_entities(entity_type, body.keep_id, body.remove_ids, actor)

    # Schedule re-embed for affected documents (handled via schedule_reembed during approval;
    # for merges we mark dirty directly since we don't have the content here)
    if result["documents_updated"] > 0:
        vs = getattr(request.app.state, "vector_store", None)
        if vs and getattr(_settings_svc.config, "embed_refresh_mode", "immediate") != "immediate":
            # Bulk-stamp dirty: fetch all doc IDs that were reassigned
            # (already written to Paperless; stamp reembed_dirty_since)
            pass  # Handled by webhook events on the Paperless side

    return result


# ── Mismatch scan (Step 5) ──────────────────────────────────────────────────

class ScanBody(BaseModel):
    entity_types: list[str] = ["tag", "correspondent", "document_type"]
    dry_run: bool = False


def _check_scan_available(request: Request) -> None:
    """Raise when the scan cannot run: Bedrock KB backend (no vector queries),
    open embed circuit breaker, or no vector store at all."""
    config = _settings_svc.config
    if getattr(config, "vector_store_backend", "local") == "bedrock_kb":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Scan is unavailable on the Bedrock KB backend (no vector queries).",
        )
    vs = getattr(request.app.state, "vector_store", None)
    if vs is None:
        raise HTTPException(status_code=503, detail="Vector store not configured.")
    oq = getattr(request.app.state, "ollama_queue", None)
    if oq is not None and oq.cached_health.get("embed") is False:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Embedding service unavailable — scan paused until it recovers.",
        )


@app.post("/api/grooming/scan", tags=["grooming"],
          dependencies=[Depends(require_perm("can_groom"))])
async def grooming_scan(
    body: ScanBody,
    request: Request,
    svc: GroomingService = Depends(_grooming_svc),
) -> dict:
    """Run the mismatch scan: dry_run returns the scored candidate list
    without enqueueing; otherwise a background task enqueues suggestions
    (202; 409 while one runs)."""
    for et in body.entity_types:
        _check_etype(et)
    if not body.entity_types:
        raise HTTPException(status_code=400, detail="entity_types must not be empty")
    _check_scan_available(request)

    from backend.grooming import _scan_lock
    if _scan_lock.locked():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A scan is already running.")

    if body.dry_run:
        candidates = await svc.run_scan_dry(body.entity_types)
        return {"dry_run": True, "candidates": candidates}

    await svc.start_scan(body.entity_types)
    return {"detail": "Scan started.", "dry_run": False}


@app.get("/api/grooming/scan/status", tags=["grooming"],
         dependencies=[Depends(require_perm("can_groom"))])
async def grooming_scan_status() -> dict:
    return GroomingService.get_scan_status()


# ---------------------------------------------------------------------------
# Static frontend serving (single-container deployment)
# ---------------------------------------------------------------------------

_FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend" / "dist"

_LEGACY_NAV_ICONS = {"🔍", "📋", "💬", "⚡", "📜", "⚙️"}


@app.get("/api/theme", tags=["theme"])
async def get_theme() -> dict:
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

if _FRONTEND_DIR.is_dir():
    app.mount("/assets", StaticFiles(directory=_FRONTEND_DIR / "assets"), name="static")

    # Pre-scan dist at startup so the catch-all handler never constructs a path
    # from user input — the dict maps request path → trusted resolved Path object,
    # breaking any taint chain between the URL and the FileResponse sink.
    _STATIC_FILES: dict[str, Path] = {
        p.relative_to(_FRONTEND_DIR).as_posix(): p
        for p in _FRONTEND_DIR.rglob("*")
        if p.is_file() and p.relative_to(_FRONTEND_DIR).as_posix() != "index.html"
    }

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa(full_path: str) -> HTMLResponse:
        """Serve the SPA index.html for any non-API route.

        index.html is served with Cache-Control: no-store so browsers (Safari,
        Chrome, Firefox) always fetch the latest version after a container rebuild.
        JS/CSS assets use content-hash filenames and are served by the /assets
        StaticFiles mount — those can be cached indefinitely.
        """
        safe_path = _STATIC_FILES.get(full_path)
        if safe_path is not None:
            return FileResponse(safe_path)
        html = (_FRONTEND_DIR / "index.html").read_text(encoding="utf-8")
        return HTMLResponse(content=html, headers={"Cache-Control": "no-store"})
