"""Suggestion feedback: what is stored on approve/reject and the acceptance rate (D-50)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from backend.approval_queue import ApprovalQueueService
from backend.orm_models import SuggestionFeedbackORM, SuggestionORM
from backend.suggestion_feedback import field_acceptance


def _row(**overrides: Any) -> SuggestionORM:
    values: dict[str, Any] = dict(
        id=str(uuid4()),
        document_id=1,
        status="pending",
        created_at=datetime.now(UTC),
        title="Example title",
        tags=["alpha", "beta"],
        correspondent="Example Ltd.",
        document_type=None,
        storage_path=None,
        custom_fields={"Amount": None},
        llm_provider="openai",
        llm_model="test-model",
        analysis_mode="ocr",
    )
    values.update(overrides)
    return SuggestionORM(**values)


async def _feedback(session: AsyncSession) -> dict[str, SuggestionFeedbackORM]:
    rows = (await session.execute(select(SuggestionFeedbackORM))).scalars().all()
    return {r.field: r for r in rows}


@pytest.fixture
def factory(db_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(bind=db_engine, expire_on_commit=False)


async def _approve(session: AsyncSession, row: SuggestionORM, **kwargs: Any) -> None:
    session.add(row)
    await session.commit()
    svc = ApprovalQueueService(session, None)
    with patch.object(svc, "_patch_paperless", AsyncMock()):
        await svc.approve(UUID(row.id), **kwargs)


async def test_approve_stores_suggested_and_applied_per_field(factory) -> None:
    async with factory() as session:
        await _approve(session, _row(), edits={
            "tags": ["beta", "alpha"],  # same set, other order
            "correspondent": "Other Ltd.",
            "document_type": "Letter",  # added by the user
            "custom_fields": {},  # empty either way
        })
        stored = await _feedback(session)

        assert set(stored) == {"title", "tags", "correspondent", "document_type"}
        assert {f: r.changed for f, r in stored.items()} == {
            "title": False, "tags": False, "correspondent": True, "document_type": True,
        }
        assert stored["correspondent"].suggested == "Example Ltd."
        assert stored["correspondent"].applied == "Other Ltd."
        assert stored["document_type"].suggested is None
        assert {r.outcome for r in stored.values()} == {"approved"}


async def test_a_tag_suggested_twice_and_applied_once_is_no_correction(factory) -> None:
    async with factory() as session:
        await _approve(session, _row(tags=["alpha", "alpha"]), edits={"tags": ["alpha"]})

        assert (await _feedback(session))["tags"].changed is False


async def test_reject_stores_the_suggestion_without_an_applied_value(factory) -> None:
    async with factory() as session:
        row = _row()
        session.add(row)
        await session.commit()
        await ApprovalQueueService(session, None).reject(UUID(row.id))
        stored = await _feedback(session)

        assert set(stored) == {"title", "tags", "correspondent"}
        assert {r.outcome for r in stored.values()} == {"rejected"}
        assert all(r.applied is None and r.changed is None for r in stored.values())
        assert await field_acceptance(session) == {}


@pytest.mark.parametrize(
    ("overrides", "kwargs"),
    [({}, {"change_source": "automation"}), ({"analysis_mode": "grooming"}, {})],
)
async def test_unattended_and_grooming_approvals_record_nothing(factory, overrides, kwargs) -> None:
    async with factory() as session:
        await _approve(session, _row(**overrides), **kwargs)
        assert await _feedback(session) == {}


async def test_swaps_and_superseded_siblings_record_nothing_of_their_own(factory) -> None:
    async with factory() as session:
        swapped, sibling = _row(document_id=2), _row()
        session.add_all([swapped, sibling])
        await session.commit()
        await ApprovalQueueService(session, None).reject(UUID(swapped.id), record_judgment=False)
        assert await _feedback(session) == {}

        approved = _row()
        await _approve(session, approved)
        rows = (await session.execute(select(SuggestionFeedbackORM))).scalars().all()
        assert {r.suggestion_id for r in rows} == {approved.id}


async def test_stats_report_the_share_accepted_unchanged(app_client, factory) -> None:
    async with factory() as session:
        await _approve(session, _row())
        await _approve(session, _row(document_id=2), edits={"title": "Another title"})

    resp = await app_client.get("/api/tracking/stats")

    acceptance = resp.json()["field_acceptance"]
    assert acceptance["title"] == {"reviewed": 2, "unchanged": 1, "rate": 0.5}
    assert acceptance["tags"] == {"reviewed": 2, "unchanged": 2, "rate": 1.0}
    assert "storage_path" not in acceptance
