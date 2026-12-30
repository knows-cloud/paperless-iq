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
    text = "Wir bestätigen die Kündigung Ihres Vertrags."
    assert _decide(text, confirmed=confirmed, status=(value, text))[fields.STATUS] == expected


@pytest.mark.parametrize(
    ("text", "value", "confirmed"),
    [("1 Wasserkocher 25,00 EUR", "aktiv", False), ("Max Muster, Musterweg 1", "inaktiv", True)],
)
def test_a_status_needs_a_quote_that_supports_it(text: str, value: str, confirmed: bool) -> None:
    assert _decide(text, confirmed=confirmed, status=(value, text))[fields.STATUS] == UNCERTAIN


def test_a_confirmation_without_a_status_is_uncertain() -> None:
    assert _decide("Bestätigung", confirmed=True)[fields.STATUS] == UNCERTAIN


_M04 = "Mustergas GmbH, Vertrag GA-4400\nKündigungsfrist: 3 Monate im ersten Vertragsjahr, danach 1 Monat."
_M05 = "Der Vertrag endet am 31.03.2028 oder, bei Übergabe nach dem 15. des Monats, am 30.04.2028."


@pytest.mark.parametrize(
    ("text", "field", "value", "quote"),
    [
        ("Mit einer Frist von 3 bis 6 Monaten kündbar.", "notice", "6 Monate", "6 Monaten"),
        ("Die Frist ist drei oder sechs Monate.", "notice", "sechs Monate", "sechs Monate"),
        ("Die Frist ist 3 Monate - 6 Monate.", "notice", "3 Monate", "3 Monate"),
        ("Die Frist ist 3 Monate bzw. 6 Monate.", "notice", "3 Monate", "3 Monate"),
        ("Frist: 3 Monate\noder bei Tarif B: 6 Monate", "notice", "3 Monate", "Frist: 3 Monate"),
        (_M04, "notice", "3 Monate", "Kündigungsfrist: 3 Monate"),
        (_M04, "notice", "1 Monat", "1 Monat"),
        (_M05, "end", "31.03.2028", "Der Vertrag endet am 31.03.2028"),
    ],
)
def test_a_quote_cut_out_of_an_alternative_is_uncertain(text: str, field: str, value: str, quote: str) -> None:
    terms = _decide(text, **{field: (value, quote)})
    assert terms[fields.NOTICE_PERIOD if field == "notice" else fields.CONTRACT_END] == UNCERTAIN


@pytest.mark.parametrize(
    ("text", "field", "value", "quote"),
    [
        ("Ende: 3 1.12.2027", "end", "1.12.2027", "1.12.2027"),
        ("Frist: 1 3 Monate", "notice", "3 Monate", "3 Monate"),
        ("Vertragsnummer 1234 5678 90", "number", "1234", "1234"),
        ("Vertragsnummer 1234 5678 90", "number", "1234", "Vertragsnummer 1234 5678 90"),
    ],
)
def test_a_piece_of_a_split_number_is_uncertain(text: str, field: str, value: str, quote: str) -> None:
    names = {"end": fields.CONTRACT_END, "notice": fields.NOTICE_PERIOD, "number": fields.CONTRACT_NUMBER}
    assert _decide(text, **{field: (value, quote)})[names[field]] == UNCERTAIN


@pytest.mark.parametrize(
    "text",
    [
        "Der Vertrag läuft automatisch weiter",
        "läuft bis 31.12.2027 und wird automatisch erneuert",
        "Der Vertrag endet am 31.12.2027. Er wird automatisch fortgesetzt",
        "Der Test endet automatisch und geht in ein Abo über",
    ],
)
def test_a_contract_that_continues_does_not_end(text: str) -> None:
    assert map_renewal(text) is None
    assert _decide(text, renewal=(text, text))[fields.RENEWAL] == UNCERTAIN


@pytest.mark.parametrize(
    "text",
    ["Der Vertrag läuft zum 31.12.2027 automatisch aus", "Er endet automatisch. Eine weitere Kündigung entfällt."],
)
def test_wording_that_ends_a_contract(text: str) -> None:
    assert map_renewal(text) == "endet automatisch"


