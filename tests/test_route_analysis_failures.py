"""Failed analyses: list them and retry them by hand (D-74)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend import analysis_state, background
from backend.app_state import get_app_state
from backend.database import get_session
from backend.llm_output import AnalysisError
from backend.main import app
from backend.models import MetadataSuggestion, VisionAnalysisResult
from backend.orm_models import DocumentTrackingORM, SuggestionORM, UserPermissionsORM
from backend.paperless_client import PaperlessNGXClient
from backend.permissions import require_perm
from backend.routers.queue import make_router

URL = "/api/tracking/failures"
RETRY_URL = f"{URL}/retry"
_START = datetime(2026, 1, 1, tzinfo=UTC)


def _suggestion(doc_id: int) -> MetadataSuggestion:
    return MetadataSuggestion(
        id=uuid4(),
        document_id=doc_id,
        status="pending",
        created_at=_START,
        title="Test Invoice",
        tags=["invoice"],
        llm_provider="openai",
        llm_model="test-model",
        analysis_mode="ocr",
        prompt_used="",
        raw_llm_response="",
    )


def _row(doc_id: int, status: str, hours: int = 0, attempts: int = 5) -> DocumentTrackingORM:
    return DocumentTrackingORM(
        document_id=doc_id,
        first_seen_at=_START,
        analysis_status=status,
        analysis_attempts=attempts,
        last_attempt_at=_START + timedelta(hours=hours),
        last_analysis_error="AnalysisError: old",
    )


@pytest.fixture
def sessions(db_engine, monkeypatch) -> async_sessionmaker[AsyncSession]:
    factory = async_sessionmaker(bind=db_engine, expire_on_commit=False)
    for module in ("backend.scheduler", "backend.routers.documents", "backend.routers.queue"):
        monkeypatch.setattr(f"{module}.AsyncSessionLocal", factory)
    return factory


@pytest_asyncio.fixture
async def rows(sessions) -> None:
    async with sessions() as session:
        session.add_all(
            [
                _row(1, "failed", hours=1),
                _row(2, "failed", hours=2),
                _row(3, "retry", attempts=2),
                _row(4, "done"),
            ]
        )
        await session.commit()


def _paperless(monkeypatch, *, down: bool = False) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if down:
            raise httpx.ConnectError("refused", request=request)
        ids = [int(i) for i in request.url.params.get("id__in", "").split(",") if i]
        return httpx.Response(200, json={"results": [{"id": i, "title": f"Doc {i}"} for i in ids]})

    client = PaperlessNGXClient(
        "http://paperless.test", "token", transport=httpx.MockTransport(handler)
    )
    monkeypatch.setattr(app.state, "paperless_client", client, raising=False)


def _manual_service(monkeypatch) -> AsyncMock:
    _paperless(monkeypatch)
    service = AsyncMock()
    service.analyze.side_effect = lambda document_id, **_: _suggestion(document_id)
    monkeypatch.setattr(app.state, "manual_analysis_svc", service, raising=False)
    return service


async def _retry(client: httpx.AsyncClient, ids: list[int] | None = None) -> int:
    response = await client.post(RETRY_URL, json=None if ids is None else {"document_ids": ids})
    assert response.status_code == 200
    await asyncio.gather(*background._tasks)
    return response.json()["started"]


async def _tracked(sessions, doc_id: int) -> DocumentTrackingORM:
    async with sessions() as session:
        row = await session.get(DocumentTrackingORM, doc_id)
        assert row is not None
        return row


@pytest.mark.asyncio
async def test_list_has_the_newest_first_with_titles(app_client, rows, monkeypatch) -> None:
    _paperless(monkeypatch)

    body = (await app_client.get(URL)).json()

    assert body["retrying"] == 1
    assert body["failed_total"] == 2
    assert [d["document_id"] for d in body["failed"]] == [2, 1]
    assert body["failed"][0] == {
        "document_id": 2,
        "title": "Doc 2",
        "attempts": 5,
        "error": "AnalysisError: old",
        "last_attempt_at": "2026-01-01T02:00:00Z",
    }


@pytest.mark.asyncio
async def test_list_stops_at_100_entries(app_client, sessions, monkeypatch) -> None:
    async with sessions() as session:
        session.add_all([_row(i, "failed", hours=i) for i in range(1, 103)])
        await session.commit()

    body = (await app_client.get(URL)).json()

    assert body["failed_total"] == 102
    assert len(body["failed"]) == 100
    assert body["failed"][0]["document_id"] == 102


@pytest.mark.asyncio
async def test_list_loads_without_titles_when_paperless_is_down(
    app_client, rows, monkeypatch
) -> None:
    _paperless(monkeypatch, down=True)

    body = (await app_client.get(URL)).json()

    assert [(d["document_id"], d["title"]) for d in body["failed"]] == [(2, None), (1, None)]


@pytest.mark.asyncio
async def test_a_first_analysis_in_progress_is_not_waiting(app_client, rows) -> None:
    analysis_state._running.add(3)

    assert (await app_client.get(URL)).json()["retrying"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("permission", "listing", "retry"),
    [
        (None, 403, 403),
        ("can_view_queue", 200, 403),
        ("can_approve", 200, 403),
        ("can_analyze", 403, 200),
    ],
)
async def test_permissions(
    db_engine, monkeypatch, permission: str | None, listing: int, retry: int
) -> None:
    monkeypatch.setattr("backend.permissions._is_auth_required", lambda: True)
    factory = async_sessionmaker(bind=db_engine, expire_on_commit=False)
    async with factory() as session:
        user = UserPermissionsORM(username="user", can_access=True)
        if permission:
            setattr(user, permission, True)
        session.add(user)
        await session.commit()

    async def _session():
        async with factory() as session:
            yield session

    limited = FastAPI()

    @limited.middleware("http")
    async def _login(request: Request, call_next):
        request.state.user = "user"
        return await call_next(request)

    limited.include_router(make_router(require_perm))
    limited.dependency_overrides[get_session] = _session
    get_app_state(limited).paperless_client = AsyncMock()
    get_app_state(limited).manual_analysis_svc = AsyncMock()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=limited), base_url="http://test"
    ) as client:
        assert (await client.get(URL)).status_code == listing
        assert (await client.post(RETRY_URL)).status_code == retry


@pytest.mark.asyncio
async def test_retry_success(app_client, sessions, rows, monkeypatch) -> None:
    service = _manual_service(monkeypatch)

    assert await _retry(app_client, [1]) == 1

    service.analyze.assert_awaited_once_with(1)
    row = await _tracked(sessions, 1)
    assert (row.analysis_status, row.last_analysis_error) == ("done", None)
    async with sessions() as session:
        queued = (await session.execute(SuggestionORM.__table__.select())).all()
    assert [s.document_id for s in queued] == [1]
    assert not analysis_state._running


@pytest.mark.asyncio
async def test_retry_failure_is_one_attempt(app_client, sessions, rows, monkeypatch) -> None:
    service = _manual_service(monkeypatch)
    service.analyze.side_effect = AnalysisError("new reason")

    assert await _retry(app_client, [1]) == 1

    service.analyze.assert_awaited_once()
    row = await _tracked(sessions, 1)
    assert row.analysis_status == "failed"
    assert row.analysis_attempts == 6
    assert row.next_analysis_at is None
    assert row.last_analysis_error == "AnalysisError: new reason"
    assert row.last_attempt_at is not None and row.last_attempt_at.year > _START.year
    assert not analysis_state._running


@pytest.mark.asyncio
@pytest.mark.parametrize("ids", [None, []])
async def test_retry_all(app_client, sessions, rows, monkeypatch, ids) -> None:
    service = _manual_service(monkeypatch)

    assert await _retry(app_client, ids) == 2

    assert [c.args for c in service.analyze.await_args_list] == [(1,), (2,)]


@pytest.mark.asyncio
async def test_retry_ignores_what_is_not_failed_or_already_running(
    app_client, rows, monkeypatch
) -> None:
    service = _manual_service(monkeypatch)
    analysis_state._running.add(2)

    assert await _retry(app_client, [2, 3, 4, 99]) == 0

    service.analyze.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_second_retry_does_not_start_the_same_documents(
    app_client, rows, monkeypatch
) -> None:
    service = _manual_service(monkeypatch)
    release = asyncio.Event()

    async def _slow(document_id: int) -> MetadataSuggestion:
        await release.wait()
        return _suggestion(document_id)

    service.analyze.side_effect = _slow

    first = await app_client.post(RETRY_URL)
    second = await app_client.post(RETRY_URL)
    release.set()
    await asyncio.gather(*background._tasks)

    assert (first.json()["started"], second.json()["started"]) == (2, 0)
    assert service.analyze.await_count == 2


@pytest.mark.asyncio
async def test_retry_without_analysis_service_is_503(app_client, rows) -> None:
    assert (await app_client.post(RETRY_URL)).status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "retry"])
@pytest.mark.parametrize("route", ["analyze", "vision", "reanalyze", "reanalyze-all"])
async def test_a_manual_analysis_marks_the_document_done(
    app_client, sessions, monkeypatch, route: str, status: str
) -> None:
    service = _manual_service(monkeypatch)
    service.analyze_vision.return_value = VisionAnalysisResult(
        suggestion=_suggestion(1), page_count=1
    )
    old = _suggestion(1)
    async with sessions() as session:
        session.add(_row(1, status))
        session.add(
            SuggestionORM(
                id=str(old.id),
                document_id=1,
                status="pending",
                created_at=_START,
                llm_provider="openai",
                llm_model="test-model",
                analysis_mode="ocr",
            )
        )
        await session.commit()

    if route == "analyze":
        response = await app_client.post("/api/analyze", json={"document_id": 1})
    elif route == "vision":
        response = await app_client.post("/api/analyze/vision", json={"document_id": 1})
    elif route == "reanalyze":
        response = await app_client.post("/api/queue/reanalyze", json={"suggestion_id": str(old.id)})
    else:
        response = await app_client.post("/api/queue/reanalyze-all")
    assert response.status_code == 200
    await asyncio.gather(*background._tasks)

    row = await _tracked(sessions, 1)
    assert (row.analysis_status, row.last_analysis_error) == ("done", None)
    assert (await app_client.get(URL)).json()["failed"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [None, "seen"])
async def test_a_manual_analysis_leaves_other_rows_alone(
    app_client, sessions, monkeypatch, status: str | None
) -> None:
    _manual_service(monkeypatch)
    async with sessions() as session:
        session.add(DocumentTrackingORM(document_id=1, first_seen_at=_START, analysis_status=status))
        await session.commit()

    assert (await app_client.post("/api/analyze", json={"document_id": 1})).status_code == 200

    assert (await _tracked(sessions, 1)).analysis_status == status


@pytest.mark.asyncio
async def test_a_late_failure_does_not_undo_a_manual_success(sessions) -> None:
    async with sessions() as session:
        session.add(_row(1, "retry", attempts=4))
        await session.commit()

    async def _fails_after_a_manual_success(doc_id: int) -> None:
        async with sessions() as other:
            await analysis_state.record_manual_success(other, doc_id)
        raise AnalysisError("late")

    async with sessions() as session:
        row = await session.get(DocumentTrackingORM, 1)
        assert row is not None
        row.last_attempt_at = None
        await session.commit()
        await analysis_state.analyze_document(
            session, 1, _fails_after_a_manual_success, include_seen=False
        )

    row = await _tracked(sessions, 1)
    assert (row.analysis_status, row.last_analysis_error) == ("done", None)
    assert row.last_attempt_at is not None
