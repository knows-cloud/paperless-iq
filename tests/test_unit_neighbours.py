"""Neighbour chunks merged into passages (D-60)."""

from __future__ import annotations

import pytest

from backend.vectors import ChromaVectorStore, QdrantVectorStore
from backend.vectors.base import Candidate
from backend.vectors.chunking import _chunk, _join_chunks  # pyright: ignore[reportPrivateUsage]
from tests.test_unit_qdrant_hybrid import _MockLLMProvider

pytestmark = pytest.mark.filterwarnings("ignore::UserWarning")

# Unique words, so a passage identifies where it was cut.
_TEXT = " ".join(f"word{i:03d}" + ("." if i % 7 == 6 else "") for i in range(120))


@pytest.mark.parametrize("strategy", ["char", "sentence"])
@pytest.mark.parametrize(
    ("size", "overlap"), [(100, 0), (100, 30), (100, 99), (60, 25), (40, 10), (2000, 200)]
)
def test_joining_all_chunks_restores_the_text(strategy, size, overlap):
    chunks = _chunk(_TEXT, size, overlap, strategy)
    merged = chunks[0]
    for previous, chunk in zip(chunks, chunks[1:]):
        merged = _join_chunks(merged, previous, chunk, size, overlap, strategy)

    if strategy == "char":
        assert merged == _TEXT
    elif overlap or size > 100:  # without overlap, a split long sentence keeps a break inside a word
        assert merged.split() == _TEXT.split()


def test_coincidental_match_inside_a_word_is_kept():
    joined = _join_chunks("It ends here.", "It ends here.", ". Next one.", 100, 5, "sentence")

    assert joined == "It ends here.\n. Next one."


@pytest.mark.parametrize(
    ("strategy", "text", "size", "stored_overlap", "overlap", "expected"),
    [
        # Chunk overlap raised without a re-index: a chance match must not be removed.
        ("char", "Total 1000.00 EUR", 8, 0, 5, "Total 1000.00 EUR"),
        ("char", "Total 1000", 9, 0, 5, "Total 1000"),
        ("sentence", "Sum 55 EUR", 5, 0, 5, "Sum 5\n5 EUR"),
        # Unchanged settings: a short last sentence that also ends the one before.
        ("sentence", "Paid 10. 0.", 9, 5, 5, "Paid 10.\n0."),
    ],
)
async def test_chance_match_between_chunks_deletes_nothing(
    strategy, text, size, stored_overlap, overlap, expected
):
    store = QdrantVectorStore(
        _MockLLMProvider(),
        url=":memory:",
        collection_name="neighbours_chance",
        chunk_size=size,
        chunk_overlap=stored_overlap,
        chunk_strategy=strategy,
    )
    await store.upsert(1, text, {"title": "One"})
    store._chunk_overlap = overlap
    chunk = _chunk(text, size, stored_overlap, strategy)[1]

    [passage] = await store.with_neighbours([Candidate(1, "t", chunk, 0.5, chunk_index=1)])

    assert passage.passage == expected


async def _store(collection: str) -> QdrantVectorStore:
    store = QdrantVectorStore(
        _MockLLMProvider(), url=":memory:", collection_name=collection, chunk_size=100, chunk_overlap=20
    )
    await store.upsert(1, _TEXT, {"title": "One"})
    await store.upsert(2, _TEXT.upper(), {"title": "Two"})
    return store


def _hit(doc_id: int, index: int) -> Candidate:
    text = _TEXT if doc_id == 1 else _TEXT.upper()
    chunk = _chunk(text, 100, 20, "char")[index]
    return Candidate(document_id=doc_id, chunk_index=index, title="t", passage=chunk, score=0.5)


def _span(first: int, last: int) -> str:
    """The text covered by the chunks ``first``..``last`` (size 100, overlap 20)."""
    return _TEXT[first * 80 : last * 80 + 100]


async def test_hit_gets_the_chunk_before_and_after():
    store = await _store("neighbours_one")

    [passage] = await store.with_neighbours([_hit(1, 5)])

    assert passage.passage == _span(4, 6)
    assert (passage.document_id, passage.chunk_index, passage.score, passage.title) == (1, 5, 0.5, "t")


async def test_overlapping_and_touching_windows_become_one_passage_in_rank_order():
    store = await _store("neighbours_merge")
    last = len(_chunk(_TEXT, 100, 20, "char")) - 1

    passages = await store.with_neighbours(
        [_hit(1, 8), _hit(2, 0), _hit(1, 0), _hit(1, 5), _hit(1, last)]
    )

    assert [(p.document_id, p.passage) for p in passages] == [
        (1, _span(4, 9)),  # hits 8 and 5: windows 7-9 and 4-6 touch
        (2, _span(0, 1).upper()),  # nothing before the first chunk
        (1, _span(0, 1)),
        (1, _span(last - 1, last)),  # nothing after the last chunk
    ]


async def test_chroma_keeps_the_hits(tmp_path):
    store = ChromaVectorStore(_MockLLMProvider(), persist_directory=str(tmp_path))
    hits = [_hit(1, 5)]

    assert await store.with_neighbours(hits) == hits


async def test_failed_load_keeps_the_hits(monkeypatch, caplog):
    store = await _store("neighbours_fail")

    async def _fail(**_kwargs):
        raise RuntimeError("unreachable")

    monkeypatch.setattr(store._client, "retrieve", _fail)
    hits = [_hit(1, 5)]

    assert await store.with_neighbours(hits) == hits
    assert "Loading neighbour chunks failed" in caplog.text
    assert await store.with_neighbours([]) == []
