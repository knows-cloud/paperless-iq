"""Which document of a contract carries its terms, and which values it gets (D-68). Pure."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date

from backend.contracts import fields
from backend.contracts.terms import Term

# The fields that make a term; a number or a status alone is none.
TERM_FIELDS = (fields.CONTRACT_END, fields.NOTICE_PERIOD, fields.RENEWAL)

ContractKey = tuple[str, int] | tuple[int, str]


@dataclass(frozen=True)
class ContractDocument:
    document_id: int
    correspondent_id: int | None
    number: str | None  # normalised contract number
    document_date: date | None
    terms: Mapping[str, Term]
    cancellation: bool  # a provider's cancellation confirmation


def normalise_number(number: str) -> str:
    """Without spaces, punctuation and case: the same contract however it is printed."""
    return "".join(c for c in number.casefold() if c.isalnum())


def contract_key(document: ContractDocument) -> ContractKey:
    """Correspondent and number; without one of them the document is its own contract."""
    if document.correspondent_id is None or not document.number:
        return ("document", document.document_id)
    return (document.correspondent_id, document.number)


def _age(document: ContractDocument) -> tuple[date, int]:
    return (document.document_date or date.min, document.document_id)


def _states_term(document: ContractDocument) -> bool:
    return not document.cancellation and (
        document.terms[fields.CONTRACT_END].state == "value"
        or document.terms[fields.RENEWAL].value == fields.RENEWAL_OPEN_ENDED
    )


def newest_per_contract(documents: Iterable[ContractDocument]) -> dict[ContractKey, ContractDocument]:
    """Per contract the newest document, not a cancellation, that states an end or is open-ended."""
    stated = sorted(filter(_states_term, documents), key=_age)
    return {contract_key(document): document for document in stated}


def contract_values(
    analyzed: ContractDocument, others: Sequence[ContractDocument], *, today: date
) -> tuple[dict[str, tuple[str, str]], bool]:
    """``{field: (value, quote)}`` for ``analyzed`` and whether it needs a look.

    ``others`` are the other documents of the same contract. The quote is empty unless
    ``analyzed`` itself states the value.
    """
    documents = sorted([analyzed, *others], key=_age, reverse=True)
    terms = analyzed.terms
    target = newest_per_contract(documents).get(contract_key(analyzed))
    if target is not analyzed:
        superseded = target is not None and _age(target) > _age(analyzed)
        return {}, not superseded and any(terms[name].state == "uncertain" for name in TERM_FIELDS)

    values: dict[str, tuple[str, str]] = {}
    end = terms[fields.CONTRACT_END]
    if end.value:
        values[fields.CONTRACT_END] = (end.value, end.quote)
    for name in (fields.NOTICE_PERIOD, fields.RENEWAL, fields.CONTRACT_NUMBER):
        if terms[name].state == "uncertain":
            continue
        stating = (d for d in documents if d.terms[name].value)
        if name == fields.CONTRACT_NUMBER:
            # A document grouped by its field may print another number, e.g. a customer number.
            stating = (
                d for d in stating if normalise_number(d.terms[name].value or "") == analyzed.number
            )
        source = next(stating, None)
        if source and (value := source.terms[name].value):
            values[name] = (value, source.terms[name].quote if source is analyzed else "")

    cancelled = any(d.cancellation for d in documents)
    status = terms[fields.STATUS]
    running = not end.value or date.fromisoformat(end.value) >= today
    if running and not cancelled and status.state != "uncertain":
        quote = status.quote if status.value == fields.STATUS_ACTIVE else ""
        values[fields.STATUS] = (fields.STATUS_ACTIVE, quote)
    return values, cancelled or any(term.state == "uncertain" for term in terms.values())
