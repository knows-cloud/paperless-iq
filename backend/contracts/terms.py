"""The certainty gate: what the model read becomes a value only if the text proves it (D-67).

Every mapping is strict and reads German wording. Anything it does not fully understand is
``uncertain``, never the nearest option.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Literal

from pydantic import BaseModel

from backend.contracts import fields
from backend.llm_output import comparable

State = Literal["value", "absent", "uncertain"]
# Why a term is uncertain; a reviewer is shown it.
Reason = Literal["low_confidence", "quote_not_found", "not_proven", "past_end_date", "open_ended"]


class Answer(BaseModel):
    """One field as the model returned it."""

    value: str
    confidence: str
    quote: str


@dataclass(frozen=True)
class Term:
    state: State
    value: str | None = None
    quote: str = field(default="", compare=False)  # what proves a value, or what an uncertain one rests on
    reason: Reason | None = field(default=None, compare=False)
    stated: str | None = field(default=None, compare=False)  # the date of an end that was not taken


ABSENT = Term("absent")
UNCERTAIN = Term("uncertain")

_NUMBERS = {
    **dict.fromkeys(("ein", "eine", "einem", "einen", "einer", "eines"), 1),
    "zwei": 2,
    "drei": 3,
    "vier": 4,
    "fuenf": 5,
    "sechs": 6,
    "sieben": 7,
    "acht": 8,
    "neun": 9,
    "zehn": 10,
    "elf": 11,
    "zwoelf": 12,
    "vierzehn": 14,
    "dreissig": 30,
    "vierundzwanzig": 24,
    "sechsunddreissig": 36,
}
_NUMBER = rf"(?:\d{{1,3}}|{'|'.join(sorted(_NUMBERS, key=len, reverse=True))})"
_NOUN = r"(?:(?:kalender)?tag(?:e[ns]?|s)?|wochen?|monat(?:e[ns]?|s)?|jahr(?:e[ns]?|s)?)"
_UNIT = rf"(?:(?:taeg|woech|monat|jaehr)ig(?:e[nmrs]?)?|{_NOUN})(?!\w)"
_PERIOD = re.compile(rf"(?<![\w.,])({_NUMBER})\s*-?\s*(?:(?:weitere|volle)[nmrs]?\s+)?({_UNIT})")
# "drei bis sechs Monate" and "1 3 Monate" name a second number the pattern above would drop.
_TWO_NUMBERS = re.compile(
    rf"(?:(?<!\w){_NUMBER}\s*(?:bis|oder|-|\u2013|/)\s*(?:zu )?{_NUMBER}|\d\s+\d{{1,3}})\s*-?\s*{_UNIT}"
)
# "zum Ende eines Monats", "mit Ablauf eines Monats", "bis 15. eines Monats": when a notice takes
# effect, not how long it is. Everywhere else "eines Monats" is a length.
_OF_PERIOD = r"(?:eines|des|jedes) (?:jeden |laufenden |jeweiligen )?\w*(?:monats|jahres|quartals)\b"
_TARGET = re.compile(
    rf"\b(?:(?:zum|zur|am|vor) (?:[^\s,;]+ ){{1,2}}"
    rf"|(?:ende|ablauf|schluss|beginn|anfang|mitte|letzten|ersten|werktag\w*|\d{{1,2}}\.) ){_OF_PERIOD}"
)
# A unit that no period accounts for, e.g. "fünfundvierzig Tage", "10 Werktage", "ein Quartal".
_STRAY_UNIT = re.compile(
    r"(?<!\w)(?:(?:(?:werk|arbeits|bank)tag|kalendermonat|(?:viertel|halb)jahr|quartal)(?:e[ns]?|s)?"
    rf"|{_NOUN})(?!\w)"
)
# A second period without a number, "danach monatlich". Renewal reads these as options instead.
_ADVERB = re.compile(
    r"\b(?:(?:taeg|woechent|monat|(?:viertel|halb)?jaehr)lich(?:e[nmrs]?)?"
    r"|(?:tage|wochen|monats|quartals|jahres)weise)\b"
)
# A second period with an abbreviated unit, "1 Mon.", "6 Wo.", or an OCR "M0nat".
_SHORT_UNIT = re.compile(rf"(?<![\w.,]){_NUMBER}\s*-?\s*(?:mon|mte?|mo|m0\w*|wo|wch|tge?|j)\b")
# A later period that may come without any unit: "danach jederzeit kündbar".
_LATER = re.compile(r"\b(?:danach|anschliessend|spaeter)\b")
# Unit by its first two letters -> (base unit, factor): 1 Jahr = 12 months, 2 Wochen = 14 days.
_BASE = {"ta": ("days", 1), "ka": ("days", 1), "wo": ("days", 7), "mo": ("months", 1), "ja": ("months", 12)}

_NOTICE = {
    ("months", 12): fields.NOTICE_12_MONTHS,
    ("months", 6): fields.NOTICE_6_MONTHS,
    ("months", 3): fields.NOTICE_3_MONTHS,
    ("months", 1): fields.NOTICE_1_MONTH,
    ("days", 14): fields.NOTICE_14_DAYS,
    ("days", 1): fields.NOTICE_1_DAY,
}
_RENEWAL = {
    ("months", 12): fields.RENEWAL_12_MONTHS,
    ("months", 24): fields.RENEWAL_24_MONTHS,
    ("months", 1): fields.RENEWAL_MONTHLY,
}
_OPEN_ENDED = r"\b(?:unbefristet|unbestimmte (?:zeit|dauer|laufzeit))\b"
_NEGATION = re.compile(r"\b(?:nicht|kein\w*|nie|weder|ohne|ausgeschlossen)\b")
_TERMINATION = re.compile(r"\b(?:gekuendigt|kuendigt|kuendigung)\b")
_RENEWAL_ADVERB = re.compile(r"\b(?:monatlich|jaehrlich)\b(?! kuendbar)")
# Not after "31." in "31. März" or after "bzw.".
_CLAUSE_END = re.compile(
    r"[,;]|\b(?:und|sondern)\b|(?<!\b\d)(?<!\b\d\d)(?<!bzw)(?<!ggf)(?<!\bca)\.(?= [a-z])"
)
# The negation can stand words before ("nicht mehr unbefristet") or end the clause after it.
_NEGATED_OPEN_END = re.compile(
    rf"\b(?:nicht|kein\w*|nie|weder)\b[^,;.]*{_OPEN_ENDED}"
    rf"|{_OPEN_ENDED}[^,;.]*\b(?:nicht|keineswegs)(?=\s*(?:[,;.!]|$))"
)
_RENEWAL_WORDS = {
    fields.RENEWAL_MONTHLY: r"\bmonatlich\b(?! kuendbar)",
    fields.RENEWAL_12_MONTHS: r"\bjaehrlich\b",
    fields.RENEWAL_OPEN_ENDED: _OPEN_ENDED,
    fields.RENEWAL_ENDS: (
        r"\bendet\b(?:(?!verlaenger|nicht|kein|\bund\b)[^,;]){0,60}?\bautomatisch\b"
        r"|\blaeuft\b(?:(?!verlaenger|nicht|kein|\bund\b)[^,;]){0,60}?\bautomatisch aus\b"
        r"|\bendet\b.{0,60}?\bohne dass es einer kuendigung bedarf"
        r"|\bverlaengert sich nicht\b|\bkeine (?:automatische )?verlaengerung\b"
    ),
}
# Wording that lets a contract go on, so it cannot also be read as "ends by itself".
_CONTINUES = re.compile(
    r"\b(?:weiter(?!e[nmrs]? kuendigung)|fort(?:ge)?(?:setz|besteh|fuehr|lauf|laeuf)|erneuer"
    r"|verlaengert\b(?! sich nicht)|umgewandelt|uebergeht|geht\b.{0,60}?\bueber\b)"
)
# The quote must be about this: the contract for "aktiv", its end for "inaktiv".
_STATUS_PROOF = {
    fields.STATUS_ACTIVE: r"vertrag|vertraeg|versicher|police|mitglied|\babo|tarif|lizenz|laufzeit|mietverhaeltnis",
    fields.STATUS_INACTIVE: r"kuendigung|gekuendigt|\bendet\b|beendet",
}

_MONTHS = (
    "januar",
    "februar",
    "maerz",
    "april",
    "mai",
    "juni",
    "juli",
    "august",
    "september",
    "oktober",
    "november",
    "dezember",
)
_DATE = re.compile(
    r"(?<![\w.,/])(?:(?P<iso>\d{4}-\d\d-\d\d)"
    rf"|(?P<day>\d{{1,2}})(?:\.(?P<month>\d{{1,2}})\.|\.? (?P<name>{'|'.join(_MONTHS)}) )(?P<year>\d{{4}}))"
    r"(?!\w|[.,/]\d)"
)
# Left after the readable dates: a second or unread one ("30.06.28", "3l.12.2028", "2028"),
# or a word that announces one.
_UNREAD_DATE = re.compile(
    r"(?<![\w.])(?=[oli .]{0,3}\d)[\doli]{1,2} ?\. ?[\doli]{1,2} ?\."
    r"|\d{1,2}[/-]\d{1,2}[/-]\d{2}|\d{1,2}/\d{4}|(?<![\w/-])(?:19|20)\d\d(?![\w/-])"
    rf"|\b(?:{'|'.join(_MONTHS)}|folgejahr\w*|folgemonat\w*|oder|bzw|beziehungsweise|alternativ|wahlweise)\b"
)
_STARTS = re.compile(r"\b(?:ab|seit|vom|von|\w*beginnt?)\b[\s:]*(?:(?:dem|den|am) )?$")
_RANGE = re.compile(r"\s*(?:bis|-|\u2013|\u2014)\s*(?:zum )?")
# Sentence ends (not "30. Juni" or "bzw."), blank lines and "Label:" lines. Other line breaks
# are kept together, because OCR text wraps inside sentences.
_SEGMENT_END = re.compile(
    r"(?<=[.!?;])(?<![ .]\d\.)(?<![ .]\d\d\.)(?<!bzw\.)(?<!ggf\.)(?<!ca\.)\s+"
    r"|\n(?=\s*\n|[ \t]*[A-ZÄÖÜ][^\n:]{0,39}:)"
)
# A sentence with one of these may name a second period besides the quoted one.
_ALTERNATIVE = re.compile(
    r"\b(?:oder|bzw|beziehungsweise|danach|anschliessend|alternativ|je nach|ab dem|im ersten|spaeter)\b"
    # Only right before a period: "sonst verlängert es sich jährlich" offers no second one.
    rf"|\b(?:sonst|ansonsten|dann|nach ablauf(?: [^\s,;]+){{0,3}}?) (?:nur )?{_NUMBER}\s*-?\s*{_UNIT}"
    rf"|{_TWO_NUMBERS.pattern}|{_NOUN}\s*(?:bis|-|\u2013|/)\s*(?:zu )?{_NUMBER}(?!\w)"
)


def _fold(text: str) -> str:
    """Comparable text with umlauts written out, so "zwölf" and "zwoelf" read the same."""
    return comparable(text).replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")


def _negated(folded: str) -> bool:
    """A clause with a period or date also negates it: "wird nicht um 12 Monate verlängert".

    A negated termination does not: "sofern er nicht mit einer Frist von 3 Monaten gekündigt wird".
    """
    for clause in _CLAUSE_END.split(folded):
        if not (_PERIOD.search(clause) or _DATE.search(clause) or _RENEWAL_ADVERB.search(clause)):
            continue
        negation = _NEGATION.search(clause)
        if negation and not _TERMINATION.search(clause, negation.end()):
            return True
    return False


def _periods(folded: str) -> list[tuple[str, int]] | None:
    """Every period in the text, in base units; None if one cannot be read safely."""
    folded = _TARGET.sub(" ", folded)
    # "½ Jahr" folds to "1", U+2044 FRACTION SLASH, "2 jahr", which would read as 2 years.
    if "\u2044" in folded or _SHORT_UNIT.search(folded):
        return None
    if _TWO_NUMBERS.search(folded) or _STRAY_UNIT.search(_PERIOD.sub(" ", folded)):
        return None
    periods: list[tuple[str, int]] = []
    for number, unit in _PERIOD.findall(folded):
        base, factor = _BASE[unit[:2]]
        periods.append((base, factor * (int(number) if number.isdigit() else _NUMBERS[number])))
    return periods


def _only(found: set[str | None]) -> str | None:
    return found.pop() if len(found) == 1 else None


def map_notice_period(text: str) -> str | None:
    """The notice option the text states; None unless it is exactly one."""
    folded = _fold(text)
    periods = _periods(folded)
    if periods is None or _ADVERB.search(folded) or _negated(folded):
        return None
    # "later" announces a second period; with only one readable, the other was missed.
    if _LATER.search(folded) and len(periods) == 1:
        return None
    return _only({_NOTICE.get(period) for period in periods})


def map_renewal(text: str) -> str | None:
    """The renewal option the text states; None unless it is exactly one."""
    folded = _fold(text)
    periods = _periods(folded)
    if periods is None or _NEGATED_OPEN_END.search(folded) or _negated(folded):
        return None
    found = {_RENEWAL.get(period) for period in periods}
    found |= {option for option, words in _RENEWAL_WORDS.items() if re.search(words, folded)}
    if fields.RENEWAL_ENDS in found and _CONTINUES.search(folded):
        return None
    return _only(found)


def map_end_date(text: str) -> str | None:
    """The one complete date in the text that can be an end, as YYYY-MM-DD; a start date is none."""
    folded = _fold(text)
    # "3 1.12." is OCR noise, or two dates side by side.
    if re.search(r"\d \d{1,2}\.", folded) or _negated(folded):
        return None
    matches = list(_DATE.finditer(folded))
    found: set[str | None] = set()
    for index, match in enumerate(matches):
        following = matches[index + 1] if index + 1 < len(matches) else None
        if _STARTS.search(folded[: match.start()]) or (
            following and _RANGE.fullmatch(folded, match.end(), following.start())
        ):
            continue
        month = match["month"] or (_MONTHS.index(match["name"]) + 1 if match["name"] else 0)
        try:
            day = (
                date.fromisoformat(match["iso"])
                if match["iso"]
                else date(int(match["year"]), int(month), int(match["day"]))
            )
        except ValueError:
            return None
        found.add(day.isoformat())
    return None if _UNREAD_DATE.search(_DATE.sub(" ", folded)) else _only(found)


def _passages(needle: str, text: str) -> list[str]:
    """The sentences around each place where ``needle`` stands in ``text`` as a whole.

    "3 Monate" is not whole in "13 Monate", nor in "1 3 Monate" as OCR splits numbers.
    """
    if not (wanted := comparable(needle)):
        return []
    segments = [s for part in _SEGMENT_END.split(text) if (s := comparable(part))]
    before = r"(?<![\w.,/\u2044-])" + (r"(?<!\d )" if wanted[0].isdigit() else "")
    after = r"(?!\w|[.,/\u2044-]\w)" + (r"(?! \d)" if wanted[-1].isdigit() else "")
    passages: list[str] = []
    for match in re.finditer(before + re.escape(wanted) + after, " ".join(segments)):
        offset, around = 0, list[str]()
        for segment in segments:
            if offset < match.end() and match.start() < offset + len(segment):
                around.append(segment)
            offset += len(segment) + 1
        passages.append(" ".join(around))
    return list(dict.fromkeys(passages))


def _gate(answer: Answer, text: str, derive: Callable[[Answer, list[str]], str | None]) -> Term:
    """``absent`` if not mentioned; a value only with high confidence and a quote that proves it."""
    if not answer.value.strip() and not answer.quote.strip():
        return ABSENT
    passages = _passages(answer.quote, text)
    if not passages:  # the model's own words, not the document's: nothing to show
        return Term("uncertain", reason="quote_not_found")
    if answer.confidence.strip().casefold() != "high":
        return Term("uncertain", quote=answer.quote, reason="low_confidence")
    if value := derive(answer, passages):
        return Term("value", value, answer.quote)
    return Term("uncertain", quote=answer.quote, reason="not_proven")


def _stated(
    mapping: Callable[[str], str | None], *, whole_sentence: bool = False
) -> Callable[[Answer, list[str]], str | None]:
    """The model's value and its quote must map to the same thing, and the sentence must not differ.

    The sentence is checked for dates and contract ends, else only if it offers an alternative:
    one German sentence often holds both the notice and the renewal period.
    """

    def derive(answer: Answer, passages: list[str]) -> str | None:
        value = mapping(answer.value)
        if not value or mapping(answer.quote) != value:
            return None
        strict = whole_sentence or value == fields.RENEWAL_ENDS
        # A quote cut out of "nicht auf unbestimmte Zeit" says the opposite.
        if value == fields.RENEWAL_OPEN_ENDED and any(_NEGATED_OPEN_END.search(_fold(p)) for p in passages):
            return None
        # Likewise "12 Monate" cut out of "wird nicht um 12 Monate verlängert".
        if any(_negated(_fold(p)) for p in passages):
            return None
        if any(mapping(p) != value for p in passages if strict or _ALTERNATIVE.search(_fold(p))):
            return None
        return value

    return derive


def _number(text: str) -> Callable[[Answer, list[str]], str | None]:
    """The number as the document prints it, not as the model spelled it."""

    def derive(answer: Answer, _: list[str]) -> str | None:
        value = answer.value.strip()
        if not any(c.isdigit() for c in value) or not _passages(value, answer.quote):
            return None
        printed = re.search(re.escape(value), text, re.IGNORECASE)
        return printed[0] if printed else None

    return derive


def decide(answers: dict[str, Answer], text: str, *, cancellation_confirmed: bool, today: date) -> dict[str, Term]:
    """One ``Term`` per contract field. ``text`` is what the model was given."""

    def status(answer: Answer, _: list[str]) -> str | None:
        value = answer.value.strip().casefold()
        # Only the provider's confirmation ends a contract, and it cannot leave it active.
        expected = fields.STATUS_INACTIVE if cancellation_confirmed else fields.STATUS_ACTIVE
        return value if value == expected and re.search(_STATUS_PROOF[value], _fold(answer.quote)) else None

    derive = {
        fields.CONTRACT_END: _stated(map_end_date, whole_sentence=True),
        fields.NOTICE_PERIOD: _stated(map_notice_period),
        fields.RENEWAL: _stated(map_renewal),
        fields.CONTRACT_NUMBER: _number(text),
        fields.STATUS: status,
    }
    terms = {name: _gate(answers[name], text, derive[name]) for name in fields.FIELDS}
    # A confirmation that the model did not turn into a status still needs a look.
    if cancellation_confirmed and terms[fields.STATUS] == ABSENT:
        terms[fields.STATUS] = UNCERTAIN
    end = terms[fields.CONTRACT_END]
    open_ended = terms[fields.RENEWAL].value == fields.RENEWAL_OPEN_ENDED and not cancellation_confirmed
    stated = answers[fields.CONTRACT_END]
    quote = _fold(stated.quote)
    # The start date of "beginnt am ... und ist unbefristet" states no end.
    quote = _DATE.sub(lambda m: "" if _STARTS.search(quote[: m.start()]) else m[0], quote)
    if open_ended and not any(c.isdigit() for c in stated.value + quote):
        terms[fields.CONTRACT_END] = ABSENT  # "unbefristet" quoted as the end is not an unclear date
    # A past end is never rolled forward; an open-ended contract has no end unless cancelled.
    elif end.value and (date.fromisoformat(end.value) < today or open_ended):
        reason: Reason = "past_end_date" if date.fromisoformat(end.value) < today else "open_ended"
        terms[fields.CONTRACT_END] = Term("uncertain", quote=end.quote, reason=reason, stated=end.value)
    return terms
