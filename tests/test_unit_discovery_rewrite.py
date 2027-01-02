"""Discovery: a follow-up question is rewritten before memory retrieval and search (D-56)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker

from backend.app_state import get_app_state
from backend.discovery.router import make_router
from backend.discovery.service import SelfQuery
from backend.models import PaperlessIQConfig
from backend.orm_models import ConversationSessionORM
from backend.provider_registry import ProviderRegistry
from backend.settings_service import SettingsService, _default_config, _settings_svc
from backend.vectors import Candidate, ChromaVectorStore, QdrantVectorStore, SearchTrace
from tests.test_unit_qdrant_hybrid import _FakeSparseEncoder, _MockLLMProvider

_HISTORY = [
    {"role": "user", "content": "Show me the household insurance."},
    {"role": "assistant", "content": "It is a contract with Example Insurance [1]."},
]
_REWRITTEN = "household insurance notice period"


class _Store:
    def __init__(self) -> None:
        self.queries: list[str] = []
        self.filters: list[dict[str, Any] | None] = []
        self.sizes: list[int] = []
        self.documents: list[int] = []

    async def query_chunks(
        self,
        text: str,
        top_n_chunks: int,
        entity_filter: dict[str, Any] | None = None,
        top_n_documents: int = 0,
        trace: SearchTrace | None = None,
    ) -> list[Candidate]:
        self.documents.append(top_n_documents)
        self.queries.append(text)
        self.filters.append(entity_filter)
        self.sizes.append(top_n_chunks)
        return [Candidate(document_id=1, chunk_index=0, title="Doc", passage="p", score=0.9)]

    async def with_neighbours(self, hits: list[Candidate]) -> list[Candidate]:
        return hits


class _Memory:
    def __init__(self) -> None:
        self.queries: list[str] = []

    async def query(self, text: str, top_n: int = 5) -> list[tuple[str, float]]:
        self.queries.append(text)
        return []


class _Provider:
    def __init__(self, reply: str | Exception) -> None:
        self.reply = reply
        self.completions: list[tuple[str, dict[str, Any] | None]] = []
        self.messages: list[dict[str, str]] = []

    async def complete(self, prompt: str, max_tokens: int, output_schema: dict[str, Any] | None = None) -> str:
        self.completions.append((prompt, output_schema))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    async def chat(self, messages: list[dict[str, str]], max_tokens: int) -> str:
        self.messages = messages
        return "See [1]."


@pytest.fixture
def session_factory(db_engine, monkeypatch):
    factory = async_sessionmaker(bind=db_engine, expire_on_commit=False)
    monkeypatch.setattr("backend.discovery.router.AsyncSessionLocal", factory)
    monkeypatch.setattr("backend.discovery.sessions.AsyncSessionLocal", factory)
    monkeypatch.setattr(_settings_svc.config, "memory_enabled", True)
    return factory


def _ts(year: int, month: int, day: int) -> int:
    return int(datetime(year, month, day, tzinfo=UTC).timestamp())


class _Paperless:
    async def entity_maps(self) -> dict[str, dict[int, str]]:
        return {"correspondents": {1: "Example Insurance"}, "document_types": {}, "tags": {}}


async def _post(provider: _Provider, store: Any, **body: Any) -> tuple[dict[str, Any], _Memory]:
    app = FastAPI()
    app.include_router(make_router(lambda _permission: lambda: None))
    state = get_app_state(app)
    memory = _Memory()
    state.vector_store = store
    state.memory_store = memory
    state.paperless_client = _Paperless()
    state.providers = {_settings_svc.config.llm_provider: provider}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/discover", json={"question": "And the notice period?", **body})
    assert response.status_code == 200, response.text
    return response.json(), memory


async def _ask(provider: _Provider, **body: Any) -> tuple[_Store, _Memory]:
    store = _Store()
    _, memory = await _post(provider, store, **body)
    return store, memory


async def test_follow_up_is_rewritten_although_the_raw_question_would_find_hits(session_factory):
    provider = _Provider(f'```json\n{{"search_query": "{_REWRITTEN}"}}\n```')

    store, memory = await _ask(provider, history=_HISTORY)

    assert store.queries == [_REWRITTEN]
    assert memory.queries == [_REWRITTEN]
    [(prompt, schema)] = provider.completions
    assert "Example Insurance" in prompt and "And the notice period?" in prompt
    assert schema is not None and set(schema["required"]) == set(schema["properties"])
    assert store.filters == [None]
    # The answer still gets the question as typed.
    assert provider.messages[-1]["content"].endswith("Question: And the notice period?")


@pytest.mark.parametrize(("body", "chunks"), [({}, 12), ({"top_n": 2}, 8)])
async def test_search_size_follows_the_setting_unless_the_request_names_one(
    session_factory, monkeypatch, body, chunks
):
    monkeypatch.setattr(_settings_svc.config, "discovery_top_n", 3)

    store, _ = await _ask(_Provider("unused"), **body)

    assert store.sizes == [chunks]
    assert store.documents == [chunks // 4]


class _FullStore(_Store):
    """Returns as many chunks as asked for, each from its own document."""

    async def query_chunks(
        self,
        text: str,
        top_n_chunks: int,
        entity_filter: dict[str, Any] | None = None,
        top_n_documents: int = 0,
        trace: SearchTrace | None = None,
    ) -> list[Candidate]:
        return [
            Candidate(document_id=i, chunk_index=0, title="Doc", passage="p", score=0.9)
            for i in range(top_n_chunks)
        ]


async def test_every_candidate_that_fits_the_budget_reaches_the_model(session_factory, monkeypatch):
    monkeypatch.setattr(_settings_svc.config, "discovery_top_n", 3)

    answer, _ = await _post(_Provider("unused"), _FullStore())

    assert len(answer["sources"]) == 12


async def test_model_and_source_show_the_match_with_its_neighbours(session_factory):
    chunks = ["alpha " * 5, "notice " * 5, "omega " * 5]
    store = QdrantVectorStore(
        _MockLLMProvider(), url=":memory:", collection_name="discover_neighbours", chunk_size=len(chunks[1]),
        chunk_overlap=0,
    )
    text = "".join(c.ljust(len(chunks[1])) for c in chunks)
    await store.upsert(1, text, {"title": "Policy"})

    async def _only_the_middle(*_args: Any, **_kwargs: Any) -> list[Candidate]:
        return [Candidate(document_id=1, chunk_index=1, title="Policy", passage=chunks[1], score=0.9)]

    store.query_chunks = _only_the_middle  # type: ignore[method-assign]
    provider = _Provider("unused")

    response, _ = await _post(provider, store)

    assert f"[1a] Policy (ID 1)\n{text}\n\nQuestion:" in provider.messages[-1]["content"]
    assert [[p["text"] for p in source["passages"]] for source in response["sources"]] == [[text]]


async def test_filters_of_the_rewrite_reach_the_search(session_factory):
    reply = f'{{"search_query": "{_REWRITTEN}", "correspondent": "example insurance", "tags": ["unknown"]}}'

    store, _ = await _ask(_Provider(reply), history=_HISTORY)

    assert store.filters == [{"correspondent": "Example Insurance"}]


async def test_min_score_ignores_the_fused_score_of_filter_matches(session_factory, monkeypatch):
    # The weakest match of a filtered search has a fused score of 0.0; its dense score passes.
    monkeypatch.setattr(_settings_svc.config, "search_min_score", 0.3)
    store = QdrantVectorStore(_MockLLMProvider(), url=":memory:", hybrid_search=True, min_score=0.3)
    store._sparse_encoder = _FakeSparseEncoder()
    for doc_id in range(1, 13):
        matching = doc_id <= 5
        await store.upsert(
            doc_id,
            "notice period " * doc_id if matching else f"household insurance {doc_id}",
            {"correspondent": "Example Insurance" if matching else "Example Club"},
        )
    reply = f'{{"search_query": "{_REWRITTEN}", "correspondent": "Example Insurance"}}'

    response, _ = await _post(_Provider(reply), store, history=_HISTORY)

    assert {source["document_id"] for source in response["sources"][:5]} == {1, 2, 3, 4, 5}


async def test_rejected_rewrite_reply_is_not_logged(session_factory, caplog):
    await _ask(_Provider('{"correspondent": "Secret Sender"}'), history=_HISTORY)

    assert "query rewrite failed" in caplog.text
    assert "Secret Sender" not in caplog.text


async def test_rewrite_sees_the_oldest_exchange_of_a_full_window(session_factory):
    turns = [
        {"role": role, "content": f"{role} turn {exchange}"}
        for exchange in range(1, 5)
        for role in ("user", "assistant")
    ]
    provider = _Provider(f'{{"search_query": "{_REWRITTEN}"}}')

    await _ask(provider, history=turns)

    assert "user turn 1" in provider.completions[0][0]


async def test_stored_session_counts_as_history(session_factory):
    async with session_factory() as db:
        db.add(ConversationSessionORM(id="s1", turns=_HISTORY, summary="Talked about insurance."))
        await db.commit()
    provider = _Provider(f'{{"search_query": "{_REWRITTEN}"}}')

    store, _ = await _ask(provider, session_id="s1")

    assert store.queries == [_REWRITTEN]
    assert "Talked about insurance." in provider.completions[0][0]


_QUESTION = "And the notice period?"
_FILTER_REPLY = '{"search_query": "something else", "correspondent": "example insurance", "date_from": "2025-01-01"}'


@pytest.mark.parametrize("body", [{}, {"session_id": "unknown"}])
async def test_first_question_costs_no_call_with_the_setting_off(session_factory, monkeypatch, body):
    monkeypatch.setattr(_settings_svc.config, "discovery_question_analysis", False)
    provider = _Provider(_FILTER_REPLY)

    store, memory = await _ask(provider, **body)

    assert provider.completions == []
    assert store.queries == memory.queries == [_QUESTION]
    assert store.filters == [None]


async def test_follow_up_is_rewritten_with_the_setting_off(session_factory, monkeypatch):
    monkeypatch.setattr(_settings_svc.config, "discovery_question_analysis", False)
    reply = f'{{"search_query": "{_REWRITTEN}", "correspondent": "example insurance"}}'

    store, memory = await _ask(_Provider(reply), history=_HISTORY)

    assert store.queries == memory.queries == [_REWRITTEN]
    assert store.filters == [{"correspondent": "Example Insurance"}]


async def test_first_question_is_searched_as_typed_with_the_filters_of_the_reply(session_factory):
    provider = _Provider(_FILTER_REPLY)

    store, memory = await _ask(provider)

    assert store.queries == memory.queries == [_QUESTION]
    assert store.filters == [{"correspondent": "Example Insurance", "created_ts_gte": _ts(2025, 1, 1)}]
    [(prompt, _)] = provider.completions
    assert prompt.endswith(f"Question: {_QUESTION}")
    assert "onversation" not in prompt


@pytest.mark.parametrize("search_query", ["", "x" * 301])
async def test_first_question_filters_do_not_depend_on_the_returned_query(session_factory, search_query):
    reply = f'{{"search_query": "{search_query}", "correspondent": "example insurance"}}'

    store, _ = await _ask(_Provider(reply))

    assert store.queries == [_QUESTION]
    assert store.filters == [{"correspondent": "Example Insurance"}]


class _HangingProvider(_Provider):
    async def complete(self, prompt: str, max_tokens: int, output_schema: dict[str, Any] | None = None) -> str:
        await asyncio.sleep(60)
        return _FILTER_REPLY


@pytest.mark.parametrize(
    "provider",
    [
        _Provider("no JSON here"),
        _Provider('["a list"]'),
        _Provider('{"correspondent": "example insurance"}'),
        _Provider(RuntimeError("model unavailable")),
        _HangingProvider("unused"),
    ],
)
async def test_unusable_first_question_call_searches_without_filters(session_factory, monkeypatch, provider):
    monkeypatch.setattr("backend.discovery.router._FIRST_QUESTION_TIMEOUT", 0.05)

    store, memory = await _ask(provider)

    assert store.queries == memory.queries == [_QUESTION]
    assert store.filters == [None]


@pytest.mark.parametrize(
    ("configured", "history", "timeout"),
    [(0, [], 30), (10, [], 10), (120, [], 30), (0, _HISTORY, None), (120, _HISTORY, 120)],
)
async def test_only_the_first_question_call_has_a_capped_timeout(
    session_factory, monkeypatch, configured, history, timeout
):
    seen: list[float | None] = []

    async def _spy(*args: Any) -> SelfQuery:
        seen.append(args[-1])
        return SelfQuery(search_query=_QUESTION)

    monkeypatch.setattr("backend.discovery.router.rewrite_question", _spy)
    monkeypatch.setattr(_settings_svc.config, "llm_timeout_seconds", configured)

    await _ask(_Provider("unused"), history=history)

    assert seen == [timeout]


class _RecordingEmbedder:
    """Every text gets the same vector, so only the filters decide the order."""

    def __init__(self) -> None:
        self.queries: list[str] = []

    async def embed(self, text: str, *, is_query: bool = False) -> list[float]:
        if is_query:
            self.queries.append(text)
        return [1.0, 0.0]


@pytest.mark.parametrize("backend", ["qdrant", "chroma"])
async def test_first_question_ranks_correspondent_and_year_first(session_factory, tmp_path, backend):
    embedder = _RecordingEmbedder()
    store = (
        QdrantVectorStore(embedder, url=":memory:", collection_name="discover_first_question")
        if backend == "qdrant"
        else ChromaVectorStore(embedder, persist_directory=str(tmp_path))
    )
    documents = [
        (1, "Example Insurance", "2024-06-01"),
        (2, "Example Club", "2025-06-01"),
        (3, "Example Insurance", "2025-06-01"),  # the only one matching both
    ]
    for doc_id, correspondent, created in documents:
        await store.upsert(doc_id, f"text {doc_id}", {"correspondent": correspondent, "created": created})
    reply = (
        '{"search_query": "", "correspondent": "example insurance", '
        '"date_from": "2025-01-01", "date_to": "2025-12-31"}'
    )

    response, _ = await _post(_Provider(reply), store)

    assert response["sources"][0]["document_id"] == 3
    assert len(response["sources"]) == 3
    assert embedder.queries and set(embedder.queries) == {_QUESTION}


@pytest.mark.parametrize(
    "reply",
    [
        "no JSON here",
        '["a list"]',
        '{"search_query": "  "}',
        '{"search_query": 5}',
        f'{{"search_query": "{"x" * 301}"}}',
        RuntimeError("model unavailable"),
    ],
)
async def test_unusable_rewrite_falls_back_to_the_question(session_factory, reply):
    store, memory = await _ask(_Provider(reply), history=_HISTORY)

    assert store.queries == memory.queries == ["And the notice period?"]


@pytest.mark.parametrize(("utility_model", "expected"), [("", "big"), ("  ", "big"), ("small", "small")])
def test_utility_role_uses_its_model_and_inherits_when_empty(utility_model, expected):
    config = PaperlessIQConfig(llm_provider="ollama", llm_model="big", utility_model=utility_model)
    registry = ProviderRegistry(config, "unused")

    assert registry.for_utility()._model == expected
    assert registry.for_utility() is registry.for_utility()
    assert registry.for_llm()._model == "big"


@pytest.mark.parametrize("value", [False, True])
async def test_the_question_analysis_setting_survives_save_and_reload(session_factory, monkeypatch, value):
    monkeypatch.setattr("backend.database.AsyncSessionLocal", session_factory)
    saved = SettingsService()
    await saved.load_from_db()
    assert saved.config.discovery_question_analysis is True  # the default
    saved.update({"discovery_question_analysis": not value})

    # The form sends the switch as text.
    await saved.update_and_persist({"discovery_question_analysis": str(value).lower()})
    reloaded = SettingsService()
    await reloaded.load_from_db()

    assert reloaded.config.discovery_question_analysis is value


def test_the_question_analysis_setting_is_seeded_from_the_environment(monkeypatch):
    monkeypatch.setenv("PIQ_DISCOVERY_QUESTION_ANALYSIS", "false")

    assert _default_config().discovery_question_analysis is False
