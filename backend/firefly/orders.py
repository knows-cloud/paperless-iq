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
    """The file is not in the expected format at all (wrong parser / wrong file).

    ``code`` + ``params`` let the UI show a translated message; ``columns`` lists
    the file's header so the UI can offer a column mapping.
    """

    def __init__(self, message: str, code: str = "format", params: dict | None = None,
                 columns: list[str] | None = None, missing: list[str] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.params = params or {}
        self.columns = columns or []
        self.missing = missing or []


# ---------------------------------------------------------------------------
# AZAD — "Amazon Order History Reporter" browser extension, items export
# ---------------------------------------------------------------------------

# Field → header names seen in the wild (lower-case, first match wins). Newer
# extension versions and localised spreadsheets use different names; anything
# else can be mapped by hand (``column_map``).
COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "order_id": ("order id", "order number", "bestellnummer", "order"),
    "order_date": ("order date", "bestelldatum", "date", "datum"),
    "quantity": ("quantity", "qty", "menge", "anzahl"),
    "description": ("description", "title", "item", "product", "product name", "beschreibung", "artikel", "titel"),
    "unit_price": ("unit price", "price", "item price", "price per unit", "einzelpreis", "stückpreis", "preis"),
    "total_price": ("total price", "item total", "line total", "total", "gesamtpreis", "summe"),
    "asin": ("asin",),
    "category": ("category", "kategorie"),
}
REQUIRED_FIELDS = ("order_id", "order_date", "quantity", "description")  # + unit_price or total_price
FIELDS = tuple(COLUMN_ALIASES)


def detect_columns(header: list[str], column_map: dict[str, str] | None = None) -> dict[str, str]:
    """Field → actual header name. ``column_map`` (field → header) wins over detection."""
    lower = {h.strip().lower(): h for h in header if h and h.strip()}
    out: dict[str, str] = {}
    for f, col in (column_map or {}).items():
        if f in COLUMN_ALIASES and col in header:
            out[f] = col
    used = set(out.values())
    for f, names in COLUMN_ALIASES.items():
        if f in out:
            continue
        for n in names:
            if n in lower and lower[n] not in used:
                out[f] = lower[n]
                used.add(lower[n])
                break
    return out


def _sniff_delimiter(text: str) -> str:
    first = text.split("\n", 1)[0]
    return ";" if first.count(";") > first.count(",") else ","


def parse_azad_items_csv(text: str, column_map: dict[str, str] | None = None) -> ParseResult:
    """Items CSV of the *Amazon Order History Reporter* extension (or a similar items list).

    Columns are detected by name (several spellings, see :data:`COLUMN_ALIASES`)
    or given via ``column_map``. A unit price is preferred; with only a total
    price the unit price is total ÷ quantity. Handles a UTF-8 BOM, ``;`` or ``,``
    separators, the trailing spreadsheet summary row (``=SUBTOTAL(…)``),
    zero-price items and a missing category.
    """
    text = text.lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(text), delimiter=_sniff_delimiter(text))
    header = [h for h in (reader.fieldnames or []) if isinstance(h, str)]
    cols = detect_columns(header, column_map)
    missing = [f for f in REQUIRED_FIELDS if f not in cols]
    if "unit_price" not in cols and "total_price" not in cols:
        missing.append("unit_price")
    if missing:
        raise ParseError(
            f"Could not find the columns for: {', '.join(missing)}. Map them to columns of the file.",
            code="columns_missing", params={"fields": ", ".join(missing)}, columns=header, missing=missing,
        )

    def get(row: dict, f: str) -> str:
        c = cols.get(f)
        return str(row.get(c) or "").strip() if c else ""

    res = ParseResult()
    for lineno, row in enumerate(reader, start=2):
        oid = get(row, "order_id")
        if oid.startswith("="):  # spreadsheet formula summary row
            continue
        if not oid:
            res.skipped.append((lineno, "missing order id"))
            continue
        try:
            d = date.fromisoformat(get(row, "order_date")[:10])
        except ValueError:
            res.skipped.append((lineno, "invalid order date"))
            continue
        try:
            qty = max(1, int(get(row, "quantity") or "1"))
        except ValueError:
            res.skipped.append((lineno, "invalid quantity"))
            continue
        price = parse_money(get(row, "unit_price")) if "unit_price" in cols else None
        if price is None and "total_price" in cols:
            total = parse_money(get(row, "total_price"))
            price = (total / qty).quantize(Decimal("0.01")) if total is not None else None
        if price is None:
            res.skipped.append((lineno, "invalid price"))
            continue
        title = get(row, "description")
        if not title:
            res.skipped.append((lineno, "missing description"))
            continue
        res.items.append(OrderItem(
            order_id=normalize_order_id(oid),
            order_date=d,
            title=title[:1000],
            quantity=qty,
            unit_price=price,
            asin=get(row, "asin")[:20],
            shop_category=get(row, "category")[:500],
        ))
    return res


# parser key → (shop, human label, function)
PARSERS: dict[str, tuple[str, str, Callable[..., ParseResult]]] = {
    "azad_items_csv": ("amazon", "Amazon – Order History Reporter (items CSV)", parse_azad_items_csv),
}
