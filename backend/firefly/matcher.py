"""Find Firefly transactions that belong to shop orders.

Pure functions over Firefly's JSON:API shapes; fetching happens in the caller.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from backend.firefly.orders import normalize_order_id

CENT = Decimal("0.01")


@dataclass(frozen=True)
class BankTx:
    """The parts of a Firefly transaction group that matching needs."""

    group_id: int
    journal_id: int
    tx_type: str          # withdrawal | deposit
    date: date            # local date in the configured timezone
    amount: Decimal       # positive
    currency: str
    description: str
    counterparty: str     # destination for withdrawals, source for deposits
    order_ids: tuple[str, ...]
    split_count: int
    tags: tuple[str, ...]


def find_order_ids(text: str, pattern: re.Pattern[str]) -> list[str]:
    """All distinct order numbers in ``text``, normalised, in order of appearance."""
    seen: dict[str, None] = {}
    for m in pattern.finditer(text or ""):
        seen.setdefault(normalize_order_id(m.group(0)), None)
    return list(seen)


def local_date(raw: str, tz: ZoneInfo) -> date | None:
    """Firefly ISO datetime (with offset) → calendar date in ``tz``.

    Bank imports often sit at 22:00/23:00 UTC of the previous day, so the UTC
    date is wrong for matching and for display.
    """
    try:
        dt = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    return dt.astimezone(tz).date() if dt.tzinfo else dt.date()


def parse_group(group: dict[str, Any], pattern: re.Pattern[str], tz: ZoneInfo) -> BankTx | None:
    """Return a :class:`BankTx` if the group mentions at least one order number."""
    attrs = group.get("attributes") or {}
    splits = attrs.get("transactions") or []
    if not splits:
        return None
    ids: dict[str, None] = {}
    tags: dict[str, None] = {}
    for s in splits:
        text = f"{s.get('description') or ''}\n{s.get('notes') or ''}"
        for oid in find_order_ids(text, pattern):
            ids.setdefault(oid, None)
        for t in s.get("tags") or []:
            tags.setdefault(str(t), None)
    if not ids:
        return None
    first = splits[0]
    tx_type = str(first.get("type") or "")
    try:
        amount = sum((abs(Decimal(str(s.get("amount") or "0"))) for s in splits), Decimal(0)).quantize(CENT)
        group_id = int(group.get("id"))  # pyright: ignore[reportArgumentType]  # None raises, caught
        journal_id = int(first.get("transaction_journal_id"))  # pyright: ignore[reportArgumentType]  # None raises, caught
    except (InvalidOperation, TypeError, ValueError):
        return None
    d = local_date(str(first.get("date") or ""), tz)
    if d is None:
        return None
    counterparty = first.get("destination_name") if tx_type == "withdrawal" else first.get("source_name")
    return BankTx(
        group_id=group_id, journal_id=journal_id, tx_type=tx_type, date=d, amount=amount,
        currency=str(first.get("currency_code") or ""),
        description=str(attrs.get("group_title") or first.get("description") or ""),
        counterparty=str(counterparty or ""),
        order_ids=tuple(ids), split_count=len(splits), tags=tuple(tags),
    )


def components(debits: list[BankTx]) -> list[tuple[list[str], list[BankTx]]]:
    """Group orders and debits that reference each other (union-find).

    Usually one order ↔ one debit; split shipments give one order ↔ several
    debits, and a debit naming two orders joins them.
    """
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for tx in debits:
        root = find(tx.order_ids[0])
        for oid in tx.order_ids[1:]:
            parent[find(oid)] = root

    groups: dict[str, tuple[list[str], list[BankTx]]] = {}
    for tx in debits:
        orders, txs = groups.setdefault(find(tx.order_ids[0]), ([], []))
        txs.append(tx)
        for oid in tx.order_ids:
            if oid not in orders:
                orders.append(oid)
    for orders, txs in groups.values():
        orders.sort()
        txs.sort(key=lambda t: (t.date, t.group_id))
    return list(groups.values())
