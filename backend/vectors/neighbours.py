"""Merging retrieved chunks and their neighbours into contiguous passages (D-60)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace

from backend.vectors.base import Candidate
from backend.vectors.chunking import _join_chunks  # pyright: ignore[reportPrivateUsage]  # package-internal


def neighbour_keys(hits: list[Candidate]) -> set[tuple[int, int]]:
    """``(document_id, chunk_index)`` of every hit and of the chunks next to it."""
    return {(c.document_id, i) for c in hits for i in range(c.chunk_index - 1, c.chunk_index + 2) if i >= 0}


def merge_passages(
    hits: list[Candidate],
    texts: Mapping[tuple[int, int], str],
    chunk_size: int,
    overlap: int,
    strategy: str,
) -> list[Candidate]:
    """One candidate per run of consecutive chunks of a document.

    ``texts`` holds the stored chunks among ``neighbour_keys(hits)``. A run is the
    first (best ranked) of its hits with the text of the whole run as passage,
    and keeps that hit's place in the order.
    """
    texts = {**{(c.document_id, c.chunk_index): c.passage for c in hits}, **texts}
    merged: list[Candidate] = []
    done: set[tuple[int, int]] = set()
    for hit in hits:
        doc_id, index = hit.document_id, hit.chunk_index
        if (doc_id, index) in done:
            continue
        while (doc_id, index - 1) in texts:
            index -= 1
        passage = texts[doc_id, index]
        done.add((doc_id, index))
        while (doc_id, index + 1) in texts:
            index += 1
            previous, chunk = texts[doc_id, index - 1], texts[doc_id, index]
            passage = _join_chunks(passage, previous, chunk, chunk_size, overlap, strategy)
            done.add((doc_id, index))
        merged.append(replace(hit, passage=passage))
    return merged