@pytest.mark.parametrize(
    "text",
    [
        "zum 1. eines Monats",
        "zum 15. eines Monats",
        "zum Letzten eines Monats",
        "zum 31.12. eines Jahres",
        "zum Quartalsende eines Jahres",
        "Der Vertrag kann mit Ablauf eines Monats gekündigt werden",
        "Kündigung bis Ende eines Monats",
        "jeweils Ende eines Monats kündbar",
        "Kündigung bis 15. eines Monats",
        "Kündigung mit Ablauf eines Jahres",
    ],
)
def test_a_target_date_is_not_a_period(text: str) -> None:
    assert map_notice_period(text) is None
    assert _decide(text, notice=(text, text))[fields.NOTICE_PERIOD] == UNCERTAIN


def test_a_period_next_to_a_target_date_still_maps() -> None:
    assert map_notice_period("innerhalb eines Monats") == "1 Monat"
    assert map_notice_period("3 Monate zum 15. eines Monats") == "3 Monate"


def test_an_open_ended_contract_without_a_date_has_no_end() -> None:
    text = "Der Vertrag ist unbefristet."
    terms = _decide(text, end=("", text), renewal=("unbefristet", text))
    assert terms[fields.CONTRACT_END] == ABSENT


@pytest.mark.parametrize(
    "text",
    [
        "Frist von drei Monaten oder eines Monats",
        "Frist von drei Monaten bzw. eines Monats",
        "Frist von drei Monaten, nach Ablauf der Mindestlaufzeit eines Monats",
        "Frist von sechs Monaten, für Verbraucher eines Monats",
        "3 Monate, danach monatlich",
        "3 Monate, danach 1 Kalendermonat",
        "3 Monate, danach ein Quartal",
    ],
)
def test_a_second_period_in_the_quote_is_uncertain(text: str) -> None:
    assert map_notice_period(text) is None
    assert _decide(text, notice=(text, text))[fields.NOTICE_PERIOD] == UNCERTAIN


@pytest.mark.parametrize(
    "text",
    [
        "31.12.2027 oder am 30.06.28",
        "31.12.2027 bzw. 3l.12.2028",
        "31.12.2027 oder 30.06. des Folgejahres",
    ],
)
def test_a_second_date_in_the_quote_is_uncertain(text: str) -> None:
    assert map_end_date(text) is None
    assert _decide(text, end=(text, text))[fields.CONTRACT_END] == UNCERTAIN


@pytest.mark.parametrize(
    ("text", "cut"),
    [
        ("Der Vertrag wird nicht auf unbestimmte Zeit geschlossen", "auf unbestimmte Zeit"),
        ("Der Vertrag ist nicht mehr unbefristet", "unbefristet"),
        ("Es wird kein Vertrag auf unbestimmte Zeit geschlossen", "auf unbestimmte Zeit"),
        ("Dies ist keine unbefristet laufende Police", "unbefristet"),
        ("Unbefristet ist der Vertrag nicht.", "Unbefristet"),
    ],
)
def test_a_negated_open_end_is_uncertain(text: str, cut: str) -> None:
    assert map_renewal(text) is None
    for quote in (text, cut):
        terms = _decide(text, end=("", text), renewal=("unbefristet", quote))
        assert terms[fields.RENEWAL] == terms[fields.CONTRACT_END] == UNCERTAIN


@pytest.mark.parametrize("word", ["nach Ablauf der Mindestlaufzeit", "sonst", "ansonsten", "dann"])
def test_a_later_period_after_the_quote_is_uncertain(word: str) -> None:
    text = f"Die Kündigungsfrist beträgt 3 Monate, {word} 1 Monat."
    assert _decide(text, notice=("3 Monate", "3 Monate"))[fields.NOTICE_PERIOD] == UNCERTAIN


