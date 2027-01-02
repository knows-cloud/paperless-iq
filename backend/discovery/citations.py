"""Passage labels of the Discovery context and the citations of the answer (D-62)."""

from __future__ import annotations

import os
import re
import string
from collections.abc import Callable
from typing import TypedDict

from backend.vectors import Candidate
from backend.vectors.base import format_passage_header

# Code is matched first and left alone. Then "[1]", "[1a]", "[1a, 2b]" or "[1a, b]": at most
# three digits, so that a year in brackets stays text. \d also matches full-width and other
# digits, which int() reads. The lookbehind keeps long runs of spaces from taking quadratic time.
_CITATION = re.compile(
    r"(```[\s\S]*?```|`[^`\n]*`)"
    r"|(?<![ \t])([ \t]*)\[[ \t]*"
    r"(\d{1,3}[a-zA-Z]?(?:[ \t]*[,;][ \t]*(?:\d{1,3}[a-zA-Z]?|[a-zA-Z]))*)[ \t]*\]"
)


class Passage(TypedDict):
    label: str  # "a", "b", … within its document
    text: str
    cited: bool


class Source(TypedDict):
    document_id: int
    title: str
    score: float
    deeplink_url: str
    cited: bool
    passages: list[Passage]


def public_deeplink(url: str, public_url: str) -> str:
    """``url`` with the internal Paperless address replaced by ``public_url``, if one is set.

    ``PAPERLESS_URL`` is the internal Docker network address; ``public_url`` (the
    ``paperless_public_url`` setting) is what the user's browser can reach.
    """
    internal_base = os.getenv("PAPERLESS_URL", "").rstrip("/")
    public_base = (public_url or "").rstrip("/")
    if public_base and internal_base and url.startswith(internal_base):
        return public_base + url[len(internal_base):]
    return url


def label_passages(passages: list[Candidate], deeplink: Callable[[str], str]) -> tuple[str, list[Source]]:
    """The LLM context with a ``[1a]`` label above each passage, and the documents behind it.

    ``passages`` come best first. ``[1…]`` in the answer is ``sources[0]``.
    """
    by_document: dict[int, Source] = {}
    numbers: dict[int, int] = {}
    parts: list[str] = []
    for passage in passages:
        doc_id = passage.document_id
        source = by_document.get(doc_id)
        if source is None:
            source = by_document[doc_id] = Source(
                document_id=doc_id,
                title=passage.title,
                score=0.0,
                deeplink_url=deeplink(passage.deeplink_url),
                cited=False,
                passages=[],
            )
            numbers[doc_id] = len(by_document)
        label = string.ascii_lowercase[len(source["passages"])]
        source["passages"].append(Passage(label=label, text=passage.passage, cited=False))
        source["score"] = max(source["score"], round(passage.score, 3))
        parts.append(f"[{numbers[doc_id]}{label}] {format_passage_header(passage)} (ID {doc_id})\n{passage.passage}")
    return "\n\n".join(parts), list(by_document.values())


def resolve_citations(answer: str, sources: list[Source]) -> str:
    """Mark what ``answer`` cites in ``sources`` and remove citations that point at none.

    A grouped citation is split (``[1a, 2b]`` → ``[1a][2b]``); a letter on its own belongs to
    the number before it (``[1a, b]`` → ``[1a][1b]``). An unknown passage letter leaves a
    citation of the document (``[1z]`` → ``[1]``).
    """

    def _resolve(match: re.Match[str]) -> str:
        code, space, group = match.groups()
        if code:
            return code
        kept: list[str] = []
        number = 0  # the first item always has one
        for item in re.split(r"[,;]", group):
            digits = item.strip().rstrip(string.ascii_letters)
            label = item.strip()[len(digits) :].lower()
            number = int(digits or number)
            if not 0 < number <= len(sources):
                continue
            source = sources[number - 1]
            source["cited"] = True
            passage = next((p for p in source["passages"] if p["label"] == label), None)
            if passage:
                passage["cited"] = True
            kept.append(f"[{number}{label if passage else ''}]")
        return space + "".join(kept) if kept else ""

    return _CITATION.sub(_resolve, answer)
