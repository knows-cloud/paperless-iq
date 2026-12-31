"""A cancellation confirmation proposes ``inaktiv`` for its contract (D-72). Invented data only."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from backend.app_state import get_app_state
from backend.contracts import apply, fields, ownership, proposals, store
from backend.contracts.enrich import read_document
from backend.custom_field_values import entity_cache
from backend.database import AsyncSessionLocal
from backend.models import MetadataSuggestion
from backend.orm_models import ContractProposalORM
from backend.paperless_client import PaperlessNGXClient
from backend.scheduler import _make_analysis_callbacks
from backend.settings_service import _settings_svc
from tests.test_unit_contract_enrich import (
    FIELD_IDS,
    POLICY,
    REPLIES,
    _answer,
    _config,
    _database,  # noqa: F401  # autouse fixture
    _document,
    _enricher,
    _Paperless,
    _Provider,
    _reply,
    _suggestion,
)

CONFIRMATION = "Wir bestätigen Ihre Kündigung zum Vertrag AB-1. Er endet am 30.06.2099."
LETTER = "Hiermit kündige ich den Vertrag AB-1."
NEWER_POLICY = "Nachtrag zu Vertrag AB-1. Der Vertrag endet am 31.12.2098."
STATED = {
    "vertragsnummer": _answer("AB-1"),
    "vertragsstatus": _answer("inaktiv", "Wir bestätigen Ihre Kündigung"),
    "vertragsende": _answer("30.06.2099", "endet am 30.06.2099"),
}
TEXTS = REPLIES | {
    CONFIRMATION: _reply(cancelled=True, **STATED),
    LETTER: _reply(vertragsnummer=_answer("AB-1")),
    NEWER_POLICY: _reply(
        vertragsnummer=_answer("AB-1"), vertragsende=_answer("31.12.2098", "endet am 31.12.2098")
    ),
}
STATUS_ID = FIELD_IDS[fields.STATUS]
# Names the contract in Paperless, so it is found without having been analyzed before.
NUMBER = {"field": FIELD_IDS[fields.CONTRACT_NUMBER], "value": "AB-1"}


def _contract(*policy_fields: dict[str, Any], **kwargs: Any) -> _Paperless:
    """A policy (document 1) and, later, the confirmation of its cancellation (document 2)."""
    return _Paperless(
        _document(1, POLICY, custom_fields=[NUMBER, *policy_fields]),
        _document(2, CONFIRMATION, created="2029-06-01"),
        **kwargs,
    )


def _newer_policy(created: str) -> dict[str, Any]:
    return _document(3, NEWER_POLICY, created=created, custom_fields=[NUMBER])


async def _analyze(
    paperless: _Paperless, document_id: int = 2, *, texts: dict[str, str] | None = None, **suggested: Any
) -> MetadataSuggestion:
    suggestion = _suggestion(document_id, custom_fields={}, **suggested)
    return await _enricher(paperless, _Provider(texts or TEXTS))(suggestion)


def _client(paperless: _Paperless) -> PaperlessNGXClient:
    return PaperlessNGXClient("http://paperless.test", "t", transport=httpx.MockTransport(paperless.handle))


async def _rows() -> list[ContractProposalORM]:
    async with AsyncSessionLocal() as db:
        return list(await db.scalars(select(ContractProposalORM)))


async def _row() -> ContractProposalORM:
    (row,) = await _rows()
    return row


def _snapshot(row: ContractProposalORM) -> tuple[Any, ...]:
    return (row.document_id, row.proposed_json, row.status, row.source, row.updated_at)


async def _scan(paperless: _Paperless, *read: int) -> None:
    """What a backfill does: read the documents ``read``, then bring the proposals in line."""
    definitions = {d["name"].casefold(): d for d in paperless.entities["custom_fields"]}
    for document_id in read:
        document = paperless.documents[document_id]
        await read_document(document, definitions, _Provider(TEXTS), _config(), date.today())

    async def fetch(document_id: int) -> dict[str, Any]:
        return paperless.documents[document_id]

    await proposals.generate(definitions, fetch, today=date.today(), stopped=lambda: False)


async def _decide(paperless: _Paperless, decision: str) -> None:
    entity_cache.clear()
    row = await _row()
    async with AsyncSessionLocal() as session:
        if decision == "reject":
            body = apply.DecisionBody(updated_at=row.updated_at)
            await apply.reject(session, row.id, body, actor=None)
        else:
            await apply.accept(
                session, _client(paperless), row.id, apply.AcceptBody(updated_at=row.updated_at),
                actor=None, vector_store=None,
            )


@pytest.mark.asyncio
async def test_a_confirmation_proposes_inaktiv_for_the_contract_document() -> None:
    result = await _analyze(_contract())

    row = await _row()
    assert (row.contract_key, row.document_id, row.status, row.source) == (
        "3:ab1", 1, "pending", "cancellation",
    )
    proposed = proposals.proposed_fields(row)
    assert list(proposed) == [fields.STATUS]  # Vertragsende is not changed
    status = proposed[fields.STATUS]
    assert (status.state, status.value, status.source_document_id) == ("value", "inaktiv", 2)
    assert status.quote == "Wir bestätigen Ihre Kündigung … endet am 30.06.2099"
    assert result.custom_fields == {}  # the confirmation gets no contract fields
    assert result.tags == ["Versicherung"]


@pytest.mark.asyncio
async def test_with_auto_apply_the_contract_document_is_not_written(monkeypatch) -> None:
    monkeypatch.setattr(_settings_svc, "_config", _config(auto_apply=True))
    paperless = _contract()
    patched: list[str] = []
    handle = paperless.handle

    def record(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH":
            patched.append(request.url.path)
        return handle(request)

    paperless.handle = record  # type: ignore[method-assign]

    class Analysis:
        async def analyze(self, document_id: int) -> MetadataSuggestion:
            return await _analyze(paperless, document_id)

    app = FastAPI()
    get_app_state(app).paperless_client = _client(paperless)
    get_app_state(app).manual_analysis_svc = Analysis()  # type: ignore[assignment]
    get_app_state(app).ollama_queue = None
    async with AsyncSessionLocal() as session:
        _, submit = _make_analysis_callbacks(app, session, "test")
        await submit(2)

    assert patched == ["/api/documents/2/"]
    assert (await _row()).status == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("why", [
    "no number", "unknown number", "uncertain status", "no target document", "new correspondent",
])
async def test_an_unidentified_contract_gets_the_tag_and_no_proposal(why: str) -> None:
    changed = {
        "no number": {"vertragsnummer": _answer()},
        "unknown number": {"vertragsnummer": _answer("Vertrag AB-1", "Vertrag AB-1")},
        "uncertain status": {
            "vertragsstatus": {"value": "inaktiv", "confidence": "low", "quote": "Kündigung"}
        },
    }.get(why, {})
    texts = TEXTS | {CONFIRMATION: _reply(cancelled=True, **STATED | changed)}
    paperless = _contract()
    if why == "no target document":
        del paperless.documents[1]
    suggested = {"correspondent": "Example Unknown"} if why == "new correspondent" else {}

    result = await _analyze(paperless, texts=texts, **suggested)

    assert await _rows() == []
    assert result.tags == ["Versicherung", fields.REVIEW_TAG]


@pytest.mark.asyncio
async def test_a_customers_own_letter_does_nothing() -> None:
    paperless = _Paperless(_document(1, POLICY), _document(2, LETTER, created="2029-06-01"))

    result = await _analyze(paperless)

    assert await _rows() == []
    assert result.tags == ["Versicherung"]


@pytest.mark.asyncio
async def test_a_contract_with_a_newer_term_is_not_proposed() -> None:
    paperless = _contract()
    paperless.documents[3] = _newer_policy("2029-09-01")

    result = await _analyze(paperless)

    assert await _rows() == []
    assert result.tags == ["Versicherung"]


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["aktiv", "gekündigt"])
async def test_a_humans_status_is_not_proposed(value: str) -> None:
    result = await _analyze(_contract({"field": STATUS_ID, "value": value}))

    assert await _rows() == []
    assert result.tags == ["Versicherung"]


@pytest.mark.asyncio
async def test_a_status_piq_wrote_is_proposed_to_be_replaced() -> None:
    async with AsyncSessionLocal() as db:
        await ownership.replace_records(
            db, 1, touched=[fields.STATUS], values={fields.STATUS: "aktiv"}, source="human"
        )
        await db.commit()

    await _analyze(_contract(
        {"field": STATUS_ID, "value": "id-aktiv"},
        options={fields.STATUS: ["aktiv", "inaktiv"]},
    ))

    assert json.loads((await _row()).current_json)[fields.STATUS] == "aktiv"


@pytest.mark.asyncio
async def test_a_pending_backfill_proposal_gets_the_status_and_keeps_its_fields() -> None:
    paperless = _contract()
    await _scan(paperless, 1)
    before = proposals.proposed_fields(await _row())
    assert before[fields.STATUS].value == "aktiv"

    await _analyze(paperless)

    row = await _row()
    after = proposals.proposed_fields(row)
    assert (row.source, row.status, row.document_id) == ("cancellation", "pending", 1)
    assert after[fields.STATUS].value == "inaktiv"
    assert {n: f for n, f in after.items() if n != fields.STATUS} == {
        n: f for n, f in before.items() if n != fields.STATUS
    }


@pytest.mark.asyncio
async def test_a_backfill_proposal_for_an_older_document_is_replaced() -> None:
    paperless = _contract()
    await _scan(paperless, 1)
    paperless.documents[3] = _newer_policy("2029-03-01")

    await _analyze(paperless)

    row = await _row()
    assert row.document_id == 3
    assert list(proposals.proposed_fields(row)) == [fields.STATUS]  # nothing of the old document


@pytest.mark.asyncio
async def test_analyzing_the_confirmation_again_changes_nothing() -> None:
    paperless = _contract()
    await _analyze(paperless)
    first = _snapshot(await _row())

    await _analyze(paperless)

    assert _snapshot(await _row()) == first


@pytest.mark.asyncio
async def test_a_rejected_proposal_stays_rejected() -> None:
    paperless = _contract()
    await _analyze(paperless)
    await _decide(paperless, "reject")

    await _analyze(paperless)
    assert (await _row()).status == "rejected"
    # Nor does a scan bring it back while the document holds everything else it would propose.
    paperless.documents[1]["custom_fields"] = [
        {"field": FIELD_IDS[fields.CONTRACT_END], "value": "2099-12-31"},
        {"field": FIELD_IDS[fields.CONTRACT_NUMBER], "value": "AB-1"},
        {"field": STATUS_ID, "value": "aktiv"},
    ]
    async with AsyncSessionLocal() as db:
        await ownership.replace_records(
            db, 1, touched=[fields.STATUS], values={fields.STATUS: "aktiv"}, source="human"
        )
        await db.commit()
    await _scan(paperless)
    assert (await _row()).status == "rejected"


@pytest.mark.asyncio
async def test_accepting_writes_the_status_to_the_contract_document_only() -> None:
    paperless = _contract()
    await _analyze(paperless)

    await _decide(paperless, "accept")

    assert paperless.documents[1]["custom_fields"] == [NUMBER, {"field": STATUS_ID, "value": "inaktiv"}]
    assert paperless.documents[2]["custom_fields"] == []
    await _analyze(paperless)
    assert (await _row()).status == "accepted"


@pytest.mark.asyncio
async def test_a_cancellation_reopens_an_accepted_proposal() -> None:
    paperless = _contract()
    await _scan(paperless, 1)
    await _decide(paperless, "accept")

    await _analyze(paperless)

    row = await _row()
    assert (row.status, row.source, row.decided_at) == ("pending", "cancellation", None)
    assert list(proposals.proposed_fields(row)) == [fields.STATUS]


@pytest.mark.asyncio
async def test_a_scan_that_does_not_see_the_confirmation_keeps_its_question() -> None:
    paperless = _contract()
    await _analyze(paperless)
    await store.delete(2)  # its document type is only suggested: a scan drops it

    await _scan(paperless)

    row = await _row()
    proposed = proposals.proposed_fields(row)
    assert (row.status, row.source) == ("pending", "cancellation")
    assert (proposed[fields.STATUS].value, proposed[fields.STATUS].source_document_id) == ("inaktiv", 2)
    assert proposed[fields.CONTRACT_END].value == "2099-12-31"


@pytest.mark.asyncio
async def test_a_status_already_inaktiv_is_not_proposed() -> None:
    async with AsyncSessionLocal() as db:
        await ownership.replace_records(
            db, 1, touched=[fields.STATUS], values={fields.STATUS: "inaktiv"}, source="human"
        )
        await db.commit()

    await _analyze(_contract({"field": STATUS_ID, "value": "inaktiv"}))

    assert await _rows() == []
