"""The ``contract_documents`` table: what was read from each contract-like document."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import UTC, datetime

from sqlalchemy import delete as sql_delete
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from backend.contracts.extraction import EXTRACTION_VERSION
from backend.contracts.selection import ContractDocument
from backend.contracts.terms import Term
from backend.database import AsyncSessionLocal
from backend.orm_models import ContractDocumentORM


async def save(document: ContractDocument, *, text_hash: str) -> None:
    """Insert or replace the row of one document."""
    row = ContractDocumentORM(
        document_id=document.document_id,
        correspondent_id=document.correspondent_id,
        contract_number=document.number,
        document_date=document.document_date,
        extraction_json=json.dumps(
            {name: asdict(term) for name, term in document.terms.items()}, ensure_ascii=False
        ),
        cancellation=document.cancellation,
        text_hash=text_hash,
        extraction_version=EXTRACTION_VERSION,
        updated_at=datetime.now(UTC),
    )
    try:
        await _merge(row)
    except IntegrityError:
        await _merge(row)  # inserted in parallel since merge() looked: now it updates


async def _merge(row: ContractDocumentORM) -> None:
    async with AsyncSessionLocal() as db:
        await db.merge(row)
        await db.commit()


async def stored(document_id: int, *, text_hash: str) -> ContractDocument | None:
    """The saved result, unless the text or the extraction changed since."""
    async with AsyncSessionLocal() as db:
        row = await db.get(ContractDocumentORM, document_id)
    if row is None or row.text_hash != text_hash or row.extraction_version != EXTRACTION_VERSION:
        return None
    return ContractDocument(
        document_id=row.document_id,
        correspondent_id=row.correspondent_id,
        number=row.contract_number,
        document_date=row.document_date,
        terms={name: Term(**term) for name, term in json.loads(row.extraction_json).items()},
        cancellation=row.cancellation,
    )


async def content_hashes() -> dict[int, str | None]:
    """``id → text hash`` of every saved document; None if an older extraction read it."""
    row = ContractDocumentORM
    async with AsyncSessionLocal() as db:
        rows = await db.execute(select(row.document_id, row.text_hash, row.extraction_version))
        return {
            document_id: digest if version == EXTRACTION_VERSION else None
            for document_id, digest, version in rows
        }


async def delete(document_id: int) -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(sql_delete(ContractDocumentORM).where(ContractDocumentORM.document_id == document_id))
        await db.commit()


async def ids_with_number(number: str) -> list[int]:
    """Documents saved with this normalised contract number, of any correspondent."""
    async with AsyncSessionLocal() as db:
        query = select(ContractDocumentORM.document_id).where(ContractDocumentORM.contract_number == number)
        return list(await db.scalars(query))
