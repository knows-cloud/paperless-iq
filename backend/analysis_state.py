"""Which inbox documents are analyzed next, and what a run leaves behind (D-74)."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.llm_output import AnalysisError
from backend.orm_models import DocumentTrackingORM

logger = logging.getLogger(__name__)

# The pause after failure 1, 2, 3 and 4; the fifth failure is final.
RETRY_PAUSES = (
    timedelta(minutes=5),
    timedelta(minutes=30),
    timedelta(hours=2),
    timedelta(hours=12),
)
MAX_ATTEMPTS = len(RETRY_PAUSES) + 1

# Analyzes and enqueues one document; raises if that did not work.
Submit = Callable[[int], Coroutine[Any, Any, Any]]

# The poller and the batch run are separate tasks: what one analyzes, the other skips.
_running: set[int] = set()


def _now() -> datetime:
    return datetime.now(UTC)


def _pause(attempts: int) -> timedelta:
    return RETRY_PAUSES[min(attempts, len(RETRY_PAUSES)) - 1]


def _is_due(row: DocumentTrackingORM, now: datetime, include_seen: bool) -> bool:
    if row.analysis_status == "retry":
        at = row.next_analysis_at
        # SQLite drops the zone.
        return at is None or (at if at.tzinfo else at.replace(tzinfo=UTC)) <= now
    if row.analysis_status == "seen":
        return include_seen
    return row.analysis_status is None


async def due_documents(
    session: AsyncSession, doc_ids: list[int], *, include_seen: bool
) -> list[int]:
    """The documents of ``doc_ids`` to analyze now, in their order.

    ``include_seen`` is for the batch run, which also takes documents tracked
    before outcomes were recorded.
    """
    stmt = select(DocumentTrackingORM).where(DocumentTrackingORM.document_id.in_(doc_ids))
    result = await session.execute(stmt.execution_options(populate_existing=True))
    rows = {row.document_id: row for row in result.scalars()}
    now = _now()
    return [d for d in doc_ids if d not in rows or _is_due(rows[d], now, include_seen)]


async def _load(session: AsyncSession, doc_id: int) -> DocumentTrackingORM | None:
    # Another task may have changed the row since this session last read it.
    return await session.get(DocumentTrackingORM, doc_id, populate_existing=True)


async def analyze_document(
    session: AsyncSession, doc_id: int, submit: Submit, *, include_seen: bool
) -> bool:
    """Run ``submit`` for a document that is still due and record the outcome.

    Returns False if the document was left alone.
    """
    if doc_id in _running:
        return False
    _running.add(doc_id)
    try:
        now = _now()
        row = await _load(session, doc_id)
        if row is None:
            row = DocumentTrackingORM(document_id=doc_id, first_seen_at=now, analysis_attempts=0)
            session.add(row)
        elif not _is_due(row, now, include_seen):
            return False
        if row.analysis_attempts >= MAX_ATTEMPTS:  # the last attempt never reported back
            row.analysis_status = "failed"
            row.next_analysis_at = None
            row.last_analysis_error = "The last attempt did not finish."
            await session.commit()
            return False
        # Committed before the run: a crash counts as a failed attempt.
        row.analysis_status = "retry"
        row.analysis_attempts += 1
        row.next_analysis_at = now + _pause(row.analysis_attempts)
        row.last_attempt_at = now
        await session.commit()

        await _attempt(session, doc_id, submit)
        return True
    finally:
        _running.discard(doc_id)


async def _attempt(session: AsyncSession, doc_id: int, submit: Submit) -> None:
    try:
        await submit(doc_id)
    except Exception as exc:
        logger.exception("Analysis failed for document %d.", doc_id)
        await session.rollback()
        await _record_failure(session, doc_id, exc)
    else:
        await record_success(session, doc_id)


async def claim_failed(session: AsyncSession, doc_ids: list[int]) -> list[int]:
    """Reserve the ``failed`` documents of ``doc_ids`` (all if empty) for a manual retry.

    Documents being analyzed or already reserved are left out. Every returned ID
    must be passed to :func:`retry_claimed`, which releases it.
    """
    tracked = DocumentTrackingORM
    stmt = select(tracked.document_id).where(tracked.analysis_status == "failed")
    if doc_ids:
        stmt = stmt.where(tracked.document_id.in_(doc_ids))
    failed = (await session.execute(stmt.order_by(tracked.document_id))).scalars().all()
    # No await from here on, so two requests cannot reserve the same document.
    claimed = [d for d in failed if d not in _running]
    _running.update(claimed)
    return claimed


async def retry_claimed(session: AsyncSession, doc_id: int, submit: Submit) -> None:
    """One more attempt for a ``failed`` document; it stays ``failed`` until it succeeds."""
    try:
        row = await _load(session, doc_id)
        if row is None or row.analysis_status != "failed":
            return
        row.analysis_attempts += 1
        row.last_attempt_at = _now()
        await session.commit()
        await _attempt(session, doc_id, submit)
    finally:
        _running.discard(doc_id)


async def failures(
    session: AsyncSession, limit: int
) -> tuple[int, int, list[DocumentTrackingORM]]:
    """``(waiting for a retry, failed, newest failed rows)``."""
    tracked = DocumentTrackingORM
    count = select(func.count()).select_from(tracked)
    # A first attempt is committed as ``retry`` before it runs: not waiting yet.
    waiting = count.where(
        tracked.analysis_status == "retry", tracked.document_id.not_in(_running)
    )
    failed = tracked.analysis_status == "failed"
    newest = (
        select(tracked)
        .where(failed)
        .order_by(tracked.last_attempt_at.desc(), tracked.document_id.desc())
        .limit(limit)
    )
    return (
        (await session.execute(waiting)).scalar_one(),
        (await session.execute(count.where(failed))).scalar_one(),
        list((await session.execute(newest)).scalars()),
    )


async def record_manual_success(session: AsyncSession, doc_id: int) -> None:
    """A manual analysis is queued: the poller no longer has to retry the document."""
    row = await _load(session, doc_id)
    if row is not None and row.analysis_status in ("retry", "failed"):
        await record_success(session, doc_id)


async def record_success(session: AsyncSession, doc_id: int) -> None:
    """Mark a tracked document as analyzed: its suggestion is in the queue."""
    row = await _load(session, doc_id)
    if row is None:  # tracking was reset meanwhile: start over
        return
    row.analysis_status = "done"
    row.last_analyzed_at = _now()
    row.next_analysis_at = None
    row.last_analysis_error = None
    await session.commit()


async def _record_failure(session: AsyncSession, doc_id: int, exc: Exception) -> None:
    row = await _load(session, doc_id)
    if row is None or row.analysis_status == "done":  # a manual analysis was faster
        return
    if _is_gone(exc, doc_id):
        await session.delete(row)
    else:
        row.last_analysis_error = _describe(exc)
        if row.analysis_attempts >= MAX_ATTEMPTS:
            row.analysis_status = "failed"
            row.next_analysis_at = None
        else:
            row.next_analysis_at = _now() + _pause(row.analysis_attempts)
    await session.commit()


def _is_gone(exc: Exception, doc_id: int) -> bool:
    """True if Paperless no longer has the document (not any other 404)."""
    return (
        isinstance(exc, httpx.HTTPStatusError)
        and exc.response.status_code == httpx.codes.NOT_FOUND
        and exc.request.url.path.endswith(f"/api/documents/{doc_id}/")
    )


def _describe(exc: Exception) -> str:
    """Type and message for ``last_analysis_error``.

    Validation and provider errors can quote the request or the reply, so only
    errors known not to do that keep their message.
    """
    text = type(exc).__name__
    if isinstance(exc, (AnalysisError, httpx.HTTPError, ConnectionError, TimeoutError)):
        # Query strings can carry document values, user info carries credentials.
        text += ": " + re.sub(r"\?[^\s']*|(?<=://)[^/\s']*@", "", str(exc))
    elif isinstance(status := getattr(exc, "status_code", None), int):
        text += f" (HTTP {status})"
    return text[:300]
