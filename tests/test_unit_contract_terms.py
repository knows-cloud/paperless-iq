"""Mapping table and certainty gate of the contract module (D-67). Synthetic text only."""

from __future__ import annotations

from datetime import date

import pytest

from backend.contracts import fields
from backend.contracts.terms import (
    ABSENT,
    UNCERTAIN,
    Answer,
    Term,
    decide,
    map_end_date,
    map_notice_period,
    map_renewal,
)

TODAY = date(2027, 2, 1)


@pytest.mark.parametrize(
    ("text", "option"),
    [
        ("drei Monate zum Ablauf", "3 Monate"),
        ("Drei MONATE zum Ende eines Kalendermonats", "3 Monate"),
        ("3-monatige Kündigungsfrist", "3 Monate"),
        ("3 Monate zum Ende des Versicherungsjahres", "3 Monate"),
        ("ein Jahr", "12 Monate"),
        ("zwölf Monate", "12 Monate"),
        ("zwoelf Monate zum Ende eines Jahres", "12 Monate"),
        ("sechs Monaten", "6 Monate"),
        ("eines Monats", "1 Monat"),
        ("einmonatiger Frist", "1 Monat"),
        ("zwei Wochen", "14 Tage"),
        ("14-tägig", "14 Tage"),
        ("14 Kalendertage", "14 Tage"),
        ("1 Tag", "1 Tag"),
    ],
)
def test_notice_periods_that_map(text: str, option: str) -> None:
    assert map_notice_period(text) == option


@pytest.mark.parametrize(
    "text",
    [
        "6 Wochen",
        "4 Wochen",
        "30 Tage",
        "3 Monate, im ersten Jahr 6 Monate",
        "3 bis 6 Monate",
        "drei oder sechs Monate",
        "1 3 Monate",
        "1,5 Monate",
        "3 Monate, sonst fünfundvierzig Tage",
        "3 Monate oder 10 Werktage",
        "monatlich kündbar",
        "angemessene Frist",
        "",
    ],
)
def test_notice_periods_that_do_not_map(text: str) -> None:
    assert map_notice_period(text) is None


@pytest.mark.parametrize(
    ("text", "option"),
    [
        ("12 Monate", "12 Monate"),
        ("um ein weiteres Jahr", "12 Monate"),
        ("Verlängert sich JÄHRLICH", "12 Monate"),
        ("um jeweils weitere 24 Monate", "24 Monate"),
        ("um jeweils einen Monat", "monatlich"),
        ("monatlich", "monatlich"),
        ("läuft auf unbestimmte Zeit", "unbefristet"),
        ("unbefristet", "unbefristet"),
        ("endet automatisch", "endet automatisch"),
        ("endet am 31.12.2027, ohne dass es einer Kündigung bedarf", "endet automatisch"),
        ("verlaengert sich nicht", "endet automatisch"),
        ("läuft 2027 und verlängert sich automatisch jährlich", "12 Monate"),
        ("verlängert sich nicht automatisch um 12 Monate", None),
        ("Mindestlaufzeit 24 Monate, danach jeweils 12 Monate", None),
        ("unbefristet, monatlich kündbar", "unbefristet"),
        ("verlängert sich automatisch", None),
        ("endet nicht automatisch", None),
        ("wird nicht unbefristet fortgesetzt", None),
    ],
)
def test_renewal_mapping(text: str, option: str | None) -> None:
    assert map_renewal(text) == option


@pytest.mark.parametrize(
    ("text", "day"),
    [
        ("31.12.2027", "2027-12-31"),
        ("zum 1.3.2028.", "2028-03-01"),
        ("31. März 2028", "2028-03-31"),
        ("2028-03-31", "2028-03-31"),
        ("vom 01.01.2027 bis zum 31.12.2027", "2027-12-31"),
        ("01.01.2027 - 31.12.2027", "2027-12-31"),
        ("ab dem 01.01.2027", None),
        ("Versicherungsbeginn: 01.04.2027", None),
        ("31.03.2028 oder 30.04.2028", None),
        ("Beginn 01.01.2027 Ablauf 01.01.2028", "2028-01-01"),
        ("01.01.2027 31.12.2027", None),
        ("3l.12.2O27", None),
        ("3 1.12.2027", None),
        ("31.12.27", None),
        ("31.02.2027", None),
        ("Dezember 2027", None),
    ],
)
def test_end_dates(text: str, day: str | None) -> None:
    assert map_end_date(text) == day


