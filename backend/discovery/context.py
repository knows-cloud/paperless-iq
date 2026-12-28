"""Which of the retrieved chunks the Discovery answer reads (D-61)."""

from __future__ import annotations

from collections import Counter

from backend.vectors import Candidate
from backend.vectors.base import format_passage_header
from backend.vectors.neighbours import neighbour_keys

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

    ``passages`` come from ``with_neighbours(hits)``. One that does not fit is replaced by the
    matched chunks it was made of, without their neighbours: each is tried, best first, and left
    out if it does not fit. The best match is always kept.
    """
    keys = neighbour_keys(hits)
    # Matches without a passage of their own: they were merged into another one.
    merged = {(c.document_id, c.chunk_index) for c in hits} - {(p.document_id, p.chunk_index) for p in passages}
    chosen: list[Candidate] = []
    for passage in passages:
        entries = [passage]
        if _tokens(passage) > budget:
            entries = [
                h
                for h in hits
                if h.document_id == passage.document_id
                and (h.chunk_index == passage.chunk_index or (h.document_id, h.chunk_index) in merged)
                # an unbroken run of chunks leads from the match to the passage's own
                and all((h.document_id, i) in keys for i in range(*sorted((h.chunk_index, passage.chunk_index))))
            ]
        for entry in entries:
            if not chosen or _tokens(entry) <= budget:
                chosen.append(entry)
                budget -= _tokens(entry)
    return chosen
