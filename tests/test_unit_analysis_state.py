"""Which inbox documents are analyzed, and retries after a failure (D-74)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend import analysis_state
from backend.inbox_monitor import InboxMonitor, Scheduler
from backend.llm_output import AnalysisError
from backend.orm_models import DocumentTrackingORM

_START = datetime(2026, 1, 1, tzinfo=UTC)
_SECOND = timedelta(seconds=1)


class _Clock:
    def __init__(self) -> None:
        self.now = _START

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(analysis_state, "_now", clock)
    return clock


class _Analysis:
    """Raises the queued errors first, then succeeds."""

    def __init__(self, *errors: BaseException) -> None:
        self.errors = list(errors)
        self.calls: list[int] = []

    async def __call__(self, doc_id: int) -> None:
        self.calls.append(doc_id)
        if self.errors:
            raise self.errors.pop(0)


async def _inbox() -> list[int]:
    return [7]


@pytest_asyncio.fixture
async def session(db_engine) -> AsyncIterator[AsyncSession]:
    async with async_sessionmaker(bind=db_engine, expire_on_commit=False)() as session:
        yield session


async def _row(session: AsyncSession) -> DocumentTrackingORM | None:
    return await session.get(DocumentTrackingORM, 7, populate_existing=True)


@pytest.mark.asyncio
async def test_a_row_from_an_embed_does_not_hide_a_new_document(session) -> None:
    session.add(DocumentTrackingORM(document_id=7, first_seen_at=_START, last_embedded_at=_START))
    await session.commit()
    analysis = _Analysis()

    await InboxMonitor(session, _inbox, analysis).poll()

    assert analysis.calls == [7]


@pytest.mark.asyncio
async def test_a_failure_is_retried_after_the_pause(session, clock) -> None:
    analysis = _Analysis(RuntimeError("boom"))
    monitor = InboxMonitor(session, _inbox, analysis)
    batch = Scheduler(session, _inbox, analysis)

    await monitor.poll()
    clock.now += timedelta(minutes=5) - _SECOND
    await monitor.poll()
    await batch.run_batch()
    assert analysis.calls == [7]

    clock.now += _SECOND
    await monitor.poll()

    assert analysis.calls == [7, 7]
    row = await _row(session)
    assert row is not None
    assert (row.analysis_status, row.analysis_attempts) == ("done", 2)
    assert (row.next_analysis_at, row.last_analysis_error) == (None, None)
    assert row.last_analyzed_at is not None


@pytest.mark.asyncio
async def test_five_failures_are_final(session, clock) -> None:
    analysis = _Analysis(*[RuntimeError("boom") for _ in range(6)])
    monitor = InboxMonitor(session, _inbox, analysis)
    await monitor.poll()

    pauses = [timedelta(minutes=5), timedelta(minutes=30), timedelta(hours=2), timedelta(hours=12)]
    for done, pause in enumerate(pauses, start=1):
        clock.now += pause - _SECOND
        await monitor.poll()
        assert len(analysis.calls) == done
        clock.now += _SECOND
        await monitor.poll()
        assert len(analysis.calls) == done + 1

    clock.now += timedelta(days=365)
    await monitor.poll()
    await Scheduler(session, _inbox, analysis).run_batch()

    assert len(analysis.calls) == 5
    row = await _row(session)
    assert row is not None
    assert (row.analysis_status, row.analysis_attempts) == ("failed", 5)
    assert row.next_analysis_at is None


@pytest.mark.asyncio
async def test_the_batch_skips_what_the_poller_analyzed(session) -> None:
    analysis = _Analysis()
    await InboxMonitor(session, _inbox, analysis).poll()

    assert await Scheduler(session, _inbox, analysis).run_batch() == []
    assert analysis.calls == [7]


@pytest.mark.asyncio
async def test_only_the_batch_takes_documents_tracked_before_the_upgrade(session) -> None:
    session.add(DocumentTrackingORM(document_id=7, first_seen_at=_START, analysis_status="seen"))
    await session.commit()
    analysis = _Analysis()

    await InboxMonitor(session, _inbox, analysis).poll()
    assert analysis.calls == []

    await Scheduler(session, _inbox, analysis).run_batch()
    assert analysis.calls == [7]


@pytest.mark.asyncio
async def test_poller_and_batch_at_the_same_time_analyze_once(db_engine, clock) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    calls: list[int] = []

    async def slow(doc_id: int) -> None:
        calls.append(doc_id)
        started.set()
        await release.wait()

    factory = async_sessionmaker(bind=db_engine, expire_on_commit=False)
    async with factory() as first, factory() as second:
        poll = asyncio.create_task(InboxMonitor(first, _inbox, slow).poll())
        await started.wait()
        clock.now += timedelta(days=1)  # the analysis outlasts the pause

        assert await Scheduler(second, _inbox, slow).run_batch() == [[]]

        release.set()
        assert await poll == [7]

    assert calls == [7]
    assert analysis_state._running == set()


@pytest.mark.asyncio
async def test_a_run_that_never_ends_counts_as_an_attempt(session, clock) -> None:
    analysis = _Analysis(*[asyncio.CancelledError() for _ in range(5)])
    monitor = InboxMonitor(session, _inbox, analysis)

    for _ in range(6):
        try:
            await monitor.poll()
        except asyncio.CancelledError:
            pass
        clock.now += timedelta(days=1)

    assert len(analysis.calls) == 5
    assert analysis_state._running == set()
    row = await _row(session)
    assert row is not None
    assert row.analysis_status == "failed"


def _not_found(url: str) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", url)
    return httpx.HTTPStatusError(
        "not found", request=request, response=httpx.Response(404, request=request)
    )


@pytest.mark.asyncio
async def test_a_deleted_document_loses_its_row(session) -> None:
    error = _not_found("http://paperless.test/api/documents/7/")

    await InboxMonitor(session, _inbox, _Analysis(error)).poll()

    assert await _row(session) is None


@pytest.mark.asyncio
async def test_another_404_is_a_failed_attempt(session) -> None:
    error = _not_found("http://llm.test/v1/chat/completions")

    await InboxMonitor(session, _inbox, _Analysis(error)).poll()

    row = await _row(session)
    assert row is not None
    assert row.analysis_status == "retry"


class _ProviderError(Exception):
    status_code = 400


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "stored"), [
    (AnalysisError("The reply is empty."), "AnalysisError: The reply is empty."),
    (
        httpx.ConnectError("refused: http://user:pw@llm.test/v1?query=private"),
        "ConnectError: refused: http://llm.test/v1",
    ),
    (ValueError("invalid literal: 'document text'"), "ValueError"),
    (_ProviderError("rejected input: 'document text'"), "_ProviderError (HTTP 400)"),
    (AnalysisError("x" * 500), "AnalysisError: " + "x" * 285),
])
async def test_the_stored_error(session, error: Exception, stored: str) -> None:
    await InboxMonitor(session, _inbox, _Analysis(error)).poll()

    row = await _row(session)
    assert row is not None
    assert row.last_analysis_error == stored
