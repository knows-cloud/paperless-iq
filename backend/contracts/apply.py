"""The reviewer's decision on a proposal: the only way the backfill writes to Paperless (D-71)."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from backend.audit_log import AuditLogService
from backend.background import spawn
from backend.contracts import fields, ownership, proposals
from backend.contracts.ownership import accepts, field_value
from backend.custom_field_values import forget_definitions, merge_with_document_fields
from backend.document_meta import document_meta
from backend.indexing import schedule_reembed
from backend.models import iso_date
from backend.name_matching import same_ignoring_case
from backend.orm_models import ContractProposalORM
from backend.paperless_client import PaperlessNGXClient

logger = logging.getLogger(__name__)

_WRITE_FAILED = "The change could not be written to Paperless NGX."  # also: nothing was sent
_SETUP_HINT = "Run the setup under Settings → Contracts."


class DecisionBody(BaseModel):
    # A misspelled "edits" must not accept the proposal unchanged.
    model_config = ConfigDict(extra="forbid")

    updated_at: datetime  # the proposal's, as the reviewer loaded it


class AcceptBody(DecisionBody):
    # Only what the reviewer changed; null or "" empties the field.
    edits: dict[str, str | None] = {}

    @field_validator("edits")
    @classmethod
    def _known_fields_and_values(cls, edits: dict[str, str | None]) -> dict[str, str | None]:
        checked: dict[str, str | None] = {}
        for name, raw in edits.items():
            if name not in fields.FIELDS:
                raise ValueError(f"Unknown field: {name}")
            value = (raw or "").strip() or None
            if value and name == fields.CONTRACT_END and iso_date(value) is None:
                raise ValueError(f"{name} must be a date as YYYY-MM-DD")
            if value and name in fields.OPTIONS and value not in fields.OPTIONS[name]:
                raise ValueError(f"{name} must be one of: {', '.join(fields.OPTIONS[name])}")
            checked[name] = value
        return checked


class DecisionError(Exception):
    """Why a proposal could not be decided; the router turns it into the response."""

    def __init__(self, status: HTTPStatus, detail: str | dict[str, Any]) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _utc(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)  # SQLite drops the zone


async def _open_proposal(
    session: AsyncSession, proposal_id: int, updated_at: datetime
) -> ContractProposalORM:
    """The proposal, if it is undecided and still the version the reviewer saw."""
    row = await session.get(ContractProposalORM, proposal_id)
    if row is None:
        raise DecisionError(HTTPStatus.NOT_FOUND, "Proposal not found.")
    if row.status not in proposals.OPEN:
        raise DecisionError(HTTPStatus.CONFLICT, f"The proposal is already {row.status}.")
    if _utc(row.updated_at) != _utc(updated_at):
        raise DecisionError(HTTPStatus.CONFLICT, {
            "code": "proposal_changed",
            "message": "The proposal changed since it was loaded; nothing was written. Check it again.",
        })
    return row


def _close(row: ContractProposalORM, status: proposals.Status, actor: str | None) -> None:
    row.status, row.error, row.decided_by = status, None, actor
    row.decided_at = row.updated_at = datetime.now(UTC)


async def reject(
    session: AsyncSession, proposal_id: int, body: DecisionBody, *, actor: str | None
) -> None:
    """Nothing is written to Paperless."""
    _close(await _open_proposal(session, proposal_id, body.updated_at), "rejected", actor)
    await session.commit()


async def _document(paperless: PaperlessNGXClient, document_id: int) -> dict[str, Any]:
    try:
        return await paperless.get_document(document_id)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != HTTPStatus.NOT_FOUND:
            raise
        raise DecisionError(
            HTTPStatus.CONFLICT, "The document no longer exists in Paperless NGX."
        ) from exc


async def _review_tag(
    paperless: PaperlessNGXClient, document: Mapping[str, Any]
) -> tuple[list[int], tuple[str, str]] | None:
    """The document's tags plus the review tag and their names before and after; None if set."""
    names = {tag["id"]: tag["name"] for tag in await paperless.list_all("tags")}
    found = same_ignoring_case(fields.REVIEW_TAG, list(names.values()))
    if found is None:
        raise DecisionError(
            HTTPStatus.CONFLICT, f"The tag “{fields.REVIEW_TAG}” does not exist. {_SETUP_HINT}"
        )
    tag_id = next(i for i, name in names.items() if name == found)
    tags: list[int] = document.get("tags") or []
    if tag_id in tags:
        return None
    before = ", ".join(names.get(i, str(i)) for i in tags)
    return [*tags, tag_id], (before, f"{before}, {found}" if before else found)


