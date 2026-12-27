"""The suggested document date (D-52): LLM output, queue, approval."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from backend import past_corrections
from backend.approval_queue import ApprovalQueueService
from backend.llm_output import build_output_schema, build_suggestion
from backend.models import MetadataSuggestion
from backend.orm_models import SuggestionFeedbackORM


def _suggestion(parsed: dict[str, Any]) -> MetadataSuggestion:
    return build_suggestion(1, parsed, "openai", "test-model", "ocr", "", "")


@pytest.fixture
def factory(db_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(bind=db_engine, expire_on_commit=False)


async def _no_entities(_kind: str) -> AsyncIterator[list[dict[str, Any]]]:
    yield []


def _paperless() -> AsyncMock:
    client = AsyncMock()
    client.base_url = "http://paperless.example.com"
    client.entity_pages = _no_entities
    return client


def test_the_date_is_an_optional_output_field() -> None:
    schema = build_output_schema()

    assert schema["properties"]["created"]["type"] == "string"
    assert "created" not in schema["required"]


@pytest.mark.parametrize(
    ("answer", "kept"),
    [
        ("2030-01-31", "2030-01-31"),
        (" 2030-01-31 ", "2030-01-31"),
        ("2030-02-30", None),
        ("31.01.2030", None),
        ("20300131", None),
        ("2030-01-31T10:00:00Z", None),
        ("", None),
        (None, None),
        (2030, None),
    ],
)
def test_only_a_calendar_date_is_taken_from_the_model(answer: object, kept: str | None) -> None:
    assert _suggestion({"created": answer}).created == kept


def test_the_api_model_rejects_anything_else() -> None:
    data = _suggestion({}).model_dump()

    with pytest.raises(ValidationError):
        MetadataSuggestion.model_validate(data | {"created": "tomorrow"})


@pytest.mark.parametrize(
    ("edits", "written"),
    [
        (None, "2030-01-31"),
        ({"created": "2030-03-01"}, "2030-03-01"),
        ({"created": None}, None),  # cleared: Paperless keeps its date
        ({"created": ""}, None),
    ],
)
async def test_approval_writes_the_date(factory, edits: dict[str, Any] | None, written: str | None) -> None:
    paperless = _paperless()
    async with factory() as session:
        svc = ApprovalQueueService(session, paperless)
        queued = await svc.enqueue(_suggestion({"created": "2030-01-31"}))
        items, _ = await svc.list(status="pending", page=1, page_size=10)
        assert [s.created for s in items] == ["2030-01-31"]

        approved = await svc.approve(queued.id, edits=edits)

    assert approved.created == written
    _document_id, patch = paperless.patch_document.await_args.args
    assert patch.get("created") == written


async def test_approval_refuses_an_invalid_edited_date(factory) -> None:
    paperless = _paperless()
    async with factory() as session:
        svc = ApprovalQueueService(session, paperless)
        queued = await svc.enqueue(_suggestion({"created": "2030-01-31"}))

        with pytest.raises(ValueError, match="YYYY-MM-DD"):
            await svc.approve(queued.id, edits={"created": "01.03.2030"})

    paperless.patch_document.assert_not_awaited()


async def test_date_corrections_stay_out_of_the_prompt(
    factory, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(past_corrections, "AsyncSessionLocal", factory)
    async with factory() as session:
        session.add(SuggestionFeedbackORM(
            suggestion_id=str(uuid4()), document_id=5, field="created", outcome="approved",
            suggested="2030-01-01", applied="2030-01-02", changed=True, created_at=datetime.now(UTC),
        ))
        await session.commit()
    similar = [past_corrections.SimilarDocument("", "", "", [], {}, "", "", 0.5, 5)]

    with caplog.at_level(logging.WARNING):
        block = await past_corrections.past_corrections_block({"id": 99}, similar, {}, {}, [], [], None)

    assert block == ""
    assert not caplog.records
