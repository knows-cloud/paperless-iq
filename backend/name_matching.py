"""The one way to compare entity names, for the creation policy and grooming (D-49)."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Sequence
from difflib import SequenceMatcher
from functools import lru_cache

# Strict on purpose: a wrong match files a document wrongly, a miss only leaves the field empty.
_MIN_CHARS_FOR_LETTER = 7
_MIN_CHARS_FOR_ENDING = 14
_ENDING_CHARS = 2
_MIN_SHORT_FORM_CHARS = 3
# Not "#", "+" or "&": they can be the whole difference between two names.
_SEPARATORS = re.compile(r"[\s_/\\|.,;:()\[\]\-\u2013\u2014]+")
_UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue"})


@lru_cache(maxsize=4096)
def normalise_name(name: str) -> str:
    """Casefold, strip, and fold diacritics for name comparison."""
    nfkd = unicodedata.normalize("NFKD", name.strip().casefold())
    return "".join(c for c in nfkd if not unicodedata.combining(c))


def _ratio(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


def name_similarity(a: str, b: str) -> float:
    return _ratio(normalise_name(a), normalise_name(b))


@lru_cache(maxsize=4096)
def _spell_out(name: str) -> str:
    """``normalise_name``, but with umlauts written out, so that "Büro" equals "Buero"."""
    return normalise_name(unicodedata.normalize("NFC", name).casefold().translate(_UMLAUTS))


def _is_near_word(a: str, b: str) -> bool:
    """Equal, one letter added inside or after a long word, or an ending of two after a very long one.

    A changed or a first letter never matches: it can reverse a compound ("Anmeldung" / "Abmeldung").
    """
    short, full = sorted((a, b), key=len)
    extra = len(full) - len(short)
    if extra == 0:
        return a == b
    if extra == _ENDING_CHARS:
        return len(short) >= _MIN_CHARS_FOR_ENDING and full.startswith(short)
    return (
        extra == 1
        and len(short) >= _MIN_CHARS_FOR_LETTER
        and any(full[:i] + full[i + 1 :] == short for i in range(1, len(full)))
    )


def _is_near_spelling(a: str, b: str) -> bool:
    """Same numbers and word for word nearly the same; extra or missing words never match.

    Only the division into words may differ, if the letters are identical.
    """
    if re.findall(r"\d+", a) != re.findall(r"\d+", b):
        return False
    words_a = [word for word in _SEPARATORS.split(a) if word]
    words_b = [word for word in _SEPARATORS.split(b) if word]
    if not words_a or not words_b:
        return False
    if len(words_a) != len(words_b):
        return "".join(words_a) == "".join(words_b)
    return all(map(_is_near_word, words_a, words_b))


def _words(name: str) -> list[str]:
    return [word for part in name.split() if (word := part.strip(".,;:()"))]


def _is_short_form(a: str, b: str) -> bool:
    """One name is the leading whole words of the other."""
    short, full = sorted((_words(a), _words(b)), key=len)
    return len("".join(short)) >= _MIN_SHORT_FORM_CHARS and len(short) < len(full) and full[: len(short)] == short


def is_whole_word_of(name: str, full_name: str) -> bool:
    """True if ``name`` appears in ``full_name`` as whole words ("Office" in "Office for X").

    Ignores case and diacritics; umlauts may be written out. Parts of compounds do not count.
    """
    for fold in (normalise_name, _spell_out):
        words = [word for word in _SEPARATORS.split(fold(name)) if word]
        full = [word for word in _SEPARATORS.split(fold(full_name)) if word]
        if words and any(full[i : i + len(words)] == words for i in range(len(full))):
            return True
    return False


def same_ignoring_case(name: str, candidates: Sequence[str]) -> str | None:
    """The first candidate that differs from ``name`` at most in case."""
    folded = name.casefold()
    return next((candidate for candidate in candidates if candidate.casefold() == folded), None)


def resolve_to_existing(name: str, candidates: Sequence[str], *, short_forms: bool = False) -> str | None:
    """The candidate that ``name`` stands for, or None if there is none or more than one.

    Tried in this order: same name ignoring case, same normalised name or umlauts written out,
    near spelling and, with ``short_forms``, short versus full name ("Example" / "Example Ltd").
    """
    if (exact := same_ignoring_case(name, candidates)) is not None:
        return exact

    wanted, spelled_out = normalise_name(name), _spell_out(name)
    rules: list[Callable[[str], bool]] = [
        # One step, so that "Müller" does not pick between "Muller" and "Mueller".
        lambda other: normalise_name(other) == wanted or _spell_out(other) == spelled_out,
        lambda other: _is_near_spelling(spelled_out, _spell_out(other)),
    ]
    if short_forms:
        rules.append(lambda other: _is_short_form(wanted, normalise_name(other)))
    unique = dict.fromkeys(candidates)
    for matches in rules:
        if hits := [candidate for candidate in unique if matches(candidate)]:
            return hits[0] if len(hits) == 1 else None
    return None
