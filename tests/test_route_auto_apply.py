"""Auto-apply writes only suggestions that need no person (D-76). Invented data only.

Runs the real analyzer and approval queue against a fake Paperless, through the
automation callbacks of ``scheduler.py``.
"""

from __future__ import annotations

import json
from typing import Any, Literal

import pytest

from backend.auto_apply import reason_to_wait
from backend.database import AsyncSessionLocal
from backend.llm_output import build_suggestion
from backend.main import _settings_svc
from backend.models import MetadataSuggestion
from backend.settings_service import SettingsService
from tests.test_route_failed_analysis import _automate, _config, _Paperless, _Provider, _setup

_VALUES = {"title": "t", "tags": ["Archive"]}


def _reply(ratings: dict[str, str], **values: Any) -> str:
    notes = [{"field": field, "confidence": level, "evidence": ""} for field, level in ratings.items()]
    return json.dumps(_VALUES | values | {"field_notes": notes})


def _run(monkeypatch, reply: str, **settings: Any) -> _Paperless:
    paperless = _Paperless()
    paperless.field_names = ["Total", "Note"]
    paperless.custom_fields = [{"field": 1, "value": "typed by a person"}]
    _setup(monkeypatch, paperless, _Provider(reply))
    monkeypatch.setattr(_settings_svc, "_config", _settings_svc.config.model_copy(update=settings))
    return paperless


_ALL_HIGH = {"title": "high", "tags": "high"}


@pytest.mark.asyncio
async def test_a_suggestion_rated_high_in_every_field_is_applied(db_engine, monkeypatch) -> None:
    paperless = _run(monkeypatch, _reply(_ALL_HIGH))

    (row,) = await _automate(db_engine)

    assert row.status == "approved"
    assert paperless.patches == [{"title": "t", "tags": [1]}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ratings", "values", "field"),
    [
        ({"title": "medium", "tags": "high"}, {}, "title"),
        ({"title": "high", "tags": "low"}, {}, "tags"),
        ({"title": "high"}, {}, "tags"),
        ({}, {}, "title, tags"),
        (_ALL_HIGH, {"custom_fields": {"Total": "1.00"}}, "cf:Total"),
        (_ALL_HIGH, {"created": "2030-01-01"}, "created"),
    ],
)
async def test_one_doubtful_field_keeps_the_whole_suggestion_pending(
    db_engine, monkeypatch, caplog, ratings, values, field
) -> None:
    paperless = _run(monkeypatch, _reply(ratings, **values))

    (row,) = await _automate(db_engine)

    assert (row.status, paperless.patches) == ("pending", [])
    assert f"not rated high: {field}." in caplog.text


@pytest.mark.asyncio
async def test_scope_all_applies_a_low_rating(db_engine, monkeypatch) -> None:
    paperless = _run(monkeypatch, _reply({"title": "low"}), auto_apply_scope="all")

    (row,) = await _automate(db_engine)

    assert row.status == "approved"
    assert paperless.patches == [{"title": "t", "tags": [1]}]


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["confident", "all"])
async def test_an_empty_custom_field_does_not_clear_the_documents_value(
    db_engine, monkeypatch, scope
) -> None:
    ratings = _ALL_HIGH | {"cf:Note": "high"}
    reply = _reply(ratings, custom_fields={"Total": "", "Note": "n"})
    paperless = _run(monkeypatch, reply, auto_apply_scope=scope)

    (row,) = await _automate(db_engine)

    assert row.custom_fields == {"Note": "n"}
    assert paperless.patches[0]["custom_fields"] == [
        {"field": 1, "value": "typed by a person"}, {"field": 2, "value": "n"},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_apply", [True, False])
async def test_a_queued_suggestion_keeps_its_empty_custom_field(
    db_engine, monkeypatch, auto_apply
) -> None:
    reply = _reply({}, custom_fields={"Total": ""})
    _run(monkeypatch, reply, auto_apply=auto_apply)

    (row,) = await _automate(db_engine)

    assert (row.status, row.custom_fields) == ("pending", {"Total": None})


def _suggestion(**values: Any) -> MetadataSuggestion:
    suggestion = build_suggestion(7, _VALUES, "ollama", "m", "ocr", "", "")
    return suggestion.model_copy(update={"confidence_json": json.dumps(_ALL_HIGH)} | values)


@pytest.mark.parametrize("scope", ["confident", "all"])
@pytest.mark.parametrize(
    "values", [{"tags": []}, {"extracted_content": "annual example contract"}]
)
def test_both_scopes_wait_without_tags_and_with_transcribed_text(
    scope: Literal["confident", "all"], values: dict[str, Any]
) -> None:
    assert reason_to_wait(_suggestion(), scope) is None
    assert reason_to_wait(_suggestion(**values), scope) is not None


@pytest.mark.asyncio
async def test_the_scope_survives_a_reload(db_engine) -> None:
    AsyncSessionLocal.configure(bind=db_engine)
    await SettingsService(_config(auto_apply_scope="all")).persist()
    loaded = SettingsService()
    await loaded.load_from_db()

    assert loaded.config.auto_apply_scope == "all"
