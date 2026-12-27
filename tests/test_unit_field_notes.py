"""Per-field confidence and evidence (D-53): LLM output, analyzer, queue."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from backend.analyzer import DocumentAnalyzer
from backend.approval_queue import ApprovalQueueService
from backend.llm_output import add_field_notes, build_output_schema, build_suggestion
from backend.models import MetadataSuggestion, PaperlessIQConfig

_CONTENT = "Example GmbH\n\nInvoice   for services\nDate: 2030-01-31\nTotal 1.000,50"


def _noted(parsed: dict[str, Any], content: str = _CONTENT) -> MetadataSuggestion:
    suggestion = build_suggestion(1, parsed, "openai", "test-model", "ocr", "", "")
    return add_field_notes(suggestion, parsed, content)


def _note(field: str, confidence: str = "high", evidence: str = "") -> dict[str, str]:
    return {"field": field, "confidence": confidence, "evidence": evidence}


def test_schema_asks_for_notes_without_adding_union_types() -> None:
    schema = build_output_schema(custom_field_defs=[{"name": "Amount", "data_type": "string"}])
    items = schema["properties"]["field_notes"]["items"]

    assert "field_notes" not in schema["required"]
    assert list(schema["properties"])[-1] == "field_notes"
    assert "cf:Amount" in items["properties"]["field"]["enum"]
    assert items["required"] == list(items["properties"])
    assert all(isinstance(prop["type"], str) for prop in items["properties"].values())


def test_only_quotes_from_the_document_are_kept() -> None:
    suggestion = _noted({
        "title": "Invoice",
        "correspondent": "Example GmbH",
        "custom_fields": {"Amount": "1000.50"},
        "field_notes": [
            _note("title", "medium", "invoice for SERVICES"),
            _note("correspondent", "High", "Sample Ltd"),
            _note("cf:Amount", "low", "Total 1.000,50"),
        ],
    })

    assert json.loads(suggestion.confidence_json or "") == {
        "title": "medium", "correspondent": "high", "cf:Amount": "low",
    }
    assert json.loads(suggestion.evidence_json or "") == {
        "title": "invoice for SERVICES", "cf:Amount": "Total 1.000,50",
    }


@pytest.mark.parametrize("levels", [("low", "high"), ("high", "low")])
def test_repeated_notes_keep_the_lowest_confidence_and_first_quote(levels: tuple[str, str]) -> None:
    suggestion = _noted({
        "tags": ["a", "b"],
        "field_notes": [
            _note("tags", levels[0], "not in the document"),
            _note("tags", levels[1], "Example GmbH"),
            _note("tags", "high", "Total"),
        ],
    })

    assert json.loads(suggestion.confidence_json or "") == {"tags": "low"}
    assert json.loads(suggestion.evidence_json or "") == {"tags": "Example GmbH"}


def test_unusable_notes_are_dropped() -> None:
    suggestion = _noted({
        "title": "Invoice",
        "created": "31.01.2030",  # dropped as a value, so its note goes too
        "field_notes": [
            _note("created", evidence="2030-01-31"),
            _note("correspondent", evidence="Example GmbH"),
            _note("unknown", evidence="Example GmbH"),
            _note("title", "certain", "   "),
            "title",
            {"field": ["title"]},
        ],
    })

    assert suggestion.confidence_json is None
    assert suggestion.evidence_json is None
    assert _noted({"title": "Invoice", "field_notes": "high"}).confidence_json is None


def _paperless() -> AsyncMock:
    client = AsyncMock()
    client.get_document.return_value = {"id": 1, "content": _CONTENT, "tags": []}
    client.list_custom_field_definitions.return_value = []
    client.list_entities_with_map.return_value = ([], {})
    return client


async def test_analysis_notes_reach_the_queue(db_engine: AsyncEngine) -> None:
    provider = AsyncMock()
    provider.complete.return_value = json.dumps({
        "title": "Invoice",
        "tags": [],
        "correspondent": "Example GmbH",  # unknown to Paperless, dropped by existing_only
        "field_notes": [
            _note("title", "low", "Invoice for services"),
            _note("correspondent", evidence="Example GmbH"),
        ],
    })
    config = PaperlessIQConfig(llm_provider="openai", llm_model="test-model", smart_entity_selection=False)
    paperless = _paperless()

    suggestion = await DocumentAnalyzer(provider, paperless, config, "openai").analyze(1)

    assert "field_notes" in provider.complete.await_args.args[0]
    async with async_sessionmaker(bind=db_engine, expire_on_commit=False)() as session:
        service = ApprovalQueueService(session, paperless)
        await service.enqueue(suggestion)
        [queued], _total = await service.list(status="pending", page=1, page_size=10)
    assert json.loads(queued.confidence_json or "") == {"title": "low"}
    assert json.loads(queued.evidence_json or "") == {"title": "Invoice for services"}
