"""Shop order export parsers.

A parser turns one uploaded export file into :class:`OrderItem` rows. Parsers
are pure functions of the file text — no I/O, no database — so they are easy
to test with synthetic fixtures. Register new formats in :data:`PARSERS`.

Money is ``Decimal`` throughout. ``unit_price`` is the price of ONE unit; the
line total is ``unit_price * quantity`` (verified against bank debits for the
AZAD export: line-total interpretation does not reconcile, unit price does).
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation

MAX_FILE_BYTES = 5 * 1024 * 1024  # an order history CSV is ~100 KB/year

_ORDER_ID_PARTS = re.compile(r"([A-Z0-9]{3})[-.](\d{7})[-.](\d{7})", re.IGNORECASE)


def normalize_order_id(raw: str) -> str:
    """``305.1234567.1234567`` / ``305-1234567-1234567`` → ``305-1234567-1234567``.

    Unknown shapes are returned stripped and upper-cased, unchanged otherwise.
    """
    s = (raw or "").strip()
    m = _ORDER_ID_PARTS.fullmatch(s)
    if m:
        return "-".join(m.groups()).upper()
    return s.upper()


def parse_money(raw: str) -> Decimal | None:
    """Parse '€26.99', '26,99 €', '€1,234.56', '1.234,56', '0' → Decimal. None if unparseable."""
    s = re.sub(r"[^\d,.\-]", "", raw or "")
    if not s or s in {"-", ".", ","}:
        return None
    if "," in s and "." in s:
        # the right-most separator is the decimal separator
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        head, _, tail = s.rpartition(",")
        s = f"{head.replace(',', '')}.{tail}" if len(tail) in (1, 2) else s.replace(",", "")
    try:
        return Decimal(s).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


@dataclass(frozen=True)
class OrderItem:
    order_id: str          # normalised
    order_date: date
    title: str
    quantity: int
    unit_price: Decimal
    asin: str = ""
    shop_category: str = ""  # e.g. "Computer & Accessories›Networking Devices"

    @property
    def line_total(self) -> Decimal:
        return self.unit_price * self.quantity


@dataclass
class ParseResult:
    items: list[OrderItem] = field(default_factory=list)
    skipped: list[tuple[int, str]] = field(default_factory=list)  # (line number, reason)


class ParseError(ValueError):
    """The file is not in the expected format at all (wrong parser / wrong file)."""


# ---------------------------------------------------------------------------
# AZAD — "Amazon Order History Reporter" browser extension, items export
# ---------------------------------------------------------------------------

_AZAD_REQUIRED = {"order id", "order date", "quantity", "description", "price"}


def parse_azad_items_csv(text: str) -> ParseResult:
    """Items CSV of the *Amazon Order History Reporter* extension.

    Columns: order id, order url, order date, quantity, description, item url,
    price, subscribe & save, ASIN, category. Handles a UTF-8 BOM, the trailing
    spreadsheet summary row (``=SUBTOTAL(…)``), zero-price items and a missing
    category.
    """
    text = text.lstrip("﻿")
    reader = csv.DictReader(io.StringIO(text))
    header = {(h or "").strip().lower() for h in (reader.fieldnames or [])}
    missing = _AZAD_REQUIRED - header
    if missing:
        raise ParseError(f"Not an Amazon Order History Reporter items export (missing columns: {', '.join(sorted(missing))}).")

    res = ParseResult()
    for lineno, raw in enumerate(reader, start=2):
        # k is None for surplus fields (row longer than the header) → ignore them
        row = {k.strip().lower(): (v or "").strip() for k, v in raw.items() if isinstance(k, str) and isinstance(v, str | None)}
        oid = row.get("order id", "")
        if oid.startswith("="):  # spreadsheet formula summary row
            continue
        if not oid:
            res.skipped.append((lineno, "missing order id"))
            continue
        try:
            d = date.fromisoformat(row.get("order date", "")[:10])
        except ValueError:
            res.skipped.append((lineno, "invalid order date"))
            continue
        price = parse_money(row.get("price", ""))
        if price is None:
            res.skipped.append((lineno, "invalid price"))
            continue
        try:
            qty = max(1, int(row.get("quantity") or "1"))
        except ValueError:
            res.skipped.append((lineno, "invalid quantity"))
            continue
        title = row.get("description", "")
        if not title:
            res.skipped.append((lineno, "missing description"))
            continue
        res.items.append(OrderItem(
            order_id=normalize_order_id(oid),
            order_date=d,
            title=title[:1000],
            quantity=qty,
            unit_price=price,
            asin=row.get("asin", "")[:20],
            shop_category=row.get("category", "")[:500],
        ))
    return res


# parser key → (shop, human label, function)
PARSERS: dict[str, tuple[str, str, Callable[[str], ParseResult]]] = {
    "azad_items_csv": ("amazon", "Amazon – Order History Reporter (items CSV)", parse_azad_items_csv),
}
