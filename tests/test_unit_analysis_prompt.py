"""Order of the analysis prompt, truncation and the migration of the old default template (D-55)."""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest

from backend.analysis_prompt import build_analysis_prompt
from backend.analyzer import DocumentAnalyzer, truncate_to_context_window
from backend.default_prompt import DEFAULT_PROMPT_TEMPLATE, OLD_DEFAULT_PROMPT_TEMPLATES
from backend.models import PaperlessIQConfig
from backend.paperless_client import PaperlessNGXClient
from backend.settings_service import SettingsService
from backend.vectors import SimilarDocument


def _config(template: str, **settings: object) -> PaperlessIQConfig:
    return PaperlessIQConfig.model_validate(
        {"llm_provider": "ollama", "llm_model": "llama3", "global_prompt_template": template, **settings}
    )


def _paperless(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/api/documents/7/":
        return httpx.Response(200, json={"id": 7, "content": "DOCUMENT TEXT"})
    results = [{"id": 1, "name": "Club", "document_count": 1}]
    return httpx.Response(200, json={"results": results if request.url.path == "/api/tags/" else []})


@pytest.mark.asyncio
async def test_prompt_order_is_stable_parts_first_and_document_last(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "backend.analyzer.past_corrections_block", AsyncMock(return_value="Earlier corrections by the user")
    )
    store = AsyncMock()
    store.count.return_value = 1
    store.query_similar_metadata.return_value = [
        SimilarDocument(
            title="Example title", correspondent="", document_type="", tags=["Club"], custom_fields={},
            storage_path="", created="", score=0.9, document_id=8,
        )
    ]
    provider = AsyncMock()
    provider.complete.return_value = '{"title": "t"}'
    config = _config("INSTRUCTION", field_descriptions={"title": "short"}, target_language="German")
    client = PaperlessNGXClient("http://paperless.example.com", "x", transport=httpx.MockTransport(_paperless))

    suggestion = await DocumentAnalyzer(provider, client, config, "ollama", vector_store=store).analyze(7)

    markers = [
        "INSTRUCTION",
        "Instructions for title: short",
        "MUST be in German",
        'Also return "field_notes"',
        "Available:",
        "Most similar curated documents",
        "Earlier corrections by the user",
        "Current metadata already on this document",
        "Document content:\nDOCUMENT TEXT",
    ]
    positions = [suggestion.prompt_used.index(marker) for marker in markers]
    assert positions == sorted(positions)
    assert suggestion.prompt_used.endswith("DOCUMENT TEXT\n")


def test_content_placeholder_receives_context_and_document_in_the_same_order() -> None:
    prompt = build_analysis_prompt("Head {content} Tail", "TEXT {x}", "CONTEXT", "RULES", None)

    assert prompt.startswith("Head RULES\n\n")
    assert prompt.endswith("CONTEXT\n\nDocument content:\nTEXT {x} Tail")


def test_select_options_are_exempt_from_the_target_language() -> None:
    rule = "Options of select fields are the exception: copy them exactly as written, never translate them."

    assert rule in build_analysis_prompt("Head", "TEXT", "", "", "German")
    assert rule not in build_analysis_prompt("Head", "TEXT", "", "", None)


def test_truncation_keeps_head_and_tail_within_the_limit() -> None:
    text = "a" * 5000 + "b" * 5000

    result = truncate_to_context_window(text, 1000, 1)

    head, gap, tail = result.partition("\n\n[... middle of the document omitted ...]\n\n")
    assert gap
    assert len(result) == 1000
    assert head == "a" * len(head)
    assert tail == "b" * len(tail)
    assert len(tail) == (len(head) + len(tail)) * 3 // 10


def test_truncation_below_the_marker_length_keeps_the_head() -> None:
    assert truncate_to_context_window("abcdefgh", 3, 1) == "abc"


@pytest.mark.parametrize("old", OLD_DEFAULT_PROMPT_TEMPLATES)
def test_stored_old_default_template_becomes_the_current_one(old: str) -> None:
    service = SettingsService()
    service.update({"global_prompt_template": old})

    assert service.config.global_prompt_template == DEFAULT_PROMPT_TEMPLATE
    assert _config(old).global_prompt_template == DEFAULT_PROMPT_TEMPLATE


def test_edited_old_default_template_is_kept() -> None:
    edited = OLD_DEFAULT_PROMPT_TEMPLATES[0] + "\nAnswer in formal language."

    assert _config(edited).global_prompt_template == edited
