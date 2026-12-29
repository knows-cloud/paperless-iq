"""Discovery context: at most three chunks per document, filled up to a token budget (D-61)."""

from __future__ import annotations

from typing import Any

import pytest

from backend.settings_service import _settings_svc
from backend.vectors import Candidate, SearchTrace
from backend.vectors.neighbours import merge_passages, neighbour_keys
from tests.test_unit_discovery_rewrite import _post, _Provider, _Store, session_factory  # noqa: F401 - fixture


def _chunk(doc_id: int, index: int, passage: str) -> Candidate:
    return Candidate(document_id=doc_id, chunk_index=index, title="Doc", passage=passage, score=0.9)


class _Hits(_Store):
    """Returns fixed hits; ``widened`` replaces the passage of a ``(document, chunk)`` as neighbours would."""

    def __init__(self, hits: list[Candidate], widened: dict[tuple[int, int], str] | None = None) -> None:
        super().__init__()
        self.hits = hits
        self.widened = widened or {}

    async def query_chunks(
        self,
        text: str,
        top_n_chunks: int,
        entity_filter: dict[str, Any] | None = None,
        top_n_documents: int = 0,
        trace: SearchTrace | None = None,
    ) -> list[Candidate]:
        return self.hits

    async def with_neighbours(self, hits: list[Candidate]) -> list[Candidate]:
        return [
            _chunk(c.document_id, c.chunk_index, self.widened.get((c.document_id, c.chunk_index), c.passage))
            for c in hits
        ]


async def _discover(store: _Hits) -> tuple[str, list[dict[str, Any]]]:
    provider = _Provider("unused")
    response, _ = await _post(provider, store)
    return provider.messages[-1]["content"], response["sources"]


async def test_a_document_gives_at_most_three_chunks_then_others_follow(session_factory):  # noqa: F811
    hits = [_chunk(1, i, f"first-{i}.") for i in range(6)] + [_chunk(2, 0, "second-0.")]

    context, sources = await _discover(_Hits(hits))

    assert [f"first-{i}." in context for i in range(6)] == [True, True, True, False, False, False]
    assert "second-0." in context
    assert [s["document_id"] for s in sources] == [1, 2]


@pytest.mark.parametrize(("budget", "documents"), [(1000, [1, 2]), (2000, [1, 2, 3, 4])])
async def test_the_context_is_filled_up_to_the_token_budget(
    session_factory, monkeypatch, budget, documents  # noqa: F811
):
    monkeypatch.setattr(_settings_svc.config, "discovery_context_tokens", budget)
    hits = [_chunk(doc_id, 0, "x" * 1400) for doc_id in range(1, 5)]

    _, sources = await _discover(_Hits(hits))

    assert [s["document_id"] for s in sources] == documents


async def test_nothing_found_is_flagged_without_a_message_or_an_llm_call(session_factory):  # noqa: F811
    provider = _Provider("unused")

    response, _ = await _post(provider, _Hits([]))

    assert (response["no_results"], response["answer"], response["sources"]) == (True, "", [])
    assert not provider.messages


async def test_neighbours_that_do_not_fit_are_dropped_before_the_match(session_factory, monkeypatch):  # noqa: F811
    monkeypatch.setattr(_settings_svc.config, "discovery_context_tokens", 1000)
    hits = [_chunk(1, 0, "best match"), _chunk(2, 0, "second match"), _chunk(3, 0, "y" * 4000), _chunk(4, 0, "last")]
    widened = {(1, 0): "best match " + "n" * 4000, (2, 0): "second match and its neighbour"}

    context, sources = await _discover(_Hits(hits, widened))

    assert "best match\n" in context and "nnn" not in context
    assert "second match and its neighbour" in context
    assert [s["document_id"] for s in sources] == [1, 2, 4]  # 3 does not fit at all
    assert [[p["text"] for p in s["passages"]] for s in sources] == [
        ["best match"],
        ["second match and its neighbour"],
        ["last"],
    ]


