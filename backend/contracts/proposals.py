"""The ``contract_proposals`` table: one reviewable proposal per contract.

Built from ``contract_documents`` at the end of a backfill (D-70), and by the analysis of a
cancellation confirmation (D-72). Paperless is only read.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from typing import Any, Literal

from pydantic import BaseModel, TypeAdapter
from sqlalchemy import delete, func, select

from backend.contracts import fields, ownership, store
from backend.contracts.ownership import accepts, field_value
from backend.contracts.selection import (
    ContractDocument,
    ContractKey,
    contract_key,
    contract_status,
    newest_first,
    newest_per_contract,
    stated_values,
)
from backend.contracts.terms import Reason, Term
from backend.database import AsyncSessionLocal
from backend.llm_output import MAX_QUOTE_CHARS
from backend.models import iso_date
from backend.orm_models import ContractProposalORM
from backend.paperless_client import PaperlessNGXClient

logger = logging.getLogger(__name__)

Status = Literal["pending", "accepted", "rejected", "failed"]
Source = Literal["backfill", "cancellation"]
_SOURCE: Source = "backfill"
_CANCELLATION: Source = "cancellation"
# Held while rows are decided or written: accept, reject, the scan and a cancellation.
deciding = asyncio.Lock()
# Nobody has decided these: a run updates them, or removes them when nothing is left to propose.
OPEN: tuple[Status, ...] = ("pending", "failed")
NO_NUMBER = "no_number"


class ProposedField(BaseModel):
    """One field of a proposal. Only ``value`` entries are meant to be written."""

    state: Literal["value", "uncertain", "owned"]  # owned: a human's (D-69)
    value: str | None = None
    quote: str = ""
    source_document_id: int | None = None
    reason: Reason | None = None  # why it is uncertain
    stated: str | None = None  # the end date that was not taken


_FIELDS = TypeAdapter(dict[str, ProposedField])


def proposed_fields(row: ContractProposalORM) -> dict[str, ProposedField]:
    return _FIELDS.validate_json(row.proposed_json)


def _values(entries: Mapping[str, ProposedField]) -> dict[str, str | None]:
    return {name: f.value for name, f in entries.items() if f.state == "value"}


class ContractProposal(BaseModel):
    id: int
    contract_key: str
    document_id: int
    correspondent_id: int | None
    correspondent_name: str | None
    document_titles: dict[int, str]  # the target and the sources that Paperless still has
    fields: dict[str, ProposedField]
    current: dict[str, str]
    flags: list[str]
    status: Status
    source: Source
    error: str | None
    created_at: datetime
    updated_at: datetime
    decided_at: datetime | None
    decided_by: str | None


class ProposalPage(BaseModel):
    items: list[ContractProposal]
    total: int
    page: int
    page_size: int


@dataclass(frozen=True)
class _Draft:
    document_id: int
    fields: dict[str, ProposedField]
    current: dict[str, str]
    flags: list[str]

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(
            json.dumps([self.document_id, _values(self.fields)], sort_keys=True).encode()
        ).hexdigest()


def _as_of(document: ContractDocument, today: date) -> ContractDocument:
    """A stored end that has passed since it was read counts like one that had passed then."""
    end = document.terms[fields.CONTRACT_END]
    if not end.value or date.fromisoformat(end.value) >= today:
        return document
    past = Term("uncertain", quote=end.quote, reason="past_end_date", stated=end.value)
    return replace(document, terms={**document.terms, fields.CONTRACT_END: past})


def _entry(term: Term, source: ContractDocument, value: str | None = None) -> ProposedField:
    quote = " ".join(term.quote.split())[:MAX_QUOTE_CHARS]
    if value:
        return ProposedField(
            state="value", value=value, quote=quote, source_document_id=source.document_id
        )
    return ProposedField(
        state="uncertain", quote=quote, source_document_id=source.document_id,
        reason=term.reason, stated=term.stated,
    )


def _from_documents(
    target: ContractDocument, documents: Sequence[ContractDocument], today: date
) -> dict[str, ProposedField]:
    """What the documents say, newest first, before looking at what Paperless holds."""
    values = stated_values(target, documents)
    entries: dict[str, ProposedField] = {}
    for name in (
        fields.CONTRACT_END, fields.NOTICE_PERIOD, fields.RENEWAL, fields.CONTRACT_NUMBER
    ):
        if name in values:
            value, source = values[name]
            entries[name] = _entry(source.terms[name], source, value)
            continue
        candidates = [target] if name == fields.CONTRACT_END else [target, *documents]
        if unclear := next((d for d in candidates if d.terms[name].state == "uncertain"), None):
            entries[name] = _entry(unclear.terms[name], unclear)

    status = contract_status(target, documents, today=today)
    if status is None:  # only a passed end leaves a target without a status
        entries[fields.STATUS] = _entry(target.terms[fields.CONTRACT_END], target)
        return entries
    source = target
    if status == fields.STATUS_INACTIVE:
        source = next(d for d in documents if d.cancellation)
    term = source.terms[fields.STATUS]
    proof = term if term.value == status else Term("value", status)
    entries[fields.STATUS] = _entry(proof, source, status)
    return entries


def shown(definition: Mapping[str, Any], held: str) -> str:
    if definition["data_type"] == "date":
        return iso_date(held[:10]) or held
    if definition["data_type"] == "select":
        return ownership.option_label(definition, held) or held
    return held


def current_values(
    document: Mapping[str, Any], definitions: Mapping[str, Mapping[str, Any]]
) -> dict[str, str]:
    """What the document holds in the contract fields, as shown to the reviewer."""
    return {
        name: shown(definition, held)
        for name in fields.FIELDS
        if (definition := definitions.get(name.casefold()))
        and (held := field_value(document, definition["id"]))
    }


async def _draft(
    target: ContractDocument,
    documents: Sequence[ContractDocument],
    document: Mapping[str, Any],
    definitions: Mapping[str, Mapping[str, Any]],
    today: date,
) -> _Draft | None:
    """The proposal for one contract; None if there is nothing to change."""
    found = _from_documents(target, documents, today)
    written = await ownership.written(target.document_id)
    entries: dict[str, ProposedField] = {}
    change = False
    for name in fields.FIELDS:
        definition = definitions.get(name.casefold())
        if definition is None:
            continue
        held = field_value(document, definition["id"])
        if (entry := found.get(name)) is None:
            continue
        if not ownership.may_write(definition, held, written.get(name)):
            entries[name] = ProposedField(state="owned")
        elif entry.value and not accepts(definition, entry.value):
            logger.warning(
                "Option missing in Paperless, %s not proposed for document %d.",
                name, target.document_id,
            )
        else:
            entries[name] = entry
            # An empty field to fill in, by PIQ or by the reviewer, or a value to replace.
            change = change or not held or (
                entry.value is not None and not ownership.holds(definition, held, entry.value)
            )
    if not change:
        return None
    flags = [] if target.number else [NO_NUMBER]
    return _Draft(target.document_id, entries, current_values(document, definitions), flags)


def _answered(row: ContractProposalORM, draft: _Draft) -> bool:
    """An accepted proposal asks again only for another document or a new value: what the
    reviewer changed or left empty was decided too. The same goes for a rejected cancellation."""
    values = _values(draft.fields)
    if row.source == _CANCELLATION:
        # It asked about the status only: what the document already holds is no new question.
        values = {
            name: value for name, value in values.items()
            if str(value).casefold() != draft.current.get(name, "").casefold()
        }
    elif row.status != "accepted":
        return False
    return row.document_id == draft.document_id and values.items() <= _values(proposed_fields(row)).items()


def _write(row: ContractProposalORM, draft: _Draft, source: Source) -> None:
    """Make ``row`` the pending proposal of ``draft``."""
    row.document_id = draft.document_id
    row.proposed_json = _FIELDS.dump_json(draft.fields).decode()
    row.current_json = json.dumps(draft.current, ensure_ascii=False)
    row.flags_json = json.dumps(draft.flags)
    row.status, row.source, row.fingerprint = "pending", source, draft.fingerprint
    row.error, row.decided_at, row.decided_by = None, None, None
    row.updated_at = datetime.now(UTC)


async def _save(key: str, draft: _Draft) -> None:
    """Insert or update; a decided proposal comes back only if it asks something new."""
    row_type = ContractProposalORM
    async with AsyncSessionLocal() as db:
        row = await db.scalar(select(row_type).where(row_type.contract_key == key))
        source = _SOURCE
        if row is not None and row.source == _CANCELLATION and row.document_id == draft.document_id:
            # The scan may not see the confirmation (its type not applied yet): keep its status,
            # open or decided, so that no proposal asks to undo it.
            status = draft.fields.get(fields.STATUS)
            if status is None or status.state != "owned":
                asked = proposed_fields(row)[fields.STATUS]
                draft = replace(draft, fields={**draft.fields, fields.STATUS: asked})
                source = _CANCELLATION
        if row is None:
            row = row_type(contract_key=key)
            db.add(row)
        elif row.status not in OPEN and (row.fingerprint == draft.fingerprint or _answered(row, draft)):
            return
        _write(row, draft, source)
        await db.commit()


def _cancellation_entry(confirmation: ContractDocument) -> ProposedField:
    entry = _entry(confirmation.terms[fields.STATUS], confirmation, fields.STATUS_INACTIVE)
    # Vertragsende is not proposed: a date the confirmation names is only shown.
    end = " ".join(confirmation.terms[fields.CONTRACT_END].quote.split())[:MAX_QUOTE_CHARS]
    if end and end not in entry.quote:
        entry.quote = f"{entry.quote} … {end}"
    return entry


async def propose_cancellation(
    confirmation: ContractDocument,
    target: ContractDocument,
    definitions: Mapping[str, Mapping[str, Any]],
    fetch: Callable[[int], Awaitable[Mapping[str, Any]]],
) -> bool:
    """Propose ``Vertragsstatus = inaktiv`` for ``target`` (D-72).

    Nothing happens if the status is a human's, already there or already asked about. An open
    proposal for the same document keeps its other fields. False if an earlier rejection
    covers this other confirmation too: the caller tags it for review.
    """
    definition = definitions.get(fields.STATUS.casefold())
    if definition is None or not accepts(definition, fields.STATUS_INACTIVE):
        logger.warning(
            "Vertragsstatus field or option missing in Paperless, cancellation of document %d not proposed.",
            confirmation.document_id,
        )
        return True
    row_type = ContractProposalORM
    key = _key(contract_key(target))
    async with deciding:
        document = await fetch(target.document_id)
        held = field_value(document, definition["id"])
        written = await ownership.written(target.document_id)
        if not ownership.may_write(definition, held, written.get(fields.STATUS)):
            return True
        async with AsyncSessionLocal() as db:
            row = await db.scalar(select(row_type).where(row_type.contract_key == key))
            found = {} if row is None else proposed_fields(row)
            same_target = row is not None and row.document_id == target.document_id
            status = found.get(fields.STATUS)
            if row and same_target and status is not None and status.value == fields.STATUS_INACTIVE:
                return row.status != "rejected" or status.source_document_id == confirmation.document_id
            is_open = row is not None and row.status in OPEN
            # An open proposal for this document still has other fields to keep.
            keeps_fields = is_open and same_target
            if not keeps_fields and held and ownership.holds(definition, held, fields.STATUS_INACTIVE):
                return True
            # Another target's values do not belong on this document.
            entries = found if keeps_fields else {}
            entries[fields.STATUS] = _cancellation_entry(confirmation)
            if row is None:
                row = row_type(contract_key=key)
                db.add(row)
            draft = _Draft(target.document_id, entries, current_values(document, definitions), [])
            _write(row, draft, _CANCELLATION)
            await db.commit()
    return True


async def _remove_open(*, keep: set[str]) -> None:
    row = ContractProposalORM
    async with AsyncSessionLocal() as db:
        await db.execute(delete(row).where(
            row.source == _SOURCE, row.status.in_(OPEN), row.contract_key.not_in(keep)
        ))
        await db.commit()


def _key(key: ContractKey) -> str:
    return f"{key[0]}:{key[1]}"


async def generate(
    definitions: Mapping[str, Mapping[str, Any]],
    fetch: Callable[[int], Awaitable[dict[str, Any] | None]],
    *,
    today: date,
    stopped: Callable[[], bool],
) -> tuple[int, int] | None:
    """Bring the proposals in line with the stored documents.

    ``fetch`` returns a contract document as it is in Paperless now, None if it is gone.
    Rows are only touched between decisions (``deciding``).
    Returns how many contracts state no term and how many failed; None if ``stopped``.
    """
    if missing := [name for name in fields.FIELDS if name.casefold() not in definitions]:
        logger.warning("Contract fields missing in Paperless, not proposed: %s", ", ".join(missing))
    documents = [_as_of(d, today) for d in await store.documents()]
    contracts: dict[ContractKey, list[ContractDocument]] = {}
    for document in newest_first(documents):
        contracts.setdefault(contract_key(document), []).append(document)
    targets = newest_per_contract(documents, past_ends=True)

    keep: set[str] = set()
    failed = 0
    for key, target in targets.items():
        if stopped():
            return None
        try:
            # Reading is locked too: during an accept, PIQ's values are not yet recorded as its own.
            async with deciding:
                document = await fetch(target.document_id)
                if document and (
                    draft := await _draft(target, contracts[key], document, definitions, today)
                ):
                    await _save(_key(key), draft)
                    keep.add(_key(key))
        except Exception as exc:
            store.log_failure(
                logger, f"Contract proposal failed for document {target.document_id}", exc
            )
            keep.add(_key(key))  # not known to be obsolete
            failed += 1
    async with deciding:
        await _remove_open(keep=keep)
    return len(contracts) - len(targets), failed


async def _documents_by_id(
    paperless: PaperlessNGXClient, ids: set[int]
) -> dict[int, dict[str, Any]]:
    found: dict[int, dict[str, Any]] = {}
    if not ids:
        return found
    params = {"id__in": ",".join(map(str, sorted(ids))), "page_size": 100}
    async for page in paperless.document_pages(params):
        found |= {d["id"]: d for d in page if d["id"] in ids}
        if len(found) == len(ids):  # also ends early if Paperless ignores the filter
            break
    return found


async def proposal_page(
    paperless: PaperlessNGXClient, *, status: Status | None, page: int, page_size: int
) -> ProposalPage:
    """Proposals, last updated first, with the titles and names to show them."""
    row = ContractProposalORM
    where = [] if status is None else [row.status == status]
    async with AsyncSessionLocal() as db:
        total = await db.scalar(select(func.count()).select_from(row).where(*where)) or 0
        rows = list(await db.scalars(
            select(row).where(*where).order_by(row.updated_at.desc(), row.id.desc())
            .offset((page - 1) * page_size).limit(page_size)
        ))
    parsed = [proposed_fields(r) for r in rows]
    ids = {r.document_id for r in rows}
    ids |= {f.source_document_id for p in parsed for f in p.values() if f.source_document_id}
    documents = await _documents_by_id(paperless, ids)
    correspondents: Mapping[int, str] = {}
    if rows:
        correspondents = (await paperless.entity_maps())["correspondents"]

    items: list[ContractProposal] = []
    for found, proposed in zip(rows, parsed, strict=True):
        used = {found.document_id, *(f.source_document_id for f in proposed.values())}
        correspondent: int | None = documents.get(found.document_id, {}).get("correspondent")
        items.append(ContractProposal.model_validate({
            "id": found.id,
            "contract_key": found.contract_key,
            "document_id": found.document_id,
            "correspondent_id": correspondent,
            "correspondent_name": None if correspondent is None else correspondents.get(correspondent),
            "document_titles": {i: documents[i].get("title") or "" for i in used if i in documents},
            "fields": proposed,
            "current": json.loads(found.current_json),
            "flags": json.loads(found.flags_json),
            "status": found.status,
            "source": found.source,
            "error": found.error,
            "created_at": found.created_at,
            "updated_at": found.updated_at,
            "decided_at": found.decided_at,
            "decided_by": found.decided_by,
        }))
    return ProposalPage(items=items, total=total, page=page, page_size=page_size)
