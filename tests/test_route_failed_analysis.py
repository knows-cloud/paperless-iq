"""A failed analysis is an error, and auto-apply never empties the tags (D-73).

Runs the real analyzer and approval queue against a fake Paperless, through the
automation callbacks of ``scheduler.py`` and the re-analysis route.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from backend.analyzer import DocumentAnalyzer
from backend.auto_apply import reason_to_wait
from backend.contracts.fields import REVIEW_TAG
from backend.llm_output import AnalysisError, build_suggestion
from backend.main import _settings_svc, app
from backend.manual_analysis import ManualAnalysisService
from backend.models import PaperlessIQConfig
from backend.orm_models import SuggestionORM
from backend.paperless_client import PaperlessNGXClient
from backend.scheduler import _make_analysis_callbacks

_TEXT = "annual example contract"
_VALID = json.dumps({"title": "t", "tags": ["Archive"]})


class _Paperless:
    """One document with one tag; entity lists fail while ``down`` is set."""

    def __init__(self) -> None:
        self.down = False
        self.patches: list[dict[str, Any]] = []
        self.client = PaperlessNGXClient(
            "http://paperless.test", "tok", transport=httpx.MockTransport(self._handle)
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "PATCH":
            self.patches.append(json.loads(request.content))
            return httpx.Response(200, json={})
        if path == "/api/documents/7/":
            return httpx.Response(200, json={"id": 7, "content": _TEXT, "tags": [1]})
        if self.down and path in ("/api/tags/", "/api/correspondents/", "/api/document_types/"):
            return httpx.Response(500)
        results = [{"id": 1, "name": "Archive"}] if path == "/api/tags/" else []
        return httpx.Response(200, json={"next": None, "results": results})


class _Provider:
    def __init__(self, reply: str, paperless: _Paperless | None = None) -> None:
        self.reply = reply
        self._paperless = paperless

    async def complete(self, *_: Any, **__: Any) -> str:
        if self._paperless is not None:
            self._paperless.down = False  # the outage lasted only for the fetch
        return self.reply


def _config(**overrides: Any) -> PaperlessIQConfig:
    return PaperlessIQConfig(llm_provider="ollama", llm_model="test-model", **overrides)


def _setup(monkeypatch, paperless: _Paperless, provider: _Provider) -> None:
    config = _config(auto_apply=True)
    monkeypatch.setattr(_settings_svc, "_config", config)
    service = ManualAnalysisService(config, {"ollama": provider}, paperless.client)  # type: ignore[dict-item]
    monkeypatch.setattr(app.state, "paperless_client", paperless.client, raising=False)
    monkeypatch.setattr(app.state, "manual_analysis_svc", service, raising=False)
    monkeypatch.setattr(app.state, "ollama_queue", None, raising=False)


async def _automate(db_engine) -> list[SuggestionORM]:
    factory = async_sessionmaker(bind=db_engine, expire_on_commit=False)
    async with factory() as session:
        _, submit = _make_analysis_callbacks(app, session, "Test")
        await submit(7)
    async with factory() as session:
        return list((await session.execute(select(SuggestionORM))).scalars())


@pytest.mark.asyncio
async def test_an_unusable_reply_writes_nothing(db_engine, monkeypatch) -> None:
    paperless = _Paperless()
    _setup(monkeypatch, paperless, _Provider("I cannot help with that."))

    rows = await _automate(db_engine)

    assert paperless.patches == []
    assert rows == []


@pytest.mark.asyncio
async def test_unreadable_entity_lists_write_nothing(db_engine, monkeypatch) -> None:
    paperless = _Paperless()
    paperless.down = True
    _setup(monkeypatch, paperless, _Provider(_VALID, paperless))

    rows = await _automate(db_engine)

    assert paperless.patches == []
    assert rows == []


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [json.dumps({"title": "t", "tags": []}), json.dumps({"title": "t"})])
async def test_a_suggestion_without_tags_waits(db_engine, monkeypatch, reply: str) -> None:
    paperless = _Paperless()
    _setup(monkeypatch, paperless, _Provider(reply))

    rows = await _automate(db_engine)

    assert paperless.patches == []
    assert [(row.status, row.title) for row in rows] == [("pending", "t")]


@pytest.mark.asyncio
async def test_tags_that_resolve_to_no_id_are_not_written(db_engine, monkeypatch) -> None:
    """The tag is gone between analysis and write: the list would be empty."""
    paperless = _Paperless()
    _setup(monkeypatch, paperless, _Provider(_VALID))

    async def gone(*_: Any, **__: Any) -> list[int]:
        return []

    monkeypatch.setattr(
        "backend.approval_queue.ApprovalQueueService._resolve_or_create_entity_ids", gone
    )

    rows = await _automate(db_engine)

    assert paperless.patches == []
    assert [row.status for row in rows] == ["pending"]


@pytest.mark.asyncio
async def test_a_tagged_suggestion_is_applied(db_engine, monkeypatch) -> None:
    paperless = _Paperless()
    _setup(monkeypatch, paperless, _Provider(_VALID))

    rows = await _automate(db_engine)

    assert paperless.patches == [{"title": "t", "tags": [1]}]
    assert [row.status for row in rows] == ["approved"]


@pytest.mark.parametrize(("tags", "waits"), [
    ([], True), ([REVIEW_TAG], True), ([REVIEW_TAG.upper()], True), (["Archive", REVIEW_TAG], False),
])
def test_the_review_tag_alone_does_not_count(tags: list[str], waits: bool) -> None:
    suggestion = build_suggestion(7, {"title": "t", "tags": tags}, "ollama", "test-model", "ocr", "", "")

    assert (reason_to_wait(suggestion) is not None) is waits


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [
    '["Archive"]',
    '[{"title": "t"}]',
    "{}",
    '{"title": "t", "tags": ["Arch',
    '{"title": "", "tags": [], "custom_fields": {"Total": null}, "field_notes": []}',
    '{"title": "t", "tags": "secret reply text"}',
])
async def test_the_analysis_rejects_the_reply(reply: str) -> None:
    analyzer = DocumentAnalyzer(_Provider(reply), _Paperless().client, _config(), "ollama")  # type: ignore[arg-type]

    with pytest.raises(AnalysisError) as error:
        await analyzer.analyze(7)

    assert "secret" not in str(error.value)
    assert error.value.__cause__ is None
    assert error.value.__suppress_context__ or error.value.__context__ is None


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [
    '{"tags": ["Archive"]}',
    '{"custom_fields": {"Total": "1.000,50"}}',
    'Here it is:\n```json\n{"title": "t", "tags": []}\n```',
])
async def test_one_value_is_enough(reply: str) -> None:
    analyzer = DocumentAnalyzer(_Provider(reply), _Paperless().client, _config(), "ollama")  # type: ignore[arg-type]

    assert (await analyzer.analyze(7)).document_id == 7


@pytest.mark.asyncio
async def test_reanalysis_with_an_unusable_reply_keeps_the_old_suggestion(
    app_client, db_engine, monkeypatch
) -> None:
    paperless = _Paperless()
    _setup(monkeypatch, paperless, _Provider("{}"))
    old = SuggestionORM(
        id=str(uuid4()), document_id=7, status="pending", created_at=datetime.now(UTC), title="old",
        tags=["Archive"], custom_fields={}, llm_provider="ollama", llm_model="test-model",
        analysis_mode="ocr",
    )
    factory = async_sessionmaker(bind=db_engine, expire_on_commit=False)
    async with factory() as session:
        session.add(old)
        await session.commit()

    response = await app_client.post("/api/queue/reanalyze", json={"suggestion_id": old.id})

    assert response.status_code == 500
    assert "original kept" in response.json()["detail"]
    async with factory() as session:
        rows = list((await session.execute(select(SuggestionORM))).scalars())
    assert [(row.id, row.status) for row in rows] == [(old.id, "pending")]
