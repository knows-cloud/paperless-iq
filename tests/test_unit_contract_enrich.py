"""The contract fields a document's suggestion gets on analysis (D-68). Invented data only."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.approval_queue import ApprovalQueueService
from backend.contracts import fields, ownership, store
from backend.contracts.enrich import ContractEnricher
from backend.contracts.selection import ContractDocument
from backend.contracts.terms import ABSENT
from backend.custom_field_values import entity_cache
from backend.database import AsyncSessionLocal
from backend.manual_analysis import ManualAnalysisService
from backend.models import MetadataSuggestion, PaperlessIQConfig, VisionAnalysisResult
from backend.orm_models import Base
from backend.paperless_client import PaperlessNGXClient
from backend.settings_service import _settings_svc

CONTRACT_TYPE, OTHER_TYPE, CORRESPONDENT = 5, 6, 3
FIELD_IDS = {name: i for i, name in enumerate(fields.FIELDS, 1)}
NUMBER_ID = FIELD_IDS[fields.CONTRACT_NUMBER]
POLICY = "Versicherungsschein. Vertragsnummer AB-1. Der Vertrag endet am 31.12.2099."
INVOICE = "Beitragsrechnung zu Vertragsnummer ab 1. Kündigungsfrist: 3 Monate."


def _answer(value: str = "", quote: str = "") -> dict[str, str]:
    return {"value": value, "confidence": "high", "quote": quote or value}


def _reply(*, cancelled: bool = False, **answers: dict[str, str]) -> str:
    keys = ("vertragsende", "kuendigungsfrist", "verlaengerung", "vertragsnummer", "vertragsstatus")
    return json.dumps(
        {key: answers.get(key, _answer()) for key in keys} | {"cancellation_confirmation": cancelled}
    )


REPLIES = {
    POLICY: _reply(
        vertragsende=_answer("31.12.2099", "endet am 31.12.2099"), vertragsnummer=_answer("AB-1")
    ),
    INVOICE: _reply(
        kuendigungsfrist=_answer("3 Monate", "Kündigungsfrist: 3 Monate"),
        vertragsnummer=_answer("ab 1"),
    ),
}


class _Provider:
    def __init__(self, replies: dict[str, str]) -> None:
        self.replies = replies
        self.read: list[str] = []

    async def complete(self, prompt: str, *_: Any, **__: Any) -> str:
        text = next(text for text in self.replies if prompt.endswith(text))
        self.read.append(text)
        return self.replies[text]


def _document(document_id: int, content: str, **kwargs: Any) -> dict[str, Any]:
    return {
        "id": document_id, "content": content, "correspondent": CORRESPONDENT,
        "document_type": CONTRACT_TYPE, "created": "2029-01-01", "tags": [], "custom_fields": [],
    } | kwargs


class _Paperless:
    def __init__(
        self,
        *documents: dict[str, Any],
        field_names: tuple[str, ...] = fields.FIELDS,
        options: dict[str, list[str]] | None = None,  # these fields are select fields
    ) -> None:
        self.documents = {d["id"]: d for d in documents}
        self.searched: list[str] = []
        select = {
            name: {
                "data_type": "select",
                "extra_data": {"select_options": [{"id": f"id-{x}", "label": x} for x in labels]},
            }
            for name, labels in (options or {}).items()
        }
        definitions = [
            {"id": FIELD_IDS[name], "name": name, "data_type": "string", "extra_data": None}
            | select.get(name, {})
            for name in field_names
        ]
        self.entities = {
            "custom_fields": definitions,
            "document_types": [{"id": CONTRACT_TYPE, "name": "Vertrag"}, {"id": OTHER_TYPE, "name": "Brief"}],
            "correspondents": [{"id": CORRESPONDENT, "name": "Example Insurance"}],
            "tags": [{"id": 1, "name": "Versicherung"}],
            "storage_paths": [],
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")[1:]
        if parts == ["documents"]:
            if query := request.url.params.get("custom_field_query"):
                self.searched.append(json.loads(query)[2])
            correspondent = int(request.url.params["correspondent__id"])
            found = [d for d in self.documents.values() if d["correspondent"] == correspondent]
            return httpx.Response(200, json={"results": found, "next": None})
        if parts[0] == "documents":
            if request.method == "PATCH":
                self.documents[int(parts[1])] |= json.loads(request.content)
            document = self.documents.get(int(parts[1]))
            return httpx.Response(200, json=document) if document else httpx.Response(404)
        return httpx.Response(200, json={"results": self.entities[parts[0]], "next": None})


@pytest_asyncio.fixture(autouse=True)
async def _database(tmp_path, _no_real_database):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'piq.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    AsyncSessionLocal.configure(bind=engine)
    yield
    await engine.dispose()


def _config(**kwargs: Any) -> PaperlessIQConfig:
    return PaperlessIQConfig(
        llm_provider="ollama", llm_model="m",
        **{"contracts_enabled": True, "contract_document_type_ids": [CONTRACT_TYPE]} | kwargs,
    )


def _enricher(
    paperless: _Paperless, provider: Any, config: PaperlessIQConfig | None = None
) -> ContractEnricher:
    client = PaperlessNGXClient("http://paperless.test", "t", transport=httpx.MockTransport(paperless.handle))
    return ContractEnricher(lambda: config or _config(), {"ollama": provider}, client)


def _suggestion(document_id: int = 1, **kwargs: Any) -> MetadataSuggestion:
    """As the general analysis leaves it: with a guess at a contract field."""
    values: dict[str, Any] = {
        "tags": ["Versicherung"],
        "custom_fields": {fields.CONTRACT_END: "2001-01-01", "Betrag": "1.00"},
        "confidence_json": json.dumps({"title": "low", f"cf:{fields.CONTRACT_END}": "high"}),
        "evidence_json": json.dumps({f"cf:{fields.CONTRACT_END}": "guess"}),
    } | kwargs
    return MetadataSuggestion(
        id=uuid4(), document_id=document_id, status="pending", created_at="2029-01-01T00:00:00Z",
        llm_provider="ollama", llm_model="m", analysis_mode="ocr", prompt_used="", raw_llm_response="",
        **values,
    )


@pytest.mark.asyncio
async def test_a_contract_gets_its_fields_with_rating_and_quote() -> None:
    result = await _enricher(_Paperless(_document(1, POLICY)), _Provider(REPLIES))(_suggestion())

    assert result.custom_fields == {
        "Betrag": "1.00",
        fields.CONTRACT_END: "2099-12-31",
        fields.CONTRACT_NUMBER: "AB-1",
        fields.STATUS: "aktiv",
    }
    assert result.tags == ["Versicherung"]
    assert json.loads(result.confidence_json or "") == {
        "title": "low",
        f"cf:{fields.CONTRACT_END}": "high",
        f"cf:{fields.CONTRACT_NUMBER}": "high",
        f"cf:{fields.STATUS}": "high",
    }
    assert json.loads(result.evidence_json or "") == {
        f"cf:{fields.CONTRACT_END}": "endet am 31.12.2099",
        f"cf:{fields.CONTRACT_NUMBER}": "AB-1",
    }


@pytest.mark.asyncio
async def test_an_uncertain_field_gets_the_tag_and_no_value() -> None:
    unsure = _reply(vertragsende={"value": "31.12.2099", "confidence": "low", "quote": "31.12.2099"})

    result = await _enricher(_Paperless(_document(1, POLICY)), _Provider({POLICY: unsure}))(_suggestion())

    assert result.custom_fields == {"Betrag": "1.00"}
    assert result.tags == ["Versicherung", fields.REVIEW_TAG]


@pytest.mark.asyncio
async def test_a_value_on_the_document_is_left_alone() -> None:
    held = [{"field": FIELD_IDS[fields.CONTRACT_END], "value": "2040-01-01"}]
    paperless = _Paperless(_document(1, POLICY, custom_fields=held))

    result = await _enricher(paperless, _Provider(REPLIES))(_suggestion())

    assert fields.CONTRACT_END not in result.custom_fields
    assert fields.CONTRACT_NUMBER in result.custom_fields


@pytest.mark.asyncio
async def test_reanalysis_replaces_its_own_value_but_not_a_humans(monkeypatch) -> None:
    monkeypatch.setattr(_settings_svc, "_config", _config())
    paperless = _Paperless(_document(1, POLICY), options={fields.STATUS: ["Aktiv", "inaktiv"]})
    client = PaperlessNGXClient("http://paperless.test", "t", transport=httpx.MockTransport(paperless.handle))
    provider = _Provider(dict(REPLIES))
    enrich = _enricher(paperless, provider)

    async with AsyncSessionLocal() as session:
        queue = ApprovalQueueService(session, client)
        first = await queue.enqueue(await enrich(_suggestion(custom_fields={})))
        await queue.approve(first.id, change_source="automation")
    held = {e["field"]: e["value"] for e in paperless.documents[1]["custom_fields"]}
    assert held[FIELD_IDS[fields.STATUS]] == "id-Aktiv"

    provider.replies[POLICY] = _reply(
        vertragsende=_answer("31.12.2099", "endet am 31.12.2099"), vertragsnummer=_answer("AB-1")
    )
    again = await enrich(_suggestion(custom_fields={}))

    assert again.custom_fields == {
        fields.CONTRACT_END: "2099-12-31",
        fields.CONTRACT_NUMBER: "AB-1",
        fields.STATUS: "aktiv",
    }

    by_id = {e["field"]: e for e in paperless.documents[1]["custom_fields"]}
    by_id[FIELD_IDS[fields.CONTRACT_END]]["value"] = "2040-01-01"  # changed by hand
    by_id[FIELD_IDS[fields.STATUS]]["value"] = None  # cleared by hand

    after = await enrich(_suggestion(custom_fields={}))

    assert after.custom_fields == {fields.CONTRACT_NUMBER: "AB-1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("suggested", [None, "Brief", "A new type"])
async def test_other_document_types_cost_no_llm_call(suggested: str | None) -> None:
    provider = _Provider(REPLIES)
    current = OTHER_TYPE if suggested is None else CONTRACT_TYPE
    paperless = _Paperless(_document(1, POLICY, document_type=current))

    result = await _enricher(paperless, provider)(_suggestion(document_type=suggested))

    assert provider.read == []
    assert result.custom_fields == {"Betrag": "1.00"}


@pytest.mark.asyncio
async def test_module_off_leaves_the_suggestion_as_it_is() -> None:
    provider, suggestion = _Provider(REPLIES), _suggestion()
    enricher = _enricher(_Paperless(_document(1, POLICY)), provider, _config(contracts_enabled=False))

    assert await enricher(suggestion) is suggestion
    assert provider.read == []


@pytest.mark.asyncio
async def test_a_failure_returns_the_suggestion_without_contract_values(caplog) -> None:
    provider = _Provider({POLICY: "no JSON"})

    result = await _enricher(_Paperless(_document(1, POLICY)), provider)(_suggestion())

    assert result.custom_fields == {"Betrag": "1.00"}
    assert result.tags == ["Versicherung"]
    assert "Contract fields failed for document 1" in caplog.text


@pytest.mark.asyncio
async def test_a_field_missing_in_paperless_is_skipped_with_one_warning(caplog) -> None:
    paperless = _Paperless(_document(1, POLICY), field_names=(fields.CONTRACT_NUMBER,))

    with caplog.at_level(logging.WARNING):
        result = await _enricher(paperless, _Provider(REPLIES))(_suggestion())

    assert result.custom_fields == {"Betrag": "1.00", fields.CONTRACT_NUMBER: "AB-1"}
    assert [r for r in caplog.records if "missing in Paperless" in r.message].__len__() == 1


@pytest.mark.asyncio
async def test_terms_are_collected_across_the_documents_of_a_contract() -> None:
    number = [{"field": NUMBER_ID, "value": "AB-1"}]
    paperless = _Paperless(
        _document(1, POLICY), _document(2, INVOICE, created="2029-06-01", custom_fields=number)
    )
    provider = _Provider(REPLIES)
    enricher = _enricher(paperless, provider)

    policy = await enricher(_suggestion(1))
    invoice = await enricher(_suggestion(2))

    assert policy.custom_fields[fields.NOTICE_PERIOD] == "3 Monate"
    assert f"cf:{fields.NOTICE_PERIOD}" not in json.loads(policy.evidence_json or "")
    assert invoice.custom_fields == {"Betrag": "1.00"}
    # The invoice was read once for the policy and once when analyzed itself; the policy was
    # only read when analyzed: for the invoice its stored result is used.
    assert provider.read == [POLICY, INVOICE, INVOICE]


@pytest.mark.asyncio
async def test_a_deleted_or_moved_document_no_longer_counts() -> None:
    paperless = _Paperless(_document(1, POLICY), _document(2, INVOICE))
    enricher = _enricher(paperless, _Provider(REPLIES))
    await enricher(_suggestion(2))

    paperless.documents[2]["correspondent"] = None
    moved = await enricher(_suggestion(1))
    del paperless.documents[2]
    deleted = await enricher(_suggestion(1))

    assert fields.NOTICE_PERIOD not in moved.custom_fields
    assert fields.NOTICE_PERIOD not in deleted.custom_fields
    assert fields.CONTRACT_END in deleted.custom_fields


@pytest.mark.asyncio
async def test_without_a_number_a_second_contract_document_makes_the_terms_unclear() -> None:
    text = "Der Vertrag endet am 31.12.2099."
    provider = _Provider({text: _reply(vertragsende=_answer("31.12.2099", "endet am 31.12.2099"))})
    paperless = _Paperless(_document(1, text))

    alone = await _enricher(paperless, provider)(_suggestion())
    paperless.documents[2] = _document(2, "Nachtrag")
    ambiguous = await _enricher(paperless, provider)(_suggestion())

    assert alone.custom_fields[fields.CONTRACT_END] == "2099-12-31"
    assert ambiguous.custom_fields == {"Betrag": "1.00"}
    assert fields.REVIEW_TAG in ambiguous.tags


def _numbered(number: str) -> list[dict[str, Any]]:
    return [{"field": NUMBER_ID, "value": number}]


@pytest.mark.asyncio
async def test_the_number_on_the_document_wins_over_the_one_in_the_text() -> None:
    # Both texts print the same customer number; the user corrected the fields.
    first = "Police A. Nummer K-9. Der Vertrag endet am 31.12.2099."
    second = "Police B. Nummer K-9. Endet am 31.12.2098. Kündigungsfrist: 3 Monate."
    provider = _Provider({
        first: _reply(
            vertragsende=_answer("31.12.2099", "endet am 31.12.2099"), vertragsnummer=_answer("K-9")
        ),
        second: _reply(
            vertragsende=_answer("31.12.2098", "Endet am 31.12.2098"),
            kuendigungsfrist=_answer("3 Monate", "Kündigungsfrist: 3 Monate"),
            vertragsnummer=_answer("K-9"),
        ),
    })
    paperless = _Paperless(
        _document(1, first, created="2029-06-01", custom_fields=_numbered("C-1")),
        _document(2, second, custom_fields=_numbered("C-2")),
    )
    enricher = _enricher(paperless, provider)

    one = await enricher(_suggestion(1))
    two = await enricher(_suggestion(2))

    assert fields.NOTICE_PERIOD not in one.custom_fields
    assert one.custom_fields[fields.CONTRACT_END] == "2099-12-31"
    assert two.custom_fields[fields.CONTRACT_END] == "2098-12-31"
    assert two.custom_fields[fields.NOTICE_PERIOD] == "3 Monate"
    assert paperless.searched == ["C-1", "C-2"]


@pytest.mark.asyncio
async def test_a_number_on_the_document_is_enough_to_name_the_contract() -> None:
    text = "Der Vertrag endet am 31.12.2099."
    provider = _Provider({text: _reply(vertragsende=_answer("31.12.2099", "endet am 31.12.2099"))})
    paperless = _Paperless(
        _document(1, text, custom_fields=_numbered("C-1")),
        _document(2, "Nachtrag", custom_fields=_numbered("C-2")),
    )
    provider.replies["Nachtrag"] = _reply()

    result = await _enricher(paperless, provider)(_suggestion())

    assert result.custom_fields[fields.CONTRACT_END] == "2099-12-31"
    assert fields.REVIEW_TAG not in result.tags


@pytest.mark.asyncio
async def test_parallel_saves_of_one_document_both_succeed(monkeypatch) -> None:
    document = ContractDocument(
        document_id=1, correspondent_id=CORRESPONDENT, number="ab1", document_date=None,
        terms=dict.fromkeys(fields.FIELDS, ABSENT), cancellation=False,
    )
    merge, both, calls = AsyncSession.merge, asyncio.Event(), []

    async def merge_in_step(session: AsyncSession, row: Any) -> Any:
        """Both look for the row before either inserts it."""
        merged = await merge(session, row)
        calls.append(row)
        if len(calls) >= 2:
            both.set()
        await both.wait()
        return merged

    monkeypatch.setattr(AsyncSession, "merge", merge_in_step)

    await asyncio.gather(*(store.save(document, text_hash="h") for _ in range(2)))

    assert await store.ids_with_number("ab1") == [1]


@pytest.mark.asyncio
async def test_a_database_error_is_logged_without_its_parameters(monkeypatch, caplog) -> None:
    error = IntegrityError("INSERT", {"extraction_json": "quoted text"}, Exception("boom"))
    monkeypatch.setattr(store, "save", AsyncMock(side_effect=error))

    result = await _enricher(_Paperless(_document(1, POLICY)), _Provider(REPLIES))(_suggestion())

    assert result.custom_fields == {"Betrag": "1.00"}
    assert "IntegrityError" in caplog.text
    assert "quoted text" not in caplog.text


async def _approve_analysis(paperless: _Paperless, *, connected: bool = True) -> None:
    """Analyze document 1 and approve the result, with the field list read anew."""
    entity_cache.clear()
    client = PaperlessNGXClient("http://paperless.test", "t", transport=httpx.MockTransport(paperless.handle))
    suggestion = await _enricher(paperless, _Provider(REPLIES))(_suggestion(custom_fields={}))
    async with AsyncSessionLocal() as session:
        queue = ApprovalQueueService(session, client if connected else None)
        await queue.approve((await queue.enqueue(suggestion)).id)


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["field list fails", "field unknown", "option missing", "no client"])
async def test_a_value_the_approval_did_not_write_is_suggested_again(monkeypatch, broken: str) -> None:
    monkeypatch.setattr(_settings_svc, "_config", _config())
    paperless = _Paperless(_document(1, POLICY), options={fields.STATUS: ["aktiv"]})
    suggestion = await _enricher(paperless, _Provider(REPLIES))(_suggestion(custom_fields={}))
    definitions = paperless.entities["custom_fields"]
    status = next(d for d in definitions if d["name"] == fields.STATUS)

    def handle(request: httpx.Request) -> httpx.Response:
        if broken == "field list fails" and request.url.path.endswith("/custom_fields/"):
            return httpx.Response(503)
        return paperless.handle(request)

    if broken == "field unknown":
        paperless.entities["custom_fields"] = [d for d in definitions if d is not status]
    if broken == "option missing":
        paperless.entities["custom_fields"] = [
            d | {"extra_data": {"select_options": []}} if d is status else d for d in definitions
        ]
    client = PaperlessNGXClient("http://paperless.test", "t", transport=httpx.MockTransport(handle))
    async with AsyncSessionLocal() as session:
        queue = ApprovalQueueService(session, None if broken == "no client" else client)
        await queue.approve((await queue.enqueue(suggestion)).id)
    paperless.entities["custom_fields"] = definitions

    assert fields.STATUS not in await ownership.written(1)
    again = await _enricher(paperless, _Provider(REPLIES))(_suggestion(custom_fields={}))
    assert again.custom_fields[fields.STATUS] == "aktiv"


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["field unknown", "no client"])
async def test_a_skipped_field_keeps_its_earlier_record(monkeypatch, broken: str) -> None:
    monkeypatch.setattr(_settings_svc, "_config", _config())
    paperless = _Paperless(_document(1, POLICY))
    await _approve_analysis(paperless)
    earlier = await ownership.written(1)

    if broken == "field unknown":
        paperless.entities["custom_fields"] = [
            d for d in paperless.entities["custom_fields"] if d["name"] != fields.STATUS
        ]
    await _approve_analysis(paperless, connected=broken != "no client")

    assert earlier[fields.STATUS] == "aktiv"
    assert await ownership.written(1) == earlier


@pytest.mark.asyncio
async def test_a_value_emptied_in_review_is_not_suggested_again(monkeypatch) -> None:
    monkeypatch.setattr(_settings_svc, "_config", _config())
    paperless = _Paperless(_document(1, POLICY))
    await _approve_analysis(paperless)
    client = PaperlessNGXClient("http://paperless.test", "t", transport=httpx.MockTransport(paperless.handle))
    suggestion = await _enricher(paperless, _Provider(REPLIES))(_suggestion(custom_fields={}))

    async with AsyncSessionLocal() as session:
        queue = ApprovalQueueService(session, client)
        edited = suggestion.custom_fields | {fields.CONTRACT_END: None}
        await queue.approve((await queue.enqueue(suggestion)).id, edits={"custom_fields": edited})
    again = await _enricher(paperless, _Provider(REPLIES))(_suggestion(custom_fields={}))

    assert fields.CONTRACT_END in suggestion.custom_fields
    assert fields.CONTRACT_END not in again.custom_fields


@pytest.mark.asyncio
async def test_a_value_sent_as_null_loses_its_record(monkeypatch) -> None:
    """The option is gone by the time of the approval: Paperless is emptied, not by a human."""
    monkeypatch.setattr(_settings_svc, "_config", _config())
    paperless = _Paperless(_document(1, POLICY), options={fields.STATUS: ["aktiv"]})
    await _approve_analysis(paperless)
    suggestion = await _enricher(paperless, _Provider(REPLIES))(_suggestion(custom_fields={}))
    next(
        d for d in paperless.entities["custom_fields"] if d["name"] == fields.STATUS
    )["extra_data"]["select_options"] = []
    entity_cache.clear()

    client = PaperlessNGXClient("http://paperless.test", "t", transport=httpx.MockTransport(paperless.handle))
    async with AsyncSessionLocal() as session:
        queue = ApprovalQueueService(session, client)
        await queue.approve((await queue.enqueue(suggestion)).id)

    assert set(await ownership.written(1)) == {fields.CONTRACT_END, fields.CONTRACT_NUMBER}


@pytest.mark.asyncio
@pytest.mark.parametrize("offered", [["Aktiv", "inaktiv"], ["inaktiv"]])
async def test_a_select_field_needs_the_option(offered: list[str], caplog) -> None:
    paperless = _Paperless(_document(1, POLICY), options={fields.STATUS: offered})

    result = await _enricher(paperless, _Provider(REPLIES))(_suggestion())

    assert (fields.STATUS in result.custom_fields) is ("Aktiv" in offered)
    assert ("missing in Paperless" in caplog.text) is ("Aktiv" not in offered)


@pytest.mark.asyncio
async def test_service_enriches_both_analysis_modes(monkeypatch) -> None:
    async def analyze(_self: Any, document_id: int) -> MetadataSuggestion:
        return _suggestion(document_id)

    async def analyze_vision(_self: Any, document_id: int, **kwargs: Any) -> VisionAnalysisResult:
        text = "transcript" if kwargs["include_content"] else None
        return VisionAnalysisResult(
            suggestion=_suggestion(document_id, extracted_content=text),
            extracted_content=text,
            page_count=1,
        )

    monkeypatch.setattr("backend.manual_analysis.DocumentAnalyzer.analyze", analyze)
    monkeypatch.setattr("backend.manual_analysis.DocumentAnalyzer.analyze_vision", analyze_vision)
    enricher = AsyncMock(side_effect=lambda suggestion, _: suggestion)
    service = ManualAnalysisService(
        _config(), {"ollama": AsyncMock()}, AsyncMock(), enricher=enricher
    )

    await service.analyze(1)
    result = await service.analyze_vision(1, include_content=False)

    assert [c.args[1] for c in enricher.await_args_list] == [None, "transcript"]
    assert result.extracted_content is None
    assert result.suggestion.extracted_content is None
