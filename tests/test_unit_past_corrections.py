"""Which earlier corrections reach the analysis prompt, and in what form (D-51)."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from backend import past_corrections
from backend.entity_hints import EntityHints
from backend.orm_models import SuggestionFeedbackORM
from backend.vectors import SimilarDocument

_ID_MAPS = {
    "tag": {1: "inbox", 2: "alpha", 3: "beta", 4: "hidden"},
    "correspondent": {1: "Example Ltd", 2: "Other Ltd"},
    "document_type": {1: "Letter", 2: "Invoice"},
}


@pytest.fixture
def factory(db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> async_sessionmaker[AsyncSession]:
    maker = async_sessionmaker(bind=db_engine, expire_on_commit=False)
    monkeypatch.setattr(past_corrections, "AsyncSessionLocal", maker)
    return maker


def _row(document_id: int, field: str, suggested: Any, applied: Any, suggestion: str = "") -> SuggestionFeedbackORM:
    return SuggestionFeedbackORM(
        suggestion_id=suggestion or f"s{document_id}",
        document_id=document_id,
        field=field,
        outcome="approved",
        suggested=suggested,
        applied=applied,
        changed=suggested != applied,
    )


async def _store(factory: async_sessionmaker[AsyncSession], *rows: SuggestionFeedbackORM) -> None:
    async with factory() as session:
        for row in rows:  # one by one: the block is ordered by insertion
            session.add(row)
            await session.flush()
        await session.commit()


def _neighbour(document_id: int, correspondent: str = "", document_type: str = "") -> SimilarDocument:
    return SimilarDocument("", correspondent, document_type, [], {}, "", "", 0.5, document_id)


async def _block(
    similar: list[SimilarDocument],
    doc_meta: dict[str, Any] | None = None,
    hints: dict[str, EntityHints] | None = None,
    custom_field_defs: list[dict[str, Any]] | None = None,
) -> list[str]:
    block = await past_corrections.past_corrections_block(
        doc_meta or {"id": 99}, similar, _ID_MAPS, hints or {}, ["Home"], custom_field_defs or [], 1
    )
    return block.splitlines()[1:]


async def test_neighbours_are_related_but_the_document_itself_and_others_are_not(factory) -> None:
    await _store(
        factory,
        _row(5, "title", "a", "b"),
        _row(6, "title", "unrelated", "x"),
        _row(99, "title", "own", "answer"),
        _row(5, "correspondent", "Example Ltd", "Example Ltd"),  # kept as suggested: no correction
    )

    assert await _block([_neighbour(5), _neighbour(99)]) == ['- title: suggested "a", user set "b"']


async def test_voted_and_current_entities_relate_a_suggestion(factory) -> None:
    await _store(
        factory,
        # Found by the applied correspondent, although that field needed no correction.
        _row(20, "correspondent", "Example Ltd", "Example Ltd"),
        _row(20, "title", "voted", "x"),
        # Found by the wrong type the model suggested back then.
        _row(21, "document_type", "Invoice", "Letter"),
        _row(22, "correspondent", "Other Ltd", "Other Ltd"),
        _row(22, "title", "not voted first", "x"),
    )
    similar = [_neighbour(1, "Example Ltd"), _neighbour(2, "Example Ltd"), _neighbour(3, "Other Ltd")]

    assert await _block(similar, {"id": 99, "document_type": 2}) == [
        '- document type: suggested "Invoice", user set "Letter"',
        '- title: suggested "voted", user set "x"',
    ]


async def test_five_distinct_corrections_newest_first(factory) -> None:
    rows = [_row(5, "title", f"t{n}", "x", f"s{n}") for n in range(7)]
    await _store(factory, *rows, _row(5, "title", "t6", "x", "again"))

    lines = await _block([_neighbour(5)])

    assert lines == [f'- title: suggested "t{n}", user set "x"' for n in (6, 5, 4, 3, 2)]


async def test_merged_excluded_and_inbox_entities_are_not_offered_again(factory) -> None:
    await _store(
        factory,
        _row(5, "correspondent", "Example Ltd", "Merged away"),
        _row(5, "document_type", "Invoice", "Letter", "a"),  # the applied type is excluded
        _row(5, "storage_path", "Home", None),
        _row(5, "tags", ["alpha", "hidden"], ["beta", "gone", "inbox", "hidden2"]),
        _row(5, "tags", ["inbox"], [], "b"),
    )
    hints = {"tag": EntityHints(frozenset({"hidden"})), "document_type": EntityHints(frozenset({"Letter"}))}

    assert await _block([_neighbour(5)], hints=hints) == [
        '- tags: user removed "alpha"; added "beta"',
        '- storage path: suggested "Home", user set none',
    ]


async def test_custom_fields_show_only_what_changed_with_option_labels(factory) -> None:
    definitions = [
        {"name": "Interval", "data_type": "select", "extra_data": {"select_options": [{"id": "a1", "label": "Year"}]}},
        {"name": "Amount", "data_type": "integer"},
    ]
    await _store(
        factory,
        _row(5, "custom_fields", {"Interval": "Year", "Amount": 1}, {"Interval": "a1", "Amount": 2}),
        _row(5, "custom_fields", {"Interval": "Year"}, {"Interval": "a1"}, "same"),  # only the form differs
    )

    assert await _block([_neighbour(5)], custom_field_defs=definitions) == [
        "- custom fields: suggested Amount: 1, user set Amount: 2"
    ]


async def test_a_malformed_stored_value_does_not_break_the_analysis(factory) -> None:
    # Edits are not validated; an object cannot be looked up in the set of excluded names.
    await _store(factory, _row(5, "title", "a", "b"), _row(5, "tags", [{"a": 1}], [], "bad"))

    assert await _block([_neighbour(5)]) == ['- title: suggested "a", user set "b"']


async def test_entity_names_are_never_cut_but_titles_are(factory, monkeypatch: pytest.MonkeyPatch) -> None:
    name, title = "n" * 130, "t" * 130
    monkeypatch.setitem(_ID_MAPS, "correspondent", {1: name})
    await _store(factory, _row(5, "correspondent", None, name), _row(5, "title", title, "x"))

    assert await _block([_neighbour(5)]) == [
        f'- title: suggested "{"t" * 120}", user set "x"',
        f'- correspondent: suggested none, user set "{name}"',
    ]


async def test_typed_names_are_read_as_paperless_spells_them(factory) -> None:
    await _store(
        factory,
        _row(5, "correspondent", None, "example ltd"),
        _row(5, "tags", ["Alpha"], ["alpha"], "a"),  # only the case differs: no correction
        _row(5, "tags", ["Hidden", "Beta"], [], "b"),
        _row(5, "document_type", "letter", "Letter", "c"),
    )
    hints = {"tag": EntityHints(frozenset({"hidden"}))}

    assert await _block([_neighbour(5)], hints=hints) == [
        '- tags: user removed "beta"',
        '- correspondent: suggested none, user set "Example Ltd"',
    ]


async def test_a_suggestion_stored_in_other_case_is_related(factory) -> None:
    await _store(factory, _row(20, "correspondent", "example ltd", "Other Ltd"))

    assert await _block([_neighbour(1, "Example Ltd")]) == [
        '- correspondent: suggested "Example Ltd", user set "Other Ltd"'
    ]


async def test_unreadable_feedback_leaves_the_block_out(monkeypatch: pytest.MonkeyPatch) -> None:
    def _broken() -> None:
        raise RuntimeError("no database")

    monkeypatch.setattr(past_corrections, "AsyncSessionLocal", _broken)

    assert await _block([_neighbour(5)]) == []
