"""resolve_to_existing, and its two users: the creation policy and the dedup candidates (D-49)."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from backend.analyzer import _apply_creation_policy
from backend.grooming import GroomingService
from backend.models import MetadataSuggestion, PaperlessIQConfig
from backend.name_matching import resolve_to_existing
from backend.orm_models import EntityDescriptionORM, GroomingDismissalORM

_CONFIG = PaperlessIQConfig(llm_provider="ollama", llm_model="m")


@pytest.mark.parametrize(
    ("name", "existing"),
    [
        ("example insurance", "Example Insurance"),
        ("Beispiel Buero", "Beispiel Büro"),  # transliterated umlaut: a near spelling
        ("Beispiel Buro", "Beispiel Büro"),
        ("Insurances", "Insurance"),
        ("Example Insurances", "Example Insurance"),
        ("Invoice 2023", None),  # another number is another entity
        ("Example Bahn", None),  # "Example Bank" exists
        ("Northern Example Bahn", None),  # as above, with a long common rest
        ("Holiday", None),
    ],
)
def test_resolve_normalises_and_accepts_only_near_spellings(name: str, existing: str | None) -> None:
    candidates = [
        "Example Insurance", "Beispiel Büro", "Insurance", "Invoice 2024", "Example Bank", "Northern Example Bank",
    ]
    assert resolve_to_existing(name, candidates) == existing


@pytest.mark.parametrize(
    ("name", "existing"),
    [
        # an extra word
        ("Tax not deductible household expenses", "Tax deductible household expenses"),
        ("Insurance documents", "Insurance documents B"),
        ("Health insurance contracts UK", "Health insurance contracts"),
        # one different part of a path or hyphenated name
        ("Archive/Household/Insurance/Car", "Archive/Household/Insurance/Cat"),
        ("Insurance-contracts-car", "Insurance-contracts-cat"),
        # one different word in a longer name
        ("Insurance Julia", "Insurance Julian"),
        ("Contract Anna", "Contract Hanna"),
        # nothing but separators is no name
        ("-", "/"),
    ],
)
def test_resolve_refuses_a_different_word(name: str, existing: str) -> None:
    assert resolve_to_existing(name, [existing]) is None


@pytest.mark.parametrize(
    ("name", "existing"),
    [
        ("Beispiel Buero", "Beispiel Büro"),
        ("Beispiel Büro", "Beispiel Buero"),
        ("Example-Insurance", "Example Insurance"),
        ("Householdinsurance", "Household insurance"),
        ("Insurance/Contracts", "Insurance/Contract"),
    ],
)
def test_resolve_ignores_separators_and_written_out_umlauts(name: str, existing: str) -> None:
    assert resolve_to_existing(name, [existing]) == existing


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("Anmeldebestätigung", "Abmeldebestätigung"),
        ("Gewerbeanmeldung", "Gewerbeabmeldung"),
        ("Wertpapierkaufsabrechnung", "Wertpapierverkaufsabrechnung"),
        ("Arbeitsunfähigkeitsbescheinigung", "Arbeitsfähigkeitsbescheinigung"),
        ("Immobilienkaufvertrag", "Immobilienverkaufvertrag"),
        ("Sozialversicherungsbeitragspflicht", "Sozialversicherungsbeitragspflichtfrei"),  # more than an ending
        ("Atypical", "Typical"),  # the added letter is the first one
    ],
)
def test_resolve_refuses_a_long_word_with_another_meaning(first: str, second: str) -> None:
    assert resolve_to_existing(first, [second]) is None
    assert resolve_to_existing(second, [first]) is None


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("Einkommenssteuer", "Einkommensteuer"),
        ("Krankenversicherungen", "Krankenversicherung"),
        ("Contracts", "Contract"),
    ],
)
def test_resolve_accepts_an_added_letter_or_ending(first: str, second: str) -> None:
    assert resolve_to_existing(first, [second]) == second
    assert resolve_to_existing(second, [first]) == first


def test_resolve_prefers_the_exact_name_and_refuses_to_guess() -> None:
    assert resolve_to_existing("koln", ["Köln", "Koln"]) == "Koln"
    assert resolve_to_existing("KÖLN ", ["Köln", "Koln"]) is None
    # dots dropped and umlaut written out point to different names
    assert resolve_to_existing("Müller", ["Muller", "Mueller"]) is None


@pytest.mark.parametrize(
    ("name", "candidates", "existing"),
    [
        ("Example", ["Example Insurance Ltd.", "Other"], "Example Insurance Ltd."),
        ("Example Insurance Ltd.", ["Example Insurance", "Other"], "Example Insurance"),
        ("Example, Inc.", ["Example"], "Example"),
        ("Example", ["Example Bank", "Example Post"], None),  # ambiguous
        ("Insurance", ["Example Insurance"], None),  # not the leading words
        ("Exam", ["Example Insurance"], None),  # not a whole word
        ("Ex", ["Ex Libris"], None),  # too short to mean anything
    ],
)
def test_resolve_short_and_full_company_names(name: str, candidates: list[str], existing: str | None) -> None:
    assert resolve_to_existing(name, candidates, short_forms=True) == existing
    assert resolve_to_existing(name, candidates) is None


async def test_creation_policy_maps_to_the_paperless_name() -> None:
    suggestion = MetadataSuggestion(
        id=uuid4(),
        document_id=1,
        status="pending",
        created_at="2024-01-01T00:00:00Z",
        tags=["Insurances", "insurance", "Holiday", "Tax"],
        correspondent="Example",
        document_type="Contracts",
        storage_path="Home Office",
        llm_provider="ollama",
        llm_model="m",
        analysis_mode="ocr",
        prompt_used="",
        raw_llm_response="",
    )

    result = await _apply_creation_policy(
        suggestion,
        _CONFIG,
        None,  # pyright: ignore[reportArgumentType]  # every list is passed in
        all_tags=["Insurance", "Tax return"],
        all_correspondents=["Example Insurance Ltd."],
        all_document_types=["Contract"],
        all_storage_paths=["Home"],
    )

    assert result.tags == ["Insurance"]  # once, and "Tax" is not "Tax return"
    assert result.correspondent == "Example Insurance Ltd."
    assert result.document_type == "Contract"
    assert result.storage_path is None  # short forms are for correspondents only


async def _dedup_names(session: AsyncSession, entity_type: str, *names: str) -> list[set[str]]:
    for entity_id, name in enumerate(names, start=1):
        session.add(EntityDescriptionORM(entity_type=entity_type, entity_id=entity_id, name_snapshot=name))
    await session.commit()
    service = GroomingService(session, None, None, _CONFIG)
    return [{e["name"] for e in c["entities"]} for c in await service.get_dedup_candidates(entity_type)]


async def test_dedup_pairs_short_and_full_correspondent_names(db_engine) -> None:
    async with AsyncSession(db_engine, expire_on_commit=False) as db_session:
        names = ("Example", "Example Insurance Ltd.", "Sample Bank", "Sample Post", "Sample")

        assert await _dedup_names(db_session, "correspondent", *names) == [{"Example", "Example Insurance Ltd."}]


async def test_dedup_keeps_short_and_full_tags_apart(db_engine) -> None:
    async with AsyncSession(db_engine, expire_on_commit=False) as db_session:
        assert await _dedup_names(db_session, "tag", "Tax", "Tax return documents") == []


async def test_dedup_respects_a_dismissed_short_form_pair(db_engine) -> None:
    async with AsyncSession(db_engine, expire_on_commit=False) as db_session:
        db_session.add(GroomingDismissalORM(
            entity_type="correspondent", entity_id=1, other_entity_id=2, document_id=0, action="dedup",
        ))

        assert await _dedup_names(db_session, "correspondent", "Example", "Example Insurance Ltd.") == []
