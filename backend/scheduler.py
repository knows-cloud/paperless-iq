"""Background loops and cron jobs; started by the lifespan in ``main.py`` (D-02)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from fastapi import FastAPI
from sqlalchemy import delete as sa_delete
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.analysis_state import record_success, retry_claimed
from backend.app_state import get_app_state
from backend.approval_queue import ApprovalQueueService, creation_policy_map
from backend.audit_log import AuditLogService
from backend.auto_apply import MustWaitError, reason_to_wait, without_empty_custom_fields
from backend.database import AsyncSessionLocal
from backend.discovery.service import _extract_memories_from_session
from backend.grooming import GroomingService
from backend.inbox_monitor import InboxMonitor, Scheduler
from backend.indexing import (
    _flush_dirty_reembeds,
    _is_transient_paperless_error,
    _run_content_drift_reindex,
    _run_tag_drift_reindex,
)
from backend.manual_analysis import ManualAnalysisService
from backend.ollama_queue import OllamaQueue, Priority
from backend.orm_models import ConversationSessionORM
from backend.paperless_client import PaperlessNGXClient
from backend.provider_registry import _llm_provider
from backend.settings_service import _settings_svc

logger = logging.getLogger(__name__)


async def _fetch_all_inbox_doc_ids(
    paperless_client: PaperlessNGXClient,
    inbox_tag_id: int | None,
) -> list[int]:
    """Fetch ALL document IDs with the inbox tag, following pagination."""
    params: dict[str, Any] = {"page_size": 100}
    if inbox_tag_id is not None:
        params["tags__id__in"] = inbox_tag_id
    return [d["id"] async for page in paperless_client.document_pages(params) for d in page]


def _make_analysis_callbacks(app: FastAPI, session: AsyncSession, label: str):
    """Build the ``(fetch_inbox_docs, submit_for_analysis)`` closures shared by
    the inbox poller and the scheduled (cron) batch run."""
    config = _settings_svc.config
    # Both callers return early when either service is missing.
    paperless_client = cast(PaperlessNGXClient, get_app_state(app).paperless_client)
    manual_svc = cast(ManualAnalysisService, get_app_state(app).manual_analysis_svc)
    inbox_tag_id = config.inbox_tag_id

    async def fetch_inbox_docs() -> list[int]:
        return await _fetch_all_inbox_doc_ids(paperless_client, inbox_tag_id)

    async def submit_for_analysis(doc_id: int) -> None:
        """Raises if the analysis failed. Once the suggestion is queued the
        analysis counts as done, whatever auto-apply does (D-74)."""
        oq = get_app_state(app).ollama_queue
        if oq:
            suggestion = await oq.submit(
                Priority.ANALYSIS,
                lambda did=doc_id: manual_svc.analyze(did),
                label=f"Auto-analyzing doc {doc_id}",
            )
        else:
            suggestion = await manual_svc.analyze(doc_id)
        reason = reason_to_wait(suggestion, config.auto_apply_scope)
        if config.auto_apply and not reason:
            # An empty value would clear a custom field that a person filled in (D-76).
            suggestion = without_empty_custom_fields(suggestion)
        queue_svc = ApprovalQueueService(session, get_app_state(app).paperless_client)
        enqueued = await queue_svc.enqueue(suggestion)
        # Before auto-apply: a shutdown in there must not queue a second suggestion.
        await record_success(session, doc_id)
        if not config.auto_apply:
            logger.info("%s enqueued suggestion for doc %d.", label, doc_id)
            return
        try:
            if reason:
                raise MustWaitError(reason)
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
        except MustWaitError as exc:
            await session.rollback()
            logger.warning("%s left the suggestion for doc %d pending: %s.", label, doc_id, exc)
        except Exception:
            await session.rollback()
            logger.exception(
                "%s auto-apply failed for doc %d; the suggestion stays pending.", label, doc_id
            )

    return fetch_inbox_docs, submit_for_analysis


async def retry_failed_documents(app: FastAPI, doc_ids: list[int]) -> None:
    """Retry documents reserved by ``claim_failed``, one after another."""
    for doc_id in doc_ids:
        try:
            async with AsyncSessionLocal() as session:
                _, submit_for_analysis = _make_analysis_callbacks(app, session, "Manual retry")
                await retry_claimed(session, doc_id, submit_for_analysis)
        except Exception:
            logger.exception("Manual retry of document %d could not be recorded.", doc_id)


async def _automation_loop(app: FastAPI, poll_interval: int) -> None:
    """Inbox monitor: process every inbox-tagged document on each poll.

    Scheduled *batch* analysis is no longer driven from here — it runs on the
    ``schedule_cron`` cron loop (see ``_run_scheduler_batch`` / ``_cron_loop``).
    """
    while True:
        try:
            async with AsyncSessionLocal() as session:
                paperless_client: PaperlessNGXClient | None = get_app_state(app).paperless_client
                manual_svc: ManualAnalysisService | None = get_app_state(app).manual_analysis_svc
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
        paperless_client: PaperlessNGXClient | None = get_app_state(app).paperless_client
        manual_svc: ManualAnalysisService | None = get_app_state(app).manual_analysis_svc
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
                    logger.info("%s: scheduled (next run %s).", name, next_run.isoformat())  # pyright: ignore[reportOptionalMemberAccess]  # None handled above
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
    if not config.grooming_enabled:
        return
    if config.vector_store_backend == "bedrock_kb":
        logger.info("Scheduled grooming scan skipped: unavailable on bedrock_kb backend.")
        return
    vs = get_app_state(app).vector_store
    if vs is None:
        logger.info("Scheduled grooming scan skipped: vector store not configured.")
        return
    oq = get_app_state(app).ollama_queue
    if oq is not None and oq.cached_health.get("embed") is False:
        logger.info("Scheduled grooming scan skipped: embed circuit breaker open.")
        return

    from backend.grooming import _scan_lock
    if _scan_lock.locked():
        logger.info("Scheduled grooming scan skipped: a scan is already running.")
        return

    entity_types = config.grooming_entity_types
    pc = get_app_state(app).paperless_client
    providers = get_app_state(app).providers
    async with AsyncSessionLocal() as session:
        svc = GroomingService(session, pc, providers, config, vector_store=vs)
        await svc.start_scan(entity_types, incremental=True)
    logger.info("Scheduled grooming scan started (incremental) for %s.", entity_types)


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
            vs = get_app_state(app).vector_store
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
            providers = get_app_state(app).providers
            memory_store = get_app_state(app).memory_store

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


async def _daily_reembed_loop(app: FastAPI) -> None:
    """Flush dirty documents once per day at embed_refresh_hour (UTC).

    Only active when embed_refresh_mode == "daily".  Skips gracefully if
    the vector store or Paperless client is unavailable.
    """
    while True:
        await asyncio.sleep(60)  # check every minute whether it's flush time
        try:
            config = _settings_svc.config
            if config.embed_refresh_mode != "daily":
                continue
            now_utc = datetime.now(UTC)
            flush_hour = config.embed_refresh_hour
            if now_utc.hour != flush_hour or now_utc.minute != 0:
                continue
            vs = get_app_state(app).vector_store
            pc = get_app_state(app).paperless_client
            if vs and pc:
                await _flush_dirty_reembeds(vs, pc)
        except Exception:
            logger.warning("Daily re-embed loop error", exc_info=True)


async def _content_drift_loop(app: FastAPI) -> None:
    """Periodic content- and tag-drift safety net. Idles when
    content_drift_reindex_days <= 0. First run one interval after startup,
    then every interval — the webhook stays the primary, real-time re-embed
    path for both content edits and single-document tag edits; this loop only
    catches what it missed (OCR/content edits with no bumped webhook, and bulk
    tag removals/deletions, which bump neither `modified` nor the webhook)."""
    days0 = _settings_svc.config.content_drift_reindex_days or 7
    next_run = datetime.now(UTC) + timedelta(days=days0)
    while True:
        await asyncio.sleep(3600)  # hourly check is plenty for a weekly job
        try:
            days = _settings_svc.config.content_drift_reindex_days
            if days <= 0:
                continue
            if datetime.now(UTC) >= next_run:
                await _run_content_drift_reindex(app)
                await _run_tag_drift_reindex(app)
                next_run = datetime.now(UTC) + timedelta(days=days)
        except Exception:
            logger.warning("Content-drift loop error", exc_info=True)
