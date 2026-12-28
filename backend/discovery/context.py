"""Which of the retrieved chunks the Discovery answer reads (D-61)."""

from __future__ import annotations

from collections import Counter

from backend.vectors import Candidate
from backend.vectors.base import format_passage_header

MAX_CHUNKS_PER_DOCUMENT = 3  # so that one long document cannot crowd out the others
# shortcut: no tokenizer. 3 characters per token is on the safe side for German and English but
# counts e.g. Japanese far too low; use the provider's tokenizer if that matters.
_CHARS_PER_TOKEN = 3


def cap_per_document(chunks: list[Candidate]) -> list[Candidate]:
    """The chunks with text, in their order, at most ``MAX_CHUNKS_PER_DOCUMENT`` of each document."""
    taken: Counter[int] = Counter()
    kept: list[Candidate] = []
    for chunk in chunks:
        if chunk.passage and taken[chunk.document_id] < MAX_CHUNKS_PER_DOCUMENT:
            taken[chunk.document_id] += 1
            kept.append(chunk)
    return kept


def _tokens(passage: Candidate) -> int:
    return (len(format_passage_header(passage)) + len(passage.passage)) // _CHARS_PER_TOKEN


def fill_token_budget(passages: list[Candidate], hits: list[Candidate], budget: int) -> list[Candidate]:
    """The passages, best first, that fit into ``budget`` tokens.

    ``passages`` come from ``with_neighbours(hits)``. One that does not fit is cut back to its
    matched chunk, and left out if that does not fit either. The best match is always kept.
    """
    matches = {(c.document_id, c.chunk_index): c for c in reversed(hits)}  # the first of a key wins
    chosen: list[Candidate] = []
    for passage in passages:
        fits = _tokens(passage) <= budget
        entry = passage if fits else matches[passage.document_id, passage.chunk_index]
        if not chosen or _tokens(entry) <= budget:
            chosen.append(entry)
            budget -= _tokens(entry)
    return chosen