async def test_the_best_match_is_sent_even_if_it_alone_exceeds_the_budget(session_factory, monkeypatch):  # noqa: F811
    monkeypatch.setattr(_settings_svc.config, "discovery_context_tokens", 1000)

    context, sources = await _discover(_Hits([_chunk(1, 0, "z" * 4000), _chunk(2, 0, "w" * 4000)]))

    assert "z" * 4000 in context
    assert [s["document_id"] for s in sources] == [1]


class _Merging(_Hits):
    """Widens as Qdrant does: the real ``merge_passages`` over the stored chunks."""

    def __init__(self, hits: list[Candidate], stored: dict[tuple[int, int], str]) -> None:
        super().__init__(hits)
        self.stored = stored

    async def with_neighbours(self, hits: list[Candidate]) -> list[Candidate]:
        texts = {key: self.stored[key] for key in neighbour_keys(hits) if key in self.stored}
        return merge_passages(hits, texts, 500, 0, "char")


def _document(doc_id: int) -> dict[tuple[int, int], str]:
    return {(doc_id, i): f"<{doc_id}:{i}>".ljust(500, ".") for i in range(30)}


async def test_every_match_of_a_merged_passage_that_does_not_fit_is_tried(session_factory, monkeypatch):  # noqa: F811
    monkeypatch.setattr(_settings_svc.config, "discovery_context_tokens", 1000)
    stored = _document(1)
    hits = [_chunk(1, i, stored[1, i]) for i in (4, 6, 8)]  # one passage, chunks 3 to 9

    context, _ = await _discover(_Merging(hits, stored))

    assert [context.count(f"<1:{i}>") for i in range(3, 10)] == [0, 1, 0, 1, 0, 1, 0]


async def test_a_long_match_stops_no_other_one_and_none_is_sent_twice(session_factory, monkeypatch):  # noqa: F811
    monkeypatch.setattr(_settings_svc.config, "discovery_context_tokens", 1000)
    stored = {**_document(1), **_document(2), (1, 4): "<1:4>".ljust(4000, ".")}
    # Document 1 has two passages: chunks 3 to 6 and 19 to 21.
    hits = [_chunk(doc, i, stored[doc, i]) for doc, i in ((2, 0), (1, 4), (1, 5), (1, 20))]

    context, sources = await _discover(_Merging(hits, stored))

    assert [context.count(f"<{key}>") for key in ("2:0", "1:4", "1:5", "1:20")] == [1, 0, 1, 1]
    assert [s["document_id"] for s in sources] == [2, 1]


async def test_a_passage_takes_no_match_from_another_passage(session_factory, monkeypatch):  # noqa: F811
    monkeypatch.setattr(_settings_svc.config, "discovery_context_tokens", 1000)
    stored = {**_document(1), **_document(2), (1, 4): "<1:4>".ljust(4000, ".")}
    # Chunk 22 was merged into the passage of chunk 20, not into the oversized one of chunk 4.
    hits = [_chunk(doc, i, stored[doc, i]) for doc, i in ((2, 0), (1, 4), (1, 20), (1, 22))]

    context, _ = await _discover(_Merging(hits, stored))

    assert context.index("<1:20>") < context.index("<1:22>")


async def test_an_unmerged_neighbour_keeps_its_rank(session_factory, monkeypatch):  # noqa: F811
    monkeypatch.setattr(_settings_svc.config, "discovery_context_tokens", 1000)
    # ChromaDB: chunk 5 lies next to chunk 4 but is a passage of its own, ranked after document 3.
    hits = [_chunk(2, 0, "a" * 2000), _chunk(1, 4, "b" * 2000), _chunk(3, 0, "c" * 900), _chunk(1, 5, "d" * 900)]

    context, _ = await _discover(_Hits(hits))

    assert ["a" * 2000 in context, "c" * 900 in context, "d" * 900 in context] == [True, True, False]


async def test_the_header_counts_towards_the_budget(session_factory, monkeypatch):  # noqa: F811
    monkeypatch.setattr(_settings_svc.config, "discovery_context_tokens", 1000)

    # The two texts alone are exactly the budget.
    _, sources = await _discover(_Hits([_chunk(1, 0, "x" * 1500), _chunk(2, 0, "y" * 1500)]))

    assert [s["document_id"] for s in sources] == [1]
