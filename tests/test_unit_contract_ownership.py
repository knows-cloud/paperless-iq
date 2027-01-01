"""Which contract values PIQ may overwrite, and what an approval records (D-69). Invented data."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from backend.approval_queue import ApprovalQueueService
from backend.contracts import fields
from backend.contracts.ownership import may_write
from backend.main import _settings_svc
from backend.models import PaperlessIQConfig
from backend.orm_models import ContractFieldWriteORM, SuggestionORM
from backend.paperless_client import PaperlessNGXClient

STRING = {"data_type": "string", "extra_data": None}
DATE = {"data_type": "date", "extra_data": None}
SELECT = {"data_type": "select", "extra_data": {"select_options": [{"id": "x1", "label": "Aktiv"}]}}


@pytest.mark.parametrize(
    ("definition", "current", "recorded", "allowed"),
    [
        # empty, no record: free
        (STRING, "", None, True),
        # empty, record: cleared on purpose
        (STRING, "", "AB-1", False),
        # equals the record: PIQ's
        (STRING, "AB-1", "AB-1", True),
        (DATE, "2099-12-31", "2099-12-31", True),
        (DATE, "2099-12-31T00:00:00Z", "2099-12-31", True),
        (SELECT, "x1", "aktiv", True),  # Paperless holds the ID, the record the label
        # anything else: a human's
        (STRING, "AB-1", None, False),
        (STRING, "ab-1", "AB-1", False),
        (DATE, "2098-01-01", "2099-12-31", False),
        (DATE, "unreadable", "unreadable", False),
        (SELECT, "x1", "inaktiv", False),
        (SELECT, "gone", "aktiv", False),
    ],
)
def test_who_owns_a_field(
    definition: dict[str, Any], current: str, recorded: str | None, allowed: bool
) -> None:
    assert may_write(definition, current, recorded) is allowed


SUGGESTED = {fields.CONTRACT_END: "2099-12-31", fields.STATUS: "aktiv", "Betrag": "1.00"}


@pytest.fixture
def factory(db_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    _settings_svc._config = PaperlessIQConfig(llm_provider="ollama", llm_model="m", contracts_enabled=True)
    return async_sessionmaker(bind=db_engine, expire_on_commit=False)


def _paperless(patch_status: int = 200) -> PaperlessNGXClient:
    """Knows all contract fields and ``Betrag``; the document has no values yet."""
    definitions = [
        {"id": i, "name": name, "data_type": "string"} for i, name in enumerate((*fields.FIELDS, "Betrag"), 1)
    ]

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/custom_fields/"):
            return httpx.Response(200, json={"results": definitions, "next": None})
        if request.url.path.endswith("/tags/"):
            return httpx.Response(200, json={"results": [{"id": 1, "name": "Archive"}], "next": None})
        status = patch_status if request.method == "PATCH" else 200
        return httpx.Response(status, json={"custom_fields": []})

    # A host of its own: the field list is cached per base URL.
    return PaperlessNGXClient(f"http://paperless.test/{uuid4()}", "t", transport=httpx.MockTransport(handle))


async def _approve(
    factory: async_sessionmaker[AsyncSession],
    custom_fields: dict[str, Any] = SUGGESTED,
    patch_status: int = 200,
    **kwargs: Any,
) -> None:
    async with factory() as session:
        row = SuggestionORM(
            id=str(uuid4()), document_id=1, status="pending", created_at=datetime.now(UTC),
            tags=["Archive"], custom_fields=custom_fields,
            llm_provider="ollama", llm_model="m", analysis_mode="ocr",
        )
        session.add(row)
        await session.commit()
        await ApprovalQueueService(session, _paperless(patch_status)).approve(UUID(row.id), **kwargs)


async def _records(factory: async_sessionmaker[AsyncSession]) -> dict[str, tuple[str, str]]:
    async with factory() as session:
        rows = await session.scalars(select(ContractFieldWriteORM))
        return {r.field_name: (r.value, r.source) for r in rows}


@pytest.mark.parametrize("source", ["human", "automation"])
async def test_a_value_approved_as_suggested_is_recorded(factory, source: str) -> None:
    await _approve(factory, change_source=source)

    assert await _records(factory) == {
        fields.CONTRACT_END: ("2099-12-31", source),
        fields.STATUS: ("aktiv", source),
    }


@pytest.mark.parametrize(
    "applied",
    [
        SUGGESTED | {fields.CONTRACT_END: "2098-01-01"},  # changed
        {k: v for k, v in SUGGESTED.items() if k != fields.CONTRACT_END},  # removed
    ],
)
async def test_an_edited_value_loses_its_record(factory, applied: dict[str, Any]) -> None:
    await _approve(factory)

    await _approve(factory, edits={"custom_fields": applied})

    assert set(await _records(factory)) == {fields.STATUS}


@pytest.mark.parametrize("empty", [None, "", " "])
async def test_a_value_emptied_in_review_keeps_its_record(factory, empty: str | None) -> None:
    await _approve(factory)

    await _approve(factory, edits={"custom_fields": SUGGESTED | {fields.CONTRACT_END: empty}})

    assert (await _records(factory))[fields.CONTRACT_END] == ("2099-12-31", "human")


async def test_a_value_added_in_review_is_not_recorded(factory) -> None:
    await _approve(factory, {}, edits={"custom_fields": {fields.RENEWAL: "monatlich"}})

    assert await _records(factory) == {}


async def test_an_option_spelled_as_in_paperless_is_no_edit(factory) -> None:
    await _approve(factory, edits={"custom_fields": {fields.STATUS: "Aktiv"}})

    assert await _records(factory) == {fields.STATUS: ("Aktiv", "human")}


async def test_an_approval_without_the_field_keeps_its_record(factory) -> None:
    await _approve(factory)

    await _approve(factory, {"Betrag": "2.00"})

    assert set(await _records(factory)) == {fields.CONTRACT_END, fields.STATUS}


async def test_a_failed_paperless_write_records_nothing(factory) -> None:
    with pytest.raises(ValueError, match="rejected"):
        await _approve(factory, patch_status=400)

    assert await _records(factory) == {}


async def test_custom_fields_edited_to_null_are_approved(factory) -> None:
    await _approve(factory)

    await _approve(factory, edits={"custom_fields": None})

    assert await _records(factory) == {}
    async with factory() as session:
        assert set(await session.scalars(select(SuggestionORM.status))) == {"approved"}


async def test_module_off_records_nothing(factory) -> None:
    _settings_svc._config = PaperlessIQConfig(llm_provider="ollama", llm_model="m")

    await _approve(factory)

    assert await _records(factory) == {}
