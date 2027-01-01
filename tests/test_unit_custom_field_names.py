"""The model only fills custom fields that Paperless has; approval never shadows a built-in one."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from backend.analyzer import DocumentAnalyzer
from backend.approval_queue import ApprovalQueueService
from backend.llm_output import AnalysisError
from backend.models import MetadataSuggestion, PaperlessIQConfig
from backend.paperless_client import PaperlessNGXClient

_AMOUNT = {"id": 1, "name": "Amount", "data_type": "string"}


class _Paperless:
    """One document and the custom field definitions; records every write."""

    def __init__(self, *definitions: dict[str, Any], definitions_fail: bool = False) -> None:
        self.definitions = list(definitions)
        self.definitions_fail = definitions_fail
        self.created: list[str] = []
        self.patches: list[dict[str, Any]] = []
        self.client = PaperlessNGXClient(
            "http://paperless.example.com", "test-token", transport=httpx.MockTransport(self._handle)
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "PATCH":
            self.patches.append(json.loads(request.content))
            return httpx.Response(200, json={})
        if request.method == "POST":
            self.created.append(json.loads(request.content)["name"])
            return httpx.Response(201, json={"id": 100 + len(self.created)})
        if path == "/api/documents/7/":
            return httpx.Response(200, json={"id": 7, "content": "text", "tags": [], "custom_fields": []})
        if path == "/api/custom_fields/":
            if self.definitions_fail:
                return httpx.Response(500)
            return httpx.Response(200, json={"next": None, "results": self.definitions})
        return httpx.Response(200, json={"next": None, "results": []})


class _Provider:
    def __init__(self, reply: dict[str, Any]) -> None:
        self.reply = json.dumps(reply)

    async def complete(self, *_: Any, **__: Any) -> str:
        return self.reply


async def _analyze(reply: dict[str, Any], paperless: _Paperless) -> MetadataSuggestion:
    config = PaperlessIQConfig(llm_provider="ollama", llm_model="test-model")
    analyzer = DocumentAnalyzer(_Provider(reply), paperless.client, config, "ollama")  # type: ignore[arg-type]
    return await analyzer.analyze(7)


@pytest.mark.parametrize("key", ["created", "Date / Created", " CREATED "])
async def test_an_invented_date_field_becomes_the_document_date(key: str) -> None:
    suggestion = await _analyze({"custom_fields": {key: "2030-01-31"}}, _Paperless(_AMOUNT))

    assert suggestion.custom_fields == {}
    assert suggestion.created == "2030-01-31"


async def test_the_rescued_date_is_unrated() -> None:
    reply = {
        "created": "31.01.2030",
        "custom_fields": {"created": "2030-01-31"},
        "field_notes": [{"field": "created", "confidence": "high", "evidence": "text"}],
    }

    suggestion = await _analyze(reply, _Paperless())

    assert suggestion.created == "2030-01-31"
    assert suggestion.confidence_json is None
    assert suggestion.evidence_json is None


async def test_a_valid_top_level_date_wins() -> None:
    reply = {"created": "2030-02-01", "custom_fields": {"created": "2030-01-31"}}

    suggestion = await _analyze(reply, _Paperless())

    assert (suggestion.created, suggestion.custom_fields) == ("2030-02-01", {})


async def test_an_unreadable_date_is_dropped() -> None:
    suggestion = await _analyze({"title": "t", "custom_fields": {"created": "31.01.2030"}}, _Paperless())

    assert (suggestion.created, suggestion.custom_fields) == (None, {})


async def test_an_existing_field_named_created_keeps_its_value() -> None:
    paperless = _Paperless({"id": 2, "name": "created", "data_type": "string"})

    suggestion = await _analyze({"custom_fields": {"Created": "2030-01-31"}}, paperless)

    assert (suggestion.created, suggestion.custom_fields) == (None, {"created": "2030-01-31"})


async def test_an_invented_field_is_dropped_and_its_value_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    reply = {"title": "t", "custom_fields": {"Invented": "secret value"}}

    with caplog.at_level(logging.DEBUG, logger="backend"):
        suggestion = await _analyze(reply, _Paperless(_AMOUNT))

    assert suggestion.custom_fields == {}
    assert "Invented" in caplog.text
    assert "secret value" not in caplog.text


async def test_the_spelling_of_paperless_is_used_and_keeps_the_rating() -> None:
    reply = {
        "custom_fields": {" amount ": "1.000,50", "AMOUNT": None},  # the empty twin must not clear it
        "field_notes": [{"field": "cf: amount ", "confidence": "medium", "evidence": ""}],
    }

    suggestion = await _analyze(reply, _Paperless(_AMOUNT))

    assert suggestion.custom_fields == {"Amount": "1.000,50"}
    assert json.loads(suggestion.confidence_json or "{}") == {"cf:Amount": "medium"}


async def test_without_the_definitions_there_are_no_custom_fields() -> None:
    reply = {"title": "t", "custom_fields": {"Amount": "1.000,50"}}

    suggestion = await _analyze(reply, _Paperless(definitions_fail=True))

    assert (suggestion.title, suggestion.custom_fields) == ("t", {})


async def test_only_invented_fields_is_a_failed_analysis() -> None:
    with pytest.raises(AnalysisError):
        await _analyze({"tags": [], "custom_fields": {"Invented": "x"}}, _Paperless(_AMOUNT))


@pytest.mark.parametrize(
    "name",
    [
        "title", "Tags", "correspondent", "document_type", "Document Type",
        "storage_path", " created ", "Date / Created", "Content",
    ],
)  # fmt: skip
async def test_approval_never_creates_a_built_in_name(db_engine: AsyncEngine, name: str) -> None:
    paperless = _Paperless(_AMOUNT)

    await _approve(db_engine, paperless, {name: "secret value", "Amount": "1.000,50", "Brand new": "x"})

    assert paperless.created == ["Brand new"]
    assert paperless.patches[0]["custom_fields"] == [{"field": 1, "value": "1.000,50"}, {"field": 101, "value": "x"}]


async def test_approval_writes_an_existing_field_with_a_built_in_name(db_engine: AsyncEngine) -> None:
    paperless = _Paperless({"id": 2, "name": "created", "data_type": "string"})

    await _approve(db_engine, paperless, {"created": "2030-01-31"})

    assert paperless.created == []
    assert paperless.patches[0]["custom_fields"] == [{"field": 2, "value": "2030-01-31"}]


async def _approve(db_engine: AsyncEngine, paperless: _Paperless, custom_fields: dict[str, Any]) -> None:
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    suggestion = MetadataSuggestion(
        id=uuid4(), document_id=7, status="pending", created_at=datetime.now(UTC), tags=[],
        custom_fields=custom_fields, llm_provider="ollama", llm_model="test-model",
        analysis_mode="ocr", prompt_used="", raw_llm_response="{}",
    )  # fmt: skip
    async with factory() as session:
        service = ApprovalQueueService(session, paperless.client)
        queued = await service.enqueue(suggestion)
        await service.approve(queued.id, create_missing=True)
