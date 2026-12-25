"""Vector-store indexing: initial index, re-embeds, drift re-index (D-22)."""

from __future__ import annotations

import asyncio
import json as _json
import logging
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from fastapi import FastAPI
from sqlalchemy import select

from backend.app_state import get_app_state
from backend.audit_log import AuditLogService
from backend.database import AsyncSessionLocal
from backend.models import PaperlessIQConfig
from backend.ollama_queue import OllamaQueue
from backend.orm_models import DocumentTrackingORM
from backend.paperless_client import PaperlessNGXClient
from backend.protocols import VectorStore
from backend.settings_service import _settings_svc

logger = logging.getLogger(__name__)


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
    config: PaperlessIQConfig,
    queue: OllamaQueue | None = None,
) -> None:
    """Index processed documents into the vector store in the background.

    Fetches all documents from Paperless NGX (excluding the inbox tag),
    and upserts those not already in the store.
    """
    try:
        existing_count = await vector_store.count()
        logger.info("Vector store has %d chunks. Starting background index...", existing_count)

        inbox_tag_id = config.inbox_tag_id
        indexed = 0
        total_to_index = 0

        # Fetch entity name lookups for metadata enrichment
        maps = await paperless_client.entity_maps(refresh=True)
        tag_id_to_name, corr_id_to_name = maps["tags"], maps["correspondents"]
        dt_id_to_name, cf_id_to_name = maps["document_types"], maps["custom_fields"]

        # Get total count first for progress tracking
        with suppress(httpx.HTTPStatusError):
            total_to_index = await paperless_client.count_documents()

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

        # An error status ends the run at the last good page.
        with suppress(httpx.HTTPStatusError):
            async for docs in paperless_client.document_pages(
                {"page_size": 50, "ordering": "-added"}, timeout=60
            ):
                pending: list = []
                for doc in docs:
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
    meta: dict[str, Any],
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
    mode = _settings_svc.config.embed_refresh_mode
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

    # Resolve entity ID → name lookups once. The Paperless document endpoint
    # returns integer IDs for tags/correspondent/document_type; _build_embed_prefix
    # needs names (joining raw ints raises TypeError), so mirror the indexing path.
    maps = await pc.entity_maps(refresh=True)
    tag_id_to_name, corr_id_to_name = maps["tags"], maps["correspondents"]
    dt_id_to_name, cf_id_to_name = maps["document_types"], maps["custom_fields"]

    logger.info("Re-embed flush: processing %d dirty document(s).", len(dirty_rows))
    flushed = 0
    purged = 0
    for tracking in dirty_rows:
        doc_id = tracking.document_id
        try:
            doc = await pc.get_document(doc_id)
            content = doc.get("content") or ""
            if not content:
                continue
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
    days = config.content_drift_reindex_days
    if days <= 0:
        return
    vs = get_app_state(app).vector_store
    pc = get_app_state(app).paperless_client
    if not vs or not pc:
        return

    cutoff = (datetime.now(UTC) - timedelta(days=days + 1)).date().isoformat()

    # id→name lookups so the re-embedded vector keeps its D-18 metadata prefix.
    maps = await pc.entity_maps(refresh=True)
    tag_names, corr_names = maps["tags"], maps["correspondents"]
    dt_names, cf_names = maps["document_types"], maps["custom_fields"]

    checked = reembedded = 0
    params = {"page_size": 100, "ordering": "-modified", "modified__date__gte": cutoff}
    try:
        async for docs in pc.document_pages(params, timeout=60):
            for doc in docs:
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
    except httpx.HTTPStatusError as exc:
        logger.warning("Content-drift reindex: Paperless returned %d.", exc.response.status_code)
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
    days = config.content_drift_reindex_days
    if days <= 0:
        return
    vs = get_app_state(app).vector_store
    pc = get_app_state(app).paperless_client
    if not vs or not pc:
        return

    maps = await pc.entity_maps(refresh=True)
    tag_names, corr_names = maps["tags"], maps["correspondents"]
    dt_names, cf_names = maps["document_types"], maps["custom_fields"]

    checked = reembedded = 0
    try:
        async for docs in pc.document_pages({"page_size": 100}, timeout=60):
            for doc in docs:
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
    except httpx.HTTPStatusError as exc:
        logger.warning("Tag-drift reindex: Paperless returned %d.", exc.response.status_code)
    logger.info(
        "Tag-drift reindex: checked %d doc(s), re-embedded %d with changed tags.",
        checked, reembedded,
    )


async def _reindex_document(doc_id: int, vs: VectorStore, pc: PaperlessNGXClient, queue: OllamaQueue | None = None) -> None:
    """Fetch current document metadata from Paperless NGX and upsert into the vector store."""
    try:
        doc = await pc.get_document(doc_id)
    except httpx.HTTPStatusError as exc:
        logger.warning(
            "Webhook reindex: document %d not found (HTTP %d).", doc_id, exc.response.status_code
        )
        return

    content = doc.get("content", "")
    if not content:
        logger.info("Webhook reindex: document %d has no OCR content, skipping.", doc_id)
        return

    maps = await pc.entity_maps_for(doc)
    tag_id_to_name, corr_id_to_name = maps["tags"], maps["correspondents"]
    dt_id_to_name, cf_id_to_name = maps["document_types"], maps["custom_fields"]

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
