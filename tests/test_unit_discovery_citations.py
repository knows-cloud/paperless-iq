"""Discovery: passage labels in the context, citations of the answer checked against them (D-62)."""

from __future__ import annotations

import time

import pytest

from backend.discovery.citations import Source, label_passages, resolve_citations
from backend.orm_models import ConversationSessionORM
from backend.vectors import Candidate
from tests.test_unit_discovery_context import _Hits
from tests.test_unit_discovery_rewrite import _post, _Provider, session_factory  # noqa: F401 - fixture


def _chunk(doc_id: int, index: int, passage: str, score: float = 0.9) -> Candidate:
    return Candidate(document_id=doc_id, chunk_index=index, title="Doc", passage=passage, score=score)


def _sources() -> list[Source]:
    """Document 1 with the passages a and b, document 2 with a."""
    return label_passages([_chunk(1, 0, "one"), _chunk(2, 0, "two"), _chunk(1, 5, "three")], str)[1]


def test_passages_are_numbered_by_document_and_lettered_within_it():
    context, sources = label_passages(
        [_chunk(7, 0, "one", 0.5), _chunk(8, 0, "two", 0.4), _chunk(7, 5, "three", 0.6)],
        lambda _url: "https://example.com/doc",
    )

    assert [s["deeplink_url"] for s in sources] == ["https://example.com/doc"] * 2

    assert context == "[1a] Doc (ID 7)\none\n\n[2a] Doc (ID 8)\ntwo\n\n[1b] Doc (ID 7)\nthree"
    assert [(s["document_id"], s["score"], s["cited"]) for s in sources] == [(7, 0.6, False), (8, 0.4, False)]
    assert [(p["label"], p["text"]) for p in sources[0]["passages"]] == [("a", "one"), ("b", "three")]


@pytest.mark.parametrize(
    ("answer", "cleaned", "cited"),
    [
        ("Yes [1b].", "Yes [1b].", ["1", "1b"]),
        ("Both [1a, 2a] agree [1b;2a].", "Both [1a][2a] agree [1b][2a].", ["1", "1a", "1b", "2", "2a"]),
        ("All of it [1].", "All of it [1].", ["1"]),
        ("Passage unknown [2c].", "Passage unknown [2].", ["2"]),
        ("Made up [3a]. Also [0] and [9][1a].", "Made up. Also and[1a].", ["1", "1a"]),
        ("Mixed [1a, 7].", "Mixed [1a].", ["1", "1a"]),
        ("Short [1a, b] and [1a,b;2a].", "Short [1a][1b] and [1a][1b][2a].", ["1", "1a", "1b", "2", "2a"]),
        ("Made up [7a, b].", "Made up.", []),
        ("Upper [1B].", "Upper [1b].", ["1", "1b"]),
        ("Full width [１a], Arabic [٢].", "Full width [1a], Arabic [2].", ["1", "1a", "2"]),
        ("- [7] item\n> [8] quote", "- item\n> quote", []),
        ("In [2024], `x[9]` and\n```\ny[9]\n```", "In [2024], `x[9]` and\n```\ny[9]\n```", []),
    ],
)
def test_citations_are_checked_against_the_passages(answer, cleaned, cited):
    sources = _sources()

    assert resolve_citations(answer, sources) == cleaned
    marked = [str(n) for n, s in enumerate(sources, start=1) if s["cited"]]
    marked += [f"{n}{p['label']}" for n, s in enumerate(sources, start=1) for p in s["passages"] if p["cited"]]
    assert sorted(marked) == cited


def test_a_long_run_of_spaces_is_checked_in_linear_time():
    answer = "x" + " " * 40_000 + "y [1a]"
    started = time.perf_counter()

    assert resolve_citations(answer, _sources()) == answer
    assert time.perf_counter() - started < 1  # quadratic backtracking takes seconds


async def test_the_route_cleans_the_answer_and_marks_the_cited_passage(session_factory):  # noqa: F811
    class _Citing(_Provider):
        async def chat(self, messages: list[dict[str, str]], max_tokens: int) -> str:
            self.messages = messages
            return "It ends in May [1b] [4a]."

    provider = _Citing("unused")
    response, _ = await _post(provider, _Hits([_chunk(1, 0, "first"), _chunk(1, 5, "second"), _chunk(2, 0, "other")]))

    assert "[1b] Doc (ID 1)\nsecond" in provider.messages[-1]["content"]
    assert response["answer"] == "It ends in May [1b]."
    assert [s["cited"] for s in response["sources"]] == [True, False]
    assert [p["cited"] for p in response["sources"][0]["passages"]] == [False, True]
    # The next turn must not see the removed citation again.
    async with session_factory() as db:
        stored = await db.get(ConversationSessionORM, response["session_id"])
    assert stored.turns[-1]["content"] == "It ends in May [1b]."