def _decide(
    text: str, *, confirmed: bool = False, **answers: tuple[str, str] | tuple[str, str, str]
) -> dict[str, Term]:
    """Answers by short name as (value, quote[, confidence]); the other fields are not mentioned."""
    names = {
        "end": fields.CONTRACT_END,
        "notice": fields.NOTICE_PERIOD,
        "renewal": fields.RENEWAL,
        "number": fields.CONTRACT_NUMBER,
        "status": fields.STATUS,
    }
    given = dict.fromkeys(fields.FIELDS, Answer(value="", confidence="low", quote=""))
    for short, (value, quote, *confidence) in answers.items():
        given[names[short]] = Answer(value=value, confidence=(confidence or ["high"])[0], quote=quote)
    return decide(given, text, cancellation_confirmed=confirmed, today=TODAY)


def test_a_proven_value_counts_and_an_unmentioned_field_is_absent() -> None:
    terms = _decide(
        "Nr. AB-12345\nKündigungsfrist:\n3   Monate",
        notice=("drei Monate", "kündigungsfrist: 3 monate"),
        number=("AB-12345", "Nr. AB-12345"),
    )
    assert terms[fields.NOTICE_PERIOD] == Term("value", "3 Monate")
    assert terms[fields.CONTRACT_NUMBER] == Term("value", "AB-12345")
    assert terms[fields.CONTRACT_END] == terms[fields.STATUS] == ABSENT


@pytest.mark.parametrize(
    ("text", "answer"),
    [
        ("Frist: 3 Monate", ("3 Monate", "Frist von 3 Monaten")),  # quote not in the text
        ("Frist: 13 Monate", ("3 Monate", "3 Monate")),  # only inside another number
        ("Frist: 3 Monate zum Ablauf", ("3 Monate", "zum Ablauf")),  # value not in the quote
        ("Frist: 3 Monate", ("6 Monate", "3 Monate")),  # value and quote differ
        ("Frist: 3 Monate", ("3 Monate", "3 Monate", "medium")),
        ("Frist: 3 Monate", ("3 Monate", "")),
        ("Frist: 3 Monate", ("", "3 Monate")),
    ],
)
def test_an_unproven_value_is_uncertain(text: str, answer: tuple[str, str]) -> None:
    assert _decide(text, notice=answer)[fields.NOTICE_PERIOD] == UNCERTAIN


@pytest.mark.parametrize(("day", "state"), [("31.01.2027", "uncertain"), ("01.02.2027", "value")])
def test_a_past_end_date_is_uncertain(day: str, state: str) -> None:
    assert _decide(f"Ende: {day}", end=(day, day))[fields.CONTRACT_END].state == state


def test_a_duration_without_a_date_is_not_turned_into_one() -> None:
    terms = _decide("24 Monate Mindestlaufzeit", end=("", "24 Monate Mindestlaufzeit"))
    assert terms[fields.CONTRACT_END] == UNCERTAIN


def test_a_part_of_a_contract_number_is_uncertain() -> None:
    assert _decide("Nr. AB-12345", number=("12345", "Nr. AB-12345"))[fields.CONTRACT_NUMBER] == UNCERTAIN


def test_an_open_ended_contract_has_an_end_only_when_cancelled() -> None:
    text = "Der Vertrag ist unbefristet. Ende: 31.12.2027"
    answers: dict[str, tuple[str, str]] = {"end": ("31.12.2027", "31.12.2027"), "renewal": ("unbefristet",) * 2}
    assert _decide(text, **answers)[fields.CONTRACT_END] == UNCERTAIN
    assert _decide(text, confirmed=True, **answers)[fields.CONTRACT_END] == Term("value", "2027-12-31")


@pytest.mark.parametrize(
    ("value", "confirmed", "expected"),
    [
        ("inaktiv", True, Term("value", "inaktiv")),
        ("inaktiv", False, UNCERTAIN),  # the customer's own letter ends nothing
        ("aktiv", True, UNCERTAIN),
        ("aktiv", False, Term("value", "aktiv")),
    ],
)
def test_status(value: str, confirmed: bool, expected: Term) -> None:
    terms = _decide("Wir bestätigen.", confirmed=confirmed, status=(value, "Wir bestätigen."))
    assert terms[fields.STATUS] == expected


def test_a_confirmation_without_a_status_is_uncertain() -> None:
    assert _decide("Bestätigung", confirmed=True)[fields.STATUS] == UNCERTAIN