async def _patch(
    paperless: PaperlessNGXClient,
    document_id: int,
    values: Mapping[str, str | None],
    tags: list[int] | None,
) -> dict[str, Any]:
    patch: dict[str, Any] = {} if tags is None else {"tags": tags}
    if values:
        forget_definitions(paperless)  # an option created a moment ago must resolve
        sent: dict[str, Any] = {}
        patch["custom_fields"] = await merge_with_document_fields(
            paperless, document_id, dict(values), sent=sent
        )
        # The merge skips or empties what it cannot resolve; that must not reach Paperless.
        if {n: v is None for n, v in sent.items()} != {n: v is None for n, v in values.items()}:
            raise ValueError("Not every contract value could be resolved.")
    return await paperless.patch_document(document_id, patch)


async def accept(  # noqa: PLR0913 -- the request's parts, one caller
    session: AsyncSession,
    paperless: PaperlessNGXClient,
    proposal_id: int,
    body: AcceptBody,
    *,
    actor: str | None,
    vector_store: Any,
) -> None:
    """Write the proposed values, with ``body.edits`` laid over them, to the target document.

    The edits are the reviewer's own values; the rest is recorded as PIQ's (D-69).
    Everything is checked against Paperless right before the one PATCH.
    """
    edits = body.edits
    row = await _open_proposal(session, proposal_id, body.updated_at)
    document_id = row.document_id
    proposed = proposals.proposed_fields(row)
    definitions = {d["name"].casefold(): d for d in await paperless.list_custom_field_definitions()}
    document = await _document(paperless, document_id)
    new = {
        name: field.value
        for name, field in proposed.items()
        if field.state == "value" and name not in edits
    } | dict(edits)

    if missing := [
        name
        for name, value in new.items()
        if value is not None
        and ((found := definitions.get(name.casefold())) is None or not accepts(found, value))
    ]:
        raise DecisionError(HTTPStatus.CONFLICT, {
            "message": f"Field or option missing in Paperless NGX. {_SETUP_HINT}",
            "fields": missing,
        })

    held = {
        name: field_value(document, definition["id"])
        for name in fields.FIELDS
        if (definition := definitions.get(name.casefold()))
    }
    seen: dict[str, str] = json.loads(row.current_json)
    written = await ownership.written(document_id)
    conflicts: list[str] = []
    changes: dict[str, str | None] = {}
    audit: dict[str, tuple[str | None, str | None]] = {}
    for name, value in new.items():
        if (definition := definitions.get(name.casefold())) is None:
            continue  # only an emptied field gets here
        current = held[name]
        shown = proposals.shown(definition, current) if current else ""
        # Already there: nothing to write, and whoever put it there keeps it.
        same = (
            not current if value is None
            else bool(current) and ownership.holds(definition, current, value)
        )
        if same:
            continue
        changes[name] = value
        audit[name] = (shown or None, value)
        # A human's value: the reviewer may replace what the proposal showed, nothing newer.
        if not ownership.may_write(definition, current, written.get(name)) and (
            name not in edits or shown != seen.get(name, "")
        ):
            conflicts.append(name)

    if conflicts:
        row.current_json = json.dumps(proposals.current_values(document, definitions), ensure_ascii=False)
        row.updated_at = datetime.now(UTC)
        await session.commit()
        raise DecisionError(HTTPStatus.CONFLICT, {
            "code": "changed_by_hand",  # the page offers these fields for a new decision
            "message": "Changed by hand since the proposal was built; nothing was written.",
            "fields": conflicts,
        })

    tags: list[int] | None = None
    if any(
        field.state == "uncertain" and name not in edits and not held.get(name)
        for name, field in proposed.items()
    ) and (added := await _review_tag(paperless, document)):
        tags, audit["tags"] = added

    patched: dict[str, Any] | None = None
    if changes or tags is not None:
        try:
            patched = await _patch(paperless, document_id, changes, tags)
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Contract proposal %d: write to document %d failed: %r", proposal_id, document_id, exc)
            row.status, row.error, row.updated_at = "failed", _WRITE_FAILED, datetime.now(UTC)
            await session.commit()
            raise DecisionError(HTTPStatus.BAD_GATEWAY, _WRITE_FAILED) from exc

    source = f"user:{actor}" if actor else "human"
    ours = {name: value for name, value in changes.items() if value is not None and name not in edits}
    # A value the reviewer set is a human's. An emptied one keeps its record: cleared by a human.
    theirs = {name for name, value in edits.items() if value is not None}
    await ownership.replace_records(
        session, document_id, touched=theirs | ours.keys(), values=ours, source=source
    )
    _close(row, "accepted", actor)
    await AuditLogService(session).record_changes(  # commits the decision and the records too
        document_id, audit, source, document_title=document.get("title") or None
    )
    if patched and vector_store:
        spawn(_reembed(paperless, vector_store, patched))


async def _reembed(paperless: PaperlessNGXClient, vector_store: Any, document: Mapping[str, Any]) -> None:
    try:
        if content := document.get("content"):
            meta = document_meta(document, await paperless.entity_maps_for(document))
            await schedule_reembed(document["id"], content, meta, vector_store, source="approval")
    except Exception:
        logger.warning("Re-embed after a contract proposal failed for document %d.", document["id"], exc_info=True)
