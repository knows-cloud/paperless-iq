"""Splitting document text into overlapping chunks."""

from __future__ import annotations

import re

# Chunking defaults
DEFAULT_CHUNK_SIZE = 1000  # characters per chunk
DEFAULT_CHUNK_OVERLAP = 200  # overlap between consecutive chunks


_SENTENCE_BOUNDARY = re.compile(r"(?<=[.!?])\s+")


def _chunk_text(text: str, chunk_size: int, overlap: int) -> list[str]:
    """Split text into overlapping character chunks.

    Returns at least one chunk (the full text if shorter than chunk_size).
    """
    if not text:
        return []
    if len(text) <= chunk_size:
        return [text]
    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = start + chunk_size
        chunks.append(text[start:end])
        start += chunk_size - overlap
    return chunks


def _chunk_text_sentences(text: str, chunk_size: int, overlap: int) -> list[str]:
    """Split on sentence boundaries, then pack sentences up to chunk_size.

    Avoids mid-word/mid-sentence cuts. Consecutive chunks overlap by carrying
    trailing sentences totalling up to ``overlap`` characters. A single
    sentence longer than chunk_size falls back to character splitting.
    """
    if not text:
        return []
    if len(text) <= chunk_size:
        return [text]

    sentences = [s.strip() for s in _SENTENCE_BOUNDARY.split(text) if s.strip()]
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0

    for sent in sentences:
        if len(sent) > chunk_size:
            # Oversized single sentence — flush, then char-split it.
            if current:
                chunks.append(" ".join(current))
                current, current_len = [], 0
            chunks.extend(_chunk_text(sent, chunk_size, overlap))
            continue
        if current and current_len + len(sent) + 1 > chunk_size:
            chunks.append(" ".join(current))
            # Carry trailing sentences (up to `overlap` chars) into the next chunk.
            carry: list[str] = []
            carry_len = 0
            for prev in reversed(current):
                if carry_len + len(prev) + 1 > overlap:
                    break
                carry.insert(0, prev)
                carry_len += len(prev) + 1
            current, current_len = carry, carry_len
        current.append(sent)
        current_len += len(sent) + 1

    if current:
        chunks.append(" ".join(current))
    return chunks


def _chunk(text: str, chunk_size: int, overlap: int, strategy: str) -> list[str]:  # pyright: ignore[reportUnusedFunction]  # used by sibling modules
    """Dispatch to the configured chunking strategy."""
    if strategy == "sentence":
        return _chunk_text_sentences(text, chunk_size, overlap)
    return _chunk_text(text, chunk_size, overlap)
