"""Database side of the Firefly III module: shop profiles, uploads, order items.

All functions take an ``AsyncSession`` (D-05) and do not commit unless stated;
route handlers commit via ``get_session``'s request scope.
"""

from __future__ import annotations

import hashlib
from collections import Counter, defaultdict
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.firefly.orders import MAX_FILE_BYTES, PARSERS, OrderItem, ParseError
from backend.orm_models import (
    FireflyOrderItemORM,
    FireflyShopProfileORM,
    FireflyUploadORM,
)


class OrderImportError(ValueError):
    """User-facing import problem (wrong file, unknown profile, too large…).

    ``code``/``params`` let the UI translate the message; ``columns``/``missing``
    are set when the file needs a column mapping.
    """

    def __init__(self, message: str, code: str = "generic", params: dict | None = None,
                 columns: list[str] | None = None, missing: list[str] | None = None) -> None:
        super().__init__(message)
        self.code, self.params = code, params or {}
        self.columns, self.missing = columns or [], missing or []

    def detail(self) -> dict[str, Any]:
        d: dict[str, Any] = {"code": self.code, "message": str(self), "params": self.params}
        if self.columns:
            d["columns"], d["missing"] = self.columns, self.missing
        return d


def _item_keys(items: list[OrderItem]) -> list[str]:
    """Stable per-order dedup keys; repeated identical lines get an occurrence index."""
    seen: Counter[tuple[str, str]] = Counter()
    keys = []
    for it in items:
        base = f"{it.asin}|{it.title}|{it.unit_price}|{it.quantity}"
        seen[(it.order_id, base)] += 1
        raw = f"{base}|{seen[(it.order_id, base)]}"
        keys.append(hashlib.sha256(raw.encode()).hexdigest()[:40])
    return keys


async def list_profiles(session: AsyncSession) -> list[dict[str, Any]]:
    profiles = (await session.execute(select(FireflyShopProfileORM).order_by(FireflyShopProfileORM.name))).scalars().all()
    counts = dict((await session.execute(
        select(FireflyOrderItemORM.profile_id, func.count()).group_by(FireflyOrderItemORM.profile_id)
    )).all())
    orders = dict((await session.execute(
        select(FireflyOrderItemORM.profile_id, func.count(func.distinct(FireflyOrderItemORM.order_id)))
        .group_by(FireflyOrderItemORM.profile_id)
    )).all())
    return [{
        "id": p.id, "name": p.name, "shop": p.shop, "parser": p.parser,
        "items": int(counts.get(p.id, 0)), "orders": int(orders.get(p.id, 0)),
    } for p in profiles]


async def create_profile(session: AsyncSession, name: str, parser: str) -> FireflyShopProfileORM:
    name = (name or "").strip()
    if not name or len(name) > 100:
        raise OrderImportError("Profile name must be 1–100 characters.", "profile_name")
    if parser not in PARSERS:
        raise OrderImportError(f"Unknown export format: {parser}", "unknown_format", {"format": parser})
    exists = (await session.execute(select(FireflyShopProfileORM).where(FireflyShopProfileORM.name == name))).scalar_one_or_none()
    if exists:
        raise OrderImportError("A profile with this name already exists.", "profile_exists")
    p = FireflyShopProfileORM(name=name, shop=PARSERS[parser][0], parser=parser)
    session.add(p)
    await session.flush()
    return p


async def delete_profile(session: AsyncSession, profile_id: int) -> None:
    # SQLite does not enforce ON DELETE CASCADE without PRAGMA foreign_keys → delete explicitly.
    await session.execute(delete(FireflyOrderItemORM).where(FireflyOrderItemORM.profile_id == profile_id))
    await session.execute(delete(FireflyUploadORM).where(FireflyUploadORM.profile_id == profile_id))
    await session.execute(delete(FireflyShopProfileORM).where(FireflyShopProfileORM.id == profile_id))


