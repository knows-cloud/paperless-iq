"""Sentence chunking over line breaks, and which installations get it (D-63)."""

from __future__ import annotations

import json

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.orm_models import SettingsORM
from backend.settings_service import SettingsService
from backend.vectors.chunking import _chunk, _join_chunks  # pyright: ignore[reportPrivateUsage]

# OCR-like text: lines and paragraphs, hardly any punctuation.
_LINES = [f"Item {i:02d}   {i}0,00 EUR" for i in range(40)]
_OCR = "Example Invoice\n\n" + "\r\n".join(_LINES[:20]) + "  \n \n" + "\n".join(_LINES[20:])


def _lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


@pytest.mark.parametrize("overlap", [0, 30, 60])
def test_chunks_break_between_lines_and_keep_them(overlap):
    chunks = _chunk(_OCR, 100, overlap, "sentence")

    assert all(set(_lines(chunk)) <= set(_lines(_OCR)) for chunk in chunks)
    merged = chunks[0]
    for previous, chunk in zip(chunks, chunks[1:]):
        merged = _join_chunks(merged, previous, chunk, 100, overlap, "sentence")
    assert _lines(merged) == _lines(_OCR)


def test_carried_overlap_never_pushes_a_chunk_past_the_size():
    text = "\n".join(["a" * 30, "b" * 30, "c" * 90, "d" * 30])

    chunks = _chunk(text, 100, 80, "sentence")

    assert max(map(len, chunks)) <= 100


def test_long_whitespace_run_without_line_break_stays_fast():
    chunks = _chunk("start" + " " * 200_000 + "end", 100, 20, "sentence")

    assert chunks[0].startswith("start")  # a quadratic boundary search would hang here


def test_blank_text_has_no_chunks():
    assert _chunk(" \n" * 100, 100, 20, "sentence") == []


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        (None, "sentence"),  # new installation: no row yet
        ({}, "char"),  # saved before the setting existed
        ({"chunk_strategy": "char"}, "char"),
        ({"chunk_strategy": "sentence"}, "sentence"),
    ],
)
async def test_only_new_installations_default_to_sentence(monkeypatch, stored, expected):
    monkeypatch.delenv("PIQ_CHUNK_STRATEGY", raising=False)
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(SettingsORM.metadata.create_all, tables=[SettingsORM.__table__])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("backend.database.AsyncSessionLocal", sessions)
    if stored is not None:
        data = {"llm_provider": "ollama", "llm_model": "llama3", **stored}
        async with sessions() as session:
            session.add(SettingsORM(id=1, config_json=json.dumps(data)))
            await session.commit()

    service = SettingsService()
    await service.load_from_db()

    assert service.config.chunk_strategy == expected
    await engine.dispose()
