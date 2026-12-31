"""Which contract values PIQ may overwrite: only the ones it wrote itself (D-69).

``contract_field_writes`` keeps, per document and field, the value PIQ wrote last. Whoever is
about to write a contract field asks ``may_write`` with the value Paperless holds right now.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts import fields
from backend.database import AsyncSessionLocal
from backend.models import iso_date
from backend.name_matching import same_ignoring_case
from backend.orm_models import ContractFieldWriteORM, SuggestionORM
from backend.settings_service import _settings_svc  # pyright: ignore[reportPrivateUsage]  # package-internal

_MANAGED = {name.casefold(): name for name in fields.FIELDS}
# Option labels: Paperless may spell them "Aktiv" where PIQ says "aktiv". RENEWAL may be a
# string field, where a change of case only then counts as unedited too; harmless.
_OPTION_FIELDS = {fields.NOTICE_PERIOD, fields.RENEWAL, fields.STATUS}


def may_write(definition: Mapping[str, Any], current: str, recorded: str | None) -> bool:
    """``current`` is the value in Paperless ("" if empty), ``recorded`` what PIQ wrote last.

    An empty field is free unless PIQ wrote it before: then a human cleared it. A filled one
    is PIQ's only while it still holds what PIQ wrote.
    """
    if not current:
        return recorded is None
    return recorded is not None and holds(definition, current, recorded)


def field_value(document: Mapping[str, Any], field_id: int) -> str:
    """The document's value of a custom field as text; "" if it has none."""
    entries: list[dict[str, Any]] = document.get("custom_fields") or []
    for entry in entries:
        if entry["field"] == field_id and entry["value"] is not None:
            return str(entry["value"]).strip()
    return ""


def accepts(definition: Mapping[str, Any], value: str) -> bool:
    """False for a select field without this option: approval would write an empty value."""
    if definition["data_type"] != "select":
        return True
    options: list[dict[str, Any]] = definition["extra_data"].get("select_options") or []
    return same_ignoring_case(value, [str(o.get("label", "")) for o in options]) is not None


def option_label(definition: Mapping[str, Any], option_id: str) -> str | None:
    """The label of a select option; Paperless holds its ID on the document."""
    options: list[dict[str, Any]] = definition["extra_data"].get("select_options") or []
    return next((str(o.get("label", "")) for o in options if str(o.get("id")) == option_id), None)


def holds(definition: Mapping[str, Any], current: str, value: str) -> bool:
    """Whether the non-empty ``current`` of Paperless is ``value`` (a select field: its label)."""
    if definition["data_type"] == "date":
        day = iso_date(current[:10])
        return day is not None and day == iso_date(value[:10])
    if definition["data_type"] == "select":
        label = option_label(definition, current)
        return label is not None and label.strip().casefold() == value.casefold()
    return current == value


async def written(document_id: int) -> dict[str, str]:
    """``{field: value}`` PIQ wrote to this document."""
    async with AsyncSessionLocal() as db:
        query = select(ContractFieldWriteORM).where(ContractFieldWriteORM.document_id == document_id)
        return {row.field_name: row.value for row in await db.scalars(query)}


def _managed(custom_fields: Mapping[str, Any] | None) -> dict[str, str]:
    """The contract fields that hold a value, under their canonical names."""
    return {
        _MANAGED[name.casefold()]: str(value).strip()
        for name, value in (custom_fields or {}).items()  # an edit may set them all to null
        if name.casefold() in _MANAGED and value not in (None, "")
    }


async def record_approved(
    session: AsyncSession,
    row: SuggestionORM,
    *,
    suggested: Mapping[str, Any] | None,
    sent: Mapping[str, Any],
    source: str,
) -> None:
    """Call once the approval wrote to Paperless (no commit).

    ``row`` carries the applied values, ``sent`` what Paperless was given. A value applied as
    suggested and sent is recorded as PIQ's. One that was changed, added or removed in review is
    a human's: its record goes. One emptied in review keeps its record, which marks the empty
    field as cleared by a human. An applied value that was not sent left Paperless as it was, so
    its record stays. A value sent as null (option missing) has none.
    """
    if not _settings_svc.config.contracts_enabled:
        return
    document_id = row.document_id
    before, after, given = _managed(suggested), _managed(row.custom_fields), _managed(sent)
    skipped = after.keys() - {_MANAGED.get(name.casefold()) for name in sent}
    emptied = {
        _MANAGED.get(name.casefold())
        for name, value in (row.custom_fields or {}).items()
        if value is None or not str(value).strip()
    }
    if not (touched := (before.keys() | after.keys()) - skipped - emptied):
        return
    unchanged = {
        name: after[name]
        for name in before.keys() & given.keys()
        if before[name] == after[name]
        or (name in _OPTION_FIELDS and before[name].casefold() == after[name].casefold())
    }
    await replace_records(session, document_id, touched=touched, values=unchanged, source=source)


async def replace_records(
    session: AsyncSession,
    document_id: int,
    *,
    touched: Collection[str],
    values: Mapping[str, str],
    source: str,
) -> None:
    """Forget the ``touched`` fields of a document, then remember ``values`` as PIQ's (no commit)."""
    await session.execute(delete(ContractFieldWriteORM).where(
        ContractFieldWriteORM.document_id == document_id,
        ContractFieldWriteORM.field_name.in_(touched),
    ))
    for name, value in values.items():
        session.add(ContractFieldWriteORM(
            document_id=document_id,
            field_name=name,
            value=value,
            source=source,
            written_at=datetime.now(UTC),
        ))
