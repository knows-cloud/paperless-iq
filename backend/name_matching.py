"""The one way to compare entity names, for the creation policy and grooming (D-49)."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Sequence
from difflib import SequenceMatcher

# High on purpose: a wrong match files a document wrongly, a miss only leaves the field empty.
_NAME_THRESHOLD = 0.93
_WORD_THRESHOLD = 0.85
_MIN_SHORT_FORM_CHARS = 3


def normalise_name(name: str) -> str:
    """Casefold, strip, and fold diacritics for name comparison."""
    nfkd = unicodedata.normalize("NFKD", name.strip().casefold())
    return "".join(c for c in nfkd if not unicodedata.combining(c))


def _ratio(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


def name_similarity(a: str, b: str) -> float:
    return _ratio(normalise_name(a), normalise_name(b))


def _is_near_spelling(a: str, b: str) -> bool:
    """Same numbers, nearly the same text and, at equal word count, no different word."""
    if re.findall(r"\d+", a) != re.findall(r"\d+", b) or _ratio(a, b) < _NAME_THRESHOLD:
        return False
    words_a, words_b = a.split(), b.split()
    # A long common rest must not hide one different word ("... Bank" / "... Bahn").
    if len(words_a) != len(words_b):
        return True
    return all(_ratio(x, y) >= _WORD_THRESHOLD for x, y in zip(words_a, words_b, strict=True))


def _words(name: str) -> list[str]:
    return [word for part in name.split() if (word := part.strip(".,;:()"))]


def _is_short_form(a: str, b: str) -> bool:
    """One name is the leading whole words of the other."""
    short, full = sorted((_words(a), _words(b)), key=len)
    return len("".join(short)) >= _MIN_SHORT_FORM_CHARS and len(short) < len(full) and full[: len(short)] == short


def resolve_to_existing(name: str, candidates: Sequence[str], *, short_forms: bool = False) -> str | None:
    """The candidate that ``name`` stands for, or None if there is none or more than one.

    Tried in this order: same name ignoring case, same normalised name, near spelling and,
    with ``short_forms``, short versus full name ("Example" / "Example Ltd").
    """
    folded = name.casefold()
    for candidate in candidates:
        if candidate.casefold() == folded:
            return candidate

    wanted = normalise_name(name)
    rules: list[Callable[[str], bool]] = [
        lambda other: other == wanted,
        lambda other: _is_near_spelling(wanted, other),
    ]
    if short_forms:
        rules.append(lambda other: _is_short_form(wanted, other))
    normalised = {candidate: normalise_name(candidate) for candidate in candidates}
    for matches in rules:
        if hits := [candidate for candidate, other in normalised.items() if matches(other)]:
            return hits[0] if len(hits) == 1 else None
    return None