def test_a_start_date_does_not_give_an_open_ended_contract_an_end() -> None:
    text = "Das Mietverhältnis beginnt am 01.09.2027 und ist unbefristet."
    terms = _decide(text, end=("", text), renewal=("unbefristet", text))
    assert terms[fields.CONTRACT_END] == ABSENT


@pytest.mark.parametrize(
    ("text", "cut"),
    [
        ("Der Vertrag verlängert sich jeweils um ½ Jahr", "2 Jahr"),
        ("Der Vertrag verlängert sich jeweils um 1½ Jahre", "½ Jahre"),
        ("Der Vertrag verlängert sich jeweils um 1 ½ Jahre", "2 Jahre"),
    ],
)
def test_a_fraction_is_not_read_as_its_denominator(text: str, cut: str) -> None:
    assert map_renewal(text) is None
    for quote in (text, cut):
        assert _decide(text, renewal=("24 Monate", quote))[fields.RENEWAL] == UNCERTAIN


@pytest.mark.parametrize(
    ("text", "field", "value", "cut"),
    [
        ("Der Vertrag wird nicht um 12 Monate verlängert", "renewal", "12 Monate", "12 Monate"),
        ("Eine Verlängerung um 12 Monate erfolgt nicht", "renewal", "12 Monate", "12 Monate"),
        ("Eine automatische Verlängerung um 24 Monate ist ausgeschlossen", "renewal", "24 Monate", "24 Monate"),
        ("Die Verlängerung erfolgt nicht monatlich", "renewal", "monatlich", "monatlich"),
        ("Der Vertrag endet nicht zum 31.12.2027, sondern läuft weiter", "end", "31.12.2027", "31.12.2027"),
        ("Der Vertrag endet nicht am 31. März 2028", "end", "31. März 2028", "31. März 2028"),
        ("Die Kündigungsfrist beträgt nicht 3 Monate", "notice", "3 Monate", "3 Monate"),
    ],
)
def test_a_negated_value_is_uncertain(text: str, field: str, value: str, cut: str) -> None:
    mapping, name = {
        "end": (map_end_date, fields.CONTRACT_END),
        "notice": (map_notice_period, fields.NOTICE_PERIOD),
        "renewal": (map_renewal, fields.RENEWAL),
    }[field]
    assert mapping(text) is None
    for quote in (text, cut):
        assert _decide(text, **{field: (value, quote)})[name] == UNCERTAIN


@pytest.mark.parametrize(
    "text",
    [
        "Er verlängert sich, sofern er nicht mit einer Frist von 3 Monaten gekündigt wird.",
        "Erfolgt keine Kündigung 3 Monate vor Ablauf, verlängert er sich.",
        "Sie ist jederzeit mit einer Frist von 3 Monaten kündbar.",
    ],
)
def test_wording_next_to_a_notice_period_keeps_it(text: str) -> None:
    assert _decide(text, notice=("3 Monate", text))[fields.NOTICE_PERIOD] == Term("value", "3 Monate")


def test_a_contract_that_does_not_renew_keeps_its_end_date() -> None:
    text = "Der Vertrag endet am 31.12.2027 und verlängert sich nicht."
    terms = _decide(text, end=("31.12.2027", text), renewal=("endet automatisch", text))
    assert terms[fields.CONTRACT_END] == Term("value", "2027-12-31")
    assert terms[fields.RENEWAL] == Term("value", "endet automatisch")


@pytest.mark.parametrize(
    "text",
    [
        "3 Monate, danach 1 Mon.",
        "3 Monate / 6 Wo.",
        "3 Monate zum Laufzeitende, danach jederzeit kündbar",
    ],
)
def test_a_second_abbreviated_or_unitless_period_is_uncertain(text: str) -> None:
    assert map_notice_period(text) is None
    assert _decide(text, notice=(text, text))[fields.NOTICE_PERIOD] == UNCERTAIN


def test_the_contract_number_is_returned_as_printed() -> None:
    terms = _decide("Nr. AB-12345", number=("ab-12345", "nr. ab-12345"))
    assert terms[fields.CONTRACT_NUMBER] == Term("value", "AB-12345")
