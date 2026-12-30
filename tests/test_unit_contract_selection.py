"""Which document of a contract carries its terms (D-68). Invented data only."""

from __future__ import annotations

from dataclasses import replace
from datetime import date

from backend.contracts import fields
from backend.contracts.selection import (
    ContractDocument,
    contract_values,
    newest_per_contract,
    normalise_number,
)
from backend.contracts.terms import ABSENT, UNCERTAIN, Term

TODAY = date(2030, 1, 1)
END = Term("value", "2031-12-31", "endet am 31.12.2031")


def _doc(document_id: int, day: int = 1, **kwargs) -> ContractDocument:
    terms = dict.fromkeys(fields.FIELDS, ABSENT) | {
        fields.CONTRACT_END: kwargs.pop("end", END),
        fields.NOTICE_PERIOD: kwargs.pop("notice", ABSENT),
    }
    return ContractDocument(
        document_id=document_id,
        correspondent_id=kwargs.pop("correspondent", 1),
        number=normalise_number(kwargs.pop("number", "AB-1")),
        document_date=date(2029, 1, day),
        terms=terms,
        cancellation=kwargs.pop("cancellation", False),
    )


def _targets(*documents: ContractDocument) -> list[int]:
    return sorted(d.document_id for d in newest_per_contract(documents).values())


def test_a_newer_invoice_without_a_term_is_not_the_target() -> None:
    assert _targets(_doc(1), _doc(2, day=9, end=ABSENT)) == [1]
    assert _targets(_doc(1), _doc(2, day=9, end=UNCERTAIN)) == [1]


def test_same_date_goes_to_the_higher_id() -> None:
    assert _targets(_doc(7), _doc(3)) == [7]


def test_another_number_read_from_a_text_is_not_filled_in() -> None:
    def numbered(document: ContractDocument, printed: str) -> ContractDocument:
        number = Term("value", printed)
        return replace(document, terms={**document.terms, fields.CONTRACT_NUMBER: number})

    policy = numbered(_doc(1), "AB-1")
    # Grouped by its field; its text shows e.g. a customer number.
    invoice = numbered(_doc(2, day=9, end=ABSENT), "K-9")

    values, _ = contract_values(policy, [invoice], today=TODAY)

    assert values[fields.CONTRACT_NUMBER][0] == "AB-1"


def test_a_cancellation_is_never_the_target() -> None:
    assert _targets(_doc(1), _doc(2, day=9, cancellation=True)) == [1]


def test_without_a_number_each_document_is_its_own_contract() -> None:
    assert _targets(_doc(1, number=""), _doc(2, number="")) == [1, 2]


def test_a_number_spelled_differently_is_the_same_contract() -> None:
    assert _targets(_doc(1, number="ab 1/2"), _doc(2, day=9, number="AB-12")) == [2]


def test_two_contracts_of_one_correspondent() -> None:
    assert _targets(_doc(1, number="AB-1"), _doc(2, number="CD-2")) == [1, 2]


def test_notice_period_comes_from_the_newest_document_that_states_it() -> None:
    target = _doc(1, notice=Term("value", fields.NOTICE_1_MONTH, "1 Monat"))
    invoice = _doc(2, day=9, end=ABSENT, notice=Term("value", fields.NOTICE_3_MONTHS, "3 Monate"))

    values, review = contract_values(target, [invoice], today=TODAY)

    assert values[fields.NOTICE_PERIOD] == (fields.NOTICE_3_MONTHS, "")  # no quote from elsewhere
    assert values[fields.CONTRACT_END] == ("2031-12-31", END.quote)
    assert review is False
    assert contract_values(invoice, [target], today=TODAY) == ({}, False)


def test_an_uncertain_field_of_the_target_is_not_filled_from_elsewhere() -> None:
    older = _doc(1, notice=Term("value", fields.NOTICE_1_MONTH, "1 Monat"))

    values, review = contract_values(_doc(2, day=9, notice=UNCERTAIN), [older], today=TODAY)

    assert fields.NOTICE_PERIOD not in values
    assert review is True


def test_a_known_cancellation_leaves_the_status_empty() -> None:
    values, review = contract_values(_doc(1), [_doc(2, day=9, cancellation=True)], today=TODAY)

    assert fields.STATUS not in values
    assert review is True


def test_status_is_active_only_until_the_end_date() -> None:
    assert contract_values(_doc(1), [], today=date(2031, 12, 31))[0][fields.STATUS][0] == "aktiv"
    assert fields.STATUS not in contract_values(_doc(1), [], today=date(2032, 1, 1))[0]


def test_a_document_with_only_an_unclear_term_needs_a_look_unless_superseded() -> None:
    unclear = _doc(2, day=9, end=UNCERTAIN)

    assert contract_values(unclear, [_doc(1)], today=TODAY) == ({}, True)
    assert contract_values(unclear, [_doc(3, day=20)], today=TODAY) == ({}, False)
    assert contract_values(_doc(1, end=ABSENT), [], today=TODAY) == ({}, False)
