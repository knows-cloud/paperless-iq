"""Regression test: smart entity selection must await the (now async) store.count().

When count() became async (QDRANT_PLAN §5), the analyzer's smart-entity guard
`... and self._vector_store.count() > 0` compared a coroutine to an int, raising
TypeError on every analyze() with a vector store present. This guards that path.
"""

from __future__ import annotations

import hashlib
from typing import Any

import httpx
import pytest

from backend.analyzer import DocumentAnalyzer
from backend.models import PaperlessIQConfig
from backend.paperless_client import PaperlessNGXClient
from backend.vectors import QdrantVectorStore

pytestmark = pytest.mark.filterwarnings("ignore::UserWarning")


class _MockProvider:
    async def embed(self, text: str, *, is_query: bool = False) -> list[float]:
        h = hashlib.sha256(text.encode()).digest()
        return [b / 255.0 for b in h[:8]]

    async def health_check(self) -> bool:
        return True


class _FakePaperless:
    async def list_custom_field_definitions(self) -> list:
        return []

    async def list_entities_with_map(self, kind: str):
        if kind == "tags":
            return (["finance", "tax"], {1: "finance", 2: "tax"})
        return ([], {})


def _config() -> PaperlessIQConfig:
    return PaperlessIQConfig(
        llm_provider="ollama", llm_model="llama3",
        smart_entity_selection=True,
    )


@pytest.mark.asyncio
async def test_fetch_entity_context_awaits_store_count() -> None:
    store = QdrantVectorStore(_MockProvider(), url=":memory:", collection_name="analyzer_test")
    await store.upsert(1, "annual tax return income statement", {
        "title": "Tax 2024", "tags": ["finance", "tax"],
        "correspondent": "Tax Office", "document_type": "Statement",
    })
    assert await store.count() > 0

    analyzer = DocumentAnalyzer(
        provider=_MockProvider(),
        paperless_client=_FakePaperless(),
        config=_config(),
        provider_name="ollama",
        vector_store=store,
    )

    # With the bug, this raised TypeError ("'>' not supported between coroutine
    # and int") before reaching the try/except. It must now return cleanly.
    ctx, tags, corrs, dts = await analyzer._fetch_entity_context(
        "tax return income", {"content": "tax return income"}
    )
    assert isinstance(ctx, str)
    assert isinstance(tags, list)


@pytest.mark.asyncio
async def test_fetch_entity_context_empty_store_no_crash() -> None:
    store = QdrantVectorStore(_MockProvider(), url=":memory:", collection_name="analyzer_empty")
    analyzer = DocumentAnalyzer(
        provider=_MockProvider(),
        paperless_client=_FakePaperless(),
        config=_config(),
        provider_name="ollama",
        vector_store=store,
    )
    # Empty store: count() == 0 short-circuits the smart path, but the await
    # still executes — the buggy version raised here regardless of count.
    ctx, tags, corrs, dts = await analyzer._fetch_entity_context("anything", {})
    assert isinstance(tags, list)


class _CapturingProvider(_MockProvider):
    prompt = ""

    async def complete(self, prompt: str, max_tokens: int, **_: Any) -> str:
        self.prompt = prompt
        return '{"title": "t"}'


def _paperless(request: httpx.Request) -> httpx.Response:
    """Entity lists in alphabetical order, as Paperless returns them by default."""
    if request.url.path == "/api/documents/7/":
        return httpx.Response(200, json={"id": 7, "content": "annual insurance contract"})
    tags = [("Archive", 1), ("Bank", 2), ("Club", 30)]
    results = [{"id": i, "name": n, "document_count": c} for i, (n, c) in enumerate(tags, start=1)]
    return httpx.Response(200, json={"results": results if request.url.path == "/api/tags/" else []})


@pytest.mark.asyncio
async def test_reanalysis_skips_own_index_entry_and_falls_back_to_most_used_tags() -> None:
    provider = _CapturingProvider()
    store = QdrantVectorStore(provider, url=":memory:", collection_name="analyzer_own")
    await store.upsert(7, "annual insurance contract", {"correspondent": "Old Own Value"})
    await store.upsert(8, "annual insurance invoice", {"correspondent": "Neighbour Value"})
    client = PaperlessNGXClient("http://paperless.example.com", "x", transport=httpx.MockTransport(_paperless))
    config = _config().model_copy(update={"frequency_fallback_count": 2})
    analyzer = DocumentAnalyzer(provider, client, config, "ollama", vector_store=store)

    await analyzer.analyze(7)

    assert "Neighbour Value" in provider.prompt
    assert "Old Own Value" not in provider.prompt
    assert "1. correspondent: Neighbour Value" in provider.prompt
    assert "Correspondent Neighbour Value: 1 of 1" in provider.prompt
    assert "Tags: Club, Bank\n" in provider.prompt


@pytest.mark.asyncio
async def test_neighbours_below_min_score_leave_only_the_fallback_lists() -> None:
    provider = _CapturingProvider()
    store = QdrantVectorStore(provider, url=":memory:", collection_name="analyzer_threshold")
    await store.upsert(8, "something else entirely", {"correspondent": "Neighbour Value", "tags": ["Archive"]})
    client = PaperlessNGXClient("http://paperless.example.com", "x", transport=httpx.MockTransport(_paperless))
    config = _config().model_copy(update={"frequency_fallback_count": 1, "similar_docs_min_score": 1.0})

    await DocumentAnalyzer(provider, client, config, "ollama", vector_store=store).analyze(7)

    assert "Most similar curated documents" not in provider.prompt
    assert "Neighbour Value" not in provider.prompt
    assert "Tags: Club\n" in provider.prompt


@pytest.mark.asyncio
async def test_failing_examples_block_falls_back_to_the_full_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    def _broken(*_: Any) -> str:
        raise TypeError("unexpected payload")

    monkeypatch.setattr("backend.analyzer.similar_examples_block", _broken)
    provider = _CapturingProvider()
    store = QdrantVectorStore(provider, url=":memory:", collection_name="analyzer_broken")
    await store.upsert(8, "annual insurance invoice", {"correspondent": "Neighbour Value"})
    client = PaperlessNGXClient("http://paperless.example.com", "x", transport=httpx.MockTransport(_paperless))
    config = _config().model_copy(update={"frequency_fallback_count": 1})

    await DocumentAnalyzer(provider, client, config, "ollama", vector_store=store).analyze(7)

    assert "Most similar curated documents" not in provider.prompt
    assert "Tags: Club, Bank, Archive\n" in provider.prompt
