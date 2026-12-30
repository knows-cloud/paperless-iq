"""Which contract values PIQ may overwrite: only the ones it wrote itself (D-69).

``contract_field_writes`` keeps, per document and field, the value PIQ wrote last. Whoever is
about to write a contract field asks ``may_write`` with the value Paperless holds right now.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts import fields
from backend.database import AsyncSessionLocal
from backend.models import iso_date
from backend.orm_models import ContractFieldWriteORM
from backend.settings_service import _settings_svc  # pyright: ignore[reportPrivateUsage]  # package-internal

_MANAGED = {name.casefold(): name for name in fields.FIELDS}
# Option labels: Paperless may spell them "Aktiv" where PIQ says "aktiv".
_OPTION_FIELDS = {fields.NOTICE_PERIOD, fields.RENEWAL, fields.STATUS}


def may_write(definition: Mapping[str, Any], current: str, recorded: str | None) -> bool:
    """``current`` is the value in Paperless ("" if empty), ``recorded`` what PIQ wrote last.

    An empty field is free unless PIQ wrote it before: then a human cleared it. A filled one
    is PIQ's only while it still holds what PIQ wrote.
    """
    if not current:
        return recorded is None
    if recorded is None:
        return False
    if definition["data_type"] == "date":
        day = iso_date(current[:10])
        return day is not None and day == iso_date(recorded[:10])
    if definition["data_type"] == "select":
        # Paperless holds the option ID, the record the label.
        options: list[dict[str, Any]] = definition["extra_data"].get("select_options") or []
        label = next((str(o.get("label", "")) for o in options if str(o.get("id")) == current), None)
        return label is not None and label.strip().casefold() == recorded.casefold()
    return current == recorded


async def written(document_id: int) -> dict[str, str]:
    """``{field: value}`` PIQ wrote to this document."""
    async with AsyncSessionLocal() as db:
        query = select(ContractFieldWriteORM).where(ContractFieldWriteORM.document_id == document_id)
        return {row.field_name: row.value for row in await db.scalars(query)}


def _managed(custom_fields: Mapping[str, Any]) -> dict[str, str]:
    """The contract fields that hold a value, under their canonical names."""
    return {
        _MANAGED[name.casefold()]: str(value).strip()
        for name, value in custom_fields.items()
        if name.casefold() in _MANAGED and value not in (None, "")
    }


async def record_approved(
    session: AsyncSession,
    document_id: int,
    *,
    suggested: Mapping[str, Any],
    applied: Mapping[str, Any],
    source: str,
) -> None:
    """Call once Paperless took ``applied`` (no commit).

    A value applied as suggested is recorded as PIQ's. One that was edited, added or removed
    in review is a human's: its record goes.
    """
    if not _settings_svc.config.contracts_enabled:
        return
    before, after = _managed(suggested), _managed(applied)
    if not (touched := before.keys() | after.keys()):
        return
    await session.execute(delete(ContractFieldWriteORM).where(
        ContractFieldWriteORM.document_id == document_id,
        ContractFieldWriteORM.field_name.in_(touched),
    ))
    for name in before.keys() & after.keys():
        old, new = before[name], after[name]
        if old == new or (name in _OPTION_FIELDS and old.casefold() == new.casefold()):
            session.add(ContractFieldWriteORM(
                document_id=document_id,
                field_name=name,
                value=new,
                source=source,
                written_at=datetime.now(UTC),
            ))