async def import_file(
    session: AsyncSession, profile_id: int, filename: str, content: str, username: str = "",
    column_map: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Parse one export file and store its new items. Returns the upload summary."""
    profile = await session.get(FireflyShopProfileORM, profile_id)
    if profile is None:
        raise OrderImportError("Unknown profile.", "unknown_profile")
    raw = content.encode("utf-8")
    if len(raw) > MAX_FILE_BYTES:
        raise OrderImportError(f"File is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB.", "too_large",
                               {"mb": MAX_FILE_BYTES // (1024 * 1024)})
    sha = hashlib.sha256(raw).hexdigest()
    dup = (await session.execute(select(FireflyUploadORM).where(
        FireflyUploadORM.profile_id == profile_id, FireflyUploadORM.sha256 == sha,
    ))).scalar_one_or_none()
    if dup is not None:
        return {**upload_dict(dup), "already_uploaded": True, "skipped": []}

    try:
        parsed = PARSERS[profile.parser][2](content, column_map)
    except ParseError as exc:
        raise OrderImportError(str(exc), exc.code, exc.params, exc.columns, exc.missing) from exc
    if not parsed.items:
        raise OrderImportError("The file contains no order items.", "no_items")

    keys = _item_keys(parsed.items)
    order_ids = {it.order_id for it in parsed.items}
    existing = set((await session.execute(
        select(FireflyOrderItemORM.order_id, FireflyOrderItemORM.item_key).where(
            FireflyOrderItemORM.profile_id == profile_id, FireflyOrderItemORM.order_id.in_(order_ids),
        )
    )).all())

    upload = FireflyUploadORM(
        profile_id=profile_id, filename=(filename or "")[:255], sha256=sha,
        rows_parsed=len(parsed.items), rows_skipped=len(parsed.skipped),
        date_from=min(it.order_date for it in parsed.items),
        date_to=max(it.order_date for it in parsed.items),
        created_by=username or "",
    )
    session.add(upload)
    await session.flush()

    new = dup_count = 0
    for it, key in zip(parsed.items, keys, strict=True):
        if (it.order_id, key) in existing:
            dup_count += 1
            continue
        session.add(FireflyOrderItemORM(
            profile_id=profile_id, upload_id=upload.id, order_id=it.order_id, order_date=it.order_date,
            item_key=key, asin=it.asin, title=it.title, shop_category=it.shop_category,
            quantity=it.quantity, unit_price=str(it.unit_price),
        ))
        new += 1
    upload.items_new, upload.items_duplicate = new, dup_count
    await session.flush()
    return {
        **upload_dict(upload), "already_uploaded": False,
        "orders": len(order_ids),
        "skipped": [{"line": n, "reason": r} for n, r in parsed.skipped[:50]],
    }


def upload_dict(u: FireflyUploadORM) -> dict[str, Any]:
    return {
        "id": u.id, "profile_id": u.profile_id, "filename": u.filename,
        "rows_parsed": u.rows_parsed, "items_new": u.items_new, "items_duplicate": u.items_duplicate,
        "rows_skipped": u.rows_skipped,
        "date_from": u.date_from.isoformat() if u.date_from else None,
        "date_to": u.date_to.isoformat() if u.date_to else None,
        "created_at": u.created_at.isoformat() if u.created_at else None,
        "created_by": u.created_by,
    }


async def list_uploads(session: AsyncSession) -> list[dict[str, Any]]:
    rows = (await session.execute(select(FireflyUploadORM).order_by(FireflyUploadORM.created_at.desc()))).scalars().all()
    return [upload_dict(u) for u in rows]


async def delete_upload(session: AsyncSession, upload_id: int) -> None:
    await session.execute(delete(FireflyOrderItemORM).where(FireflyOrderItemORM.upload_id == upload_id))
    await session.execute(delete(FireflyUploadORM).where(FireflyUploadORM.id == upload_id))


async def order_summary(session: AsyncSession) -> dict[str, Any]:
    """Orders / items / amount per month and profile, plus category coverage."""
    rows = (await session.execute(select(
        FireflyOrderItemORM.profile_id, FireflyOrderItemORM.order_id, FireflyOrderItemORM.order_date,
        FireflyOrderItemORM.quantity, FireflyOrderItemORM.unit_price, FireflyOrderItemORM.shop_category,
    ))).all()
    months: dict[tuple[str, int], dict[str, Any]] = defaultdict(lambda: {"orders": set(), "items": 0, "total": Decimal(0)})
    with_cat = 0
    for pid, oid, d, qty, price, cat in rows:
        m = months[(d.strftime("%Y-%m"), pid)]
        m["orders"].add(oid)
        m["items"] += 1
        m["total"] += Decimal(price) * qty
        with_cat += bool(cat)
    return {
        "items": len(rows),
        "orders": len({(r[0], r[1]) for r in rows}),
        "items_with_shop_category": with_cat,
        "months": [
            {"month": k[0], "profile_id": k[1], "orders": len(v["orders"]), "items": v["items"], "total": str(v["total"])}
            for k, v in sorted(months.items(), reverse=True)
        ],
    }
