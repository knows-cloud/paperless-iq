"""Grooming descriptions and exclusions in the analysis prompt (D-48)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.analyzer import DocumentAnalyzer
from backend.entity_hints import EntityHints, available_section
from backend.models import MetadataSuggestion, PaperlessIQConfig
from backend.orm_models import EntityDescriptionORM
from backend.paperless_client import PaperlessNGXClient
from backend.vectors import QdrantVectorStore

pytestmark = pytest.mark.filterwarnings("ignore::UserWarning")

_LONG = "Policies, premium notices and claims. " * 10
_COPY_RULE = "For a select field, copy one option exactly as written; leave the field out if none fits."
_LISTS = {
    "/api/tags/": ["Inbox", "Insurance", "Club", "Hidden"],
    "/api/correspondents/": ["Example Insurance", "Example Bank"],
    "/api/document_types/": ["Invoice", "Contract"],
}


class _Provider:
    def __init__(self, answer: dict[str, Any] | None = None) -> None:
        self.prompt = ""
        self.answer = answer or {"title": "t"}

    async def embed(self, text: str, *, is_query: bool = False) -> list[float]:
        return [1.0, 0.5, 0.25]

    async def health_check(self) -> bool:
        return True

    async def complete(self, prompt: str, max_tokens: int, **_: Any) -> str:
        self.prompt = prompt
        return json.dumps(self.answer)


def _select(name: str, *labels: str | None) -> dict[str, Any]:
    options = [{"id": f"id-{i}", "label": label} for i, label in enumerate(labels)]
    return {"id": 1, "name": name, "data_type": "select", "extra_data": {"select_options": options}}


def _paperless(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/api/custom_fields/":
        return httpx.Response(200, json={"results": [_select("Interval", "Monthly", "Yearly")]})
    if request.url.path == "/api/documents/7/":
        # The excluded tag "Hidden" (4) is already on the document.
        return httpx.Response(200, json={"id": 7, "content": "annual insurance contract", "tags": [4]})
    names = _LISTS.get(request.url.path, [])
    results = [{"id": i, "name": n, "document_count": 10 - i} for i, n in enumerate(names, start=1)]
    return httpx.Response(200, json={"results": results})


@pytest_asyncio.fixture(autouse=True)
async def _library(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(EntityDescriptionORM.metadata.create_all, tables=[EntityDescriptionORM.__table__])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as db:
        db.add_all(
            EntityDescriptionORM(entity_type=kind, entity_id=eid, description=text, excluded=excluded)
            for kind, eid, text, excluded in (
                ("tag", 2, "Policies and\n  premium notices", False),
                ("tag", 4, "Never offered", True),
                ("correspondent", 1, _LONG, False),
                ("correspondent", 2, None, True),
            )
        )
        await db.commit()
    monkeypatch.setattr("backend.entity_hints.AsyncSessionLocal", sessions)
    yield
    await engine.dispose()


async def _analyze(
    provider: _Provider, *, grooming: bool = True, fallback: int | None = None
) -> MetadataSuggestion:
    config = PaperlessIQConfig(
        llm_provider="ollama",
        llm_model="llama3",
        grooming_enabled=grooming,
        inbox_tag_id=1,
        smart_entity_selection=fallback is not None,
        frequency_fallback_count=fallback or 0,
    )
    store = None
    if fallback is not None:
        store = QdrantVectorStore(provider, url=":memory:", collection_name="entity_hints")
        await store.upsert(
            8, "annual insurance invoice", {"tags": ["Hidden", "Club"], "correspondent": "Example Bank"}
        )
    client = PaperlessNGXClient("http://paperless.example.com", "x", transport=httpx.MockTransport(_paperless))
    return await DocumentAnalyzer(provider, client, config, "ollama", vector_store=store).analyze(7)


def _available(prompt: str) -> str:
    return prompt.split("Available:\n")[1].split("\n\n")[0]


@pytest.mark.asyncio
async def test_descriptions_are_listed_and_excluded_entities_are_not_offered() -> None:
    provider = _Provider()

    await _analyze(provider)

    assert _available(provider.prompt) == (
        '  Tags (text after "—" describes an entry and is not part of its name):\n'
        "    - Insurance — Policies and premium notices\n"
        "    - Club\n"
        '  Correspondents (text after "—" describes an entry and is not part of its name):\n'
        f"    - Example Insurance — {_LONG[:120].rstrip()}\n"
        "  Document types: Invoice, Contract\n"
        '  Custom fields: Interval (select, one of: "Monthly" | "Yearly")\n'
        f"  {_COPY_RULE}"
    )
    # Current state is not an offer: leaving it out would remove the tag on approval.
    assert "Tags: Hidden" in provider.prompt.split("Current metadata")[1]


@pytest.mark.asyncio
async def test_neighbours_and_fallback_do_not_offer_excluded_entities() -> None:
    provider = _Provider()

    await _analyze(provider, fallback=2)

    examples = provider.prompt.split("Most similar curated documents")[1].split("Current metadata")[0]
    assert "Hidden" not in examples
    assert "Example Bank" not in examples
    assert "Tag Club: 1 of 1" in examples
    # Two *offered* fallback entries, not two minus the excluded ones.
    assert "    - Club\n    - Insurance — " in _available(provider.prompt)


@pytest.mark.asyncio
async def test_disabled_grooming_leaves_the_lists_as_they_were() -> None:
    provider = _Provider()

    await _analyze(provider, grooming=False)

    assert _available(provider.prompt) == (
        "  Tags: Inbox, Insurance, Club, Hidden\n"
        "  Correspondents: Example Insurance, Example Bank\n"
        "  Document types: Invoice, Contract\n"
        '  Custom fields: Interval (select, one of: "Monthly" | "Yearly")\n'
        f"  {_COPY_RULE}"
    )


@pytest.mark.asyncio
async def test_the_model_is_told_the_options_of_select_fields() -> None:
    provider = _Provider()

    await _analyze(provider)

    assert 'Custom fields: Interval (select, one of: "Monthly" | "Yearly")' in _available(provider.prompt)


def _custom_fields_section(*definitions: dict[str, Any]) -> str:
    hints = {kind: EntityHints() for kind in ("tag", "correspondent", "document_type")}
    return available_section(hints, ([], [], []), [], definitions)


def test_options_are_listed_in_order_and_as_written_in_paperless() -> None:
    labels = [f"Option {i}" for i in range(40, 0, -1)] + [" Every 2 Years "]
    quoted = " | ".join(f'"{label}"' for label in labels)

    assert _custom_fields_section(_select("Interval", *labels)) == (
        f"Available:\n  Custom fields: Interval (select, one of: {quoted})\n  {_COPY_RULE}"
    )


def test_options_without_a_label_are_left_out() -> None:
    section = _custom_fields_section(_select("Interval", "Monthly", None, "", "Yearly"))

    assert '(select, one of: "Monthly" | "Yearly")' in section


@pytest.mark.parametrize(
    "extra_data", [None, {}, {"select_options": []}, {"select_options": [{"id": "a", "label": None}]}]
)
def test_a_select_field_without_options_has_no_list_and_no_copy_rule(extra_data: dict[str, Any] | None) -> None:
    field = {"name": "Interval", "data_type": "select", "extra_data": extra_data}

    assert _custom_fields_section(field) == "Available:\n  Custom fields: Interval (select)"


def test_other_field_types_are_unchanged_and_the_copy_rule_appears_once() -> None:
    amount = {"name": "Amount", "data_type": "monetary", "extra_data": {"default_currency": "EUR"}}

    assert _custom_fields_section(amount) == "Available:\n  Custom fields: Amount (monetary)"
    assert _custom_fields_section(amount, _select("Interval", "Yearly"), _select("State", "Open")) == (
        "Available:\n"
        '  Custom fields: Amount (monetary), Interval (select, one of: "Yearly"), State (select, one of: "Open")\n'
        f"  {_COPY_RULE}"
    )


@pytest.mark.asyncio
async def test_copied_list_entries_are_reduced_to_the_name() -> None:
    provider = _Provider(
        {
            "tags": ["Insurance — Policies and premium notices", "Club — something else"],
            "correspondent": f"Example Insurance — {_LONG[:120].rstrip()}",
        }
    )

    suggestion = await _analyze(provider)

    # Only an exact copy of an entry is cut; the policy then drops the unknown value.
    assert suggestion.tags == ["Insurance"]
    assert suggestion.correspondent == "Example Insurance"


@pytest.mark.asyncio
async def test_unreadable_library_does_not_stop_the_analysis(monkeypatch: pytest.MonkeyPatch) -> None:
    def _broken() -> None:
        raise OSError("database is locked")

    monkeypatch.setattr("backend.entity_hints.AsyncSessionLocal", _broken)
    provider = _Provider()

    await _analyze(provider)

    assert "Tags: Inbox, Insurance, Club, Hidden" in _available(provider.prompt)


def test_copied_entry_is_reduced_when_name_and_description_contain_the_separator() -> None:
    hints = EntityHints(descriptions={"Example Bank — Savings": "statements — yearly"})

    assert hints.bare_name("Example Bank — Savings — statements — yearly") == "Example Bank — Savings"
    assert hints.bare_name("Example Bank — Savings") == "Example Bank — Savings"
