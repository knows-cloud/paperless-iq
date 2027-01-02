"""Read an amount from a custom field value, and add amounts up. ``Decimal`` only (D-77)."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum

# Larger values are no amounts of a document, and sums of them would lose cents.
_LIMIT = Decimal("1e15")
_MAX_CHARS = 64
_SYMBOL_CURRENCIES = {"€": "EUR", "£": "GBP"}

# \u2019 is the typographic apostrophe, \u2212 the minus sign.
_CURRENCY = r"[A-Z]{3}|[A-Z]{0,3}[^\w\s.,'\u2019+\-\u2212()]|円"
_TEXT = re.compile(
    rf"(?P<sign1>[+\-\u2212])?\s*(?P<pre>{_CURRENCY})?\s*(?P<sign2>[+\-\u2212])?\s*"
    rf"(?P<number>[0-9](?:[0-9.,'\u2019\s]*[0-9])?)\s*(?P<post>{_CURRENCY})?"
)
_PLAIN = re.compile(r"([0-9]+)(?:[.,]([0-9]+))?")
# Thousands groups with one separator throughout, then perhaps a decimal part.
_GROUPED = re.compile(r"([1-9][0-9]{0,2}(?:([.,'\u2019\s])[0-9]{3})(?:\2[0-9]{3})*)(?:([.,])([0-9]+))?")
_MONETARY = re.compile(r"([A-Z]{3})?(-?[0-9]+(?:\.[0-9]+)?)")


@dataclass(frozen=True)
class Amount:
    value: Decimal
    currency: str | None  # None: unknown


class Unread(Enum):
    EMPTY = "empty"
    UNREADABLE = "unreadable"


type Reading = Amount | Unread


def _amount(value: Decimal, currency: str | None) -> Reading:
    if not value.is_finite() or abs(value) >= _LIMIT:
        return Unread.UNREADABLE
    return Amount(value, currency)


def _number(text: str) -> Decimal | None:
    """The unsigned number in ``text``, or None if it is none or can be read in two ways."""
    if grouped := _GROUPED.fullmatch(text):
        whole, separator, point, fraction = grouped.groups()
        # "1.234" is a thousand or a little more than one.
        if point == separator or (point is None and separator in ".," and whole.count(separator) == 1):
            return None
        whole = re.sub(r"[^0-9]", "", whole)
    elif plain := _PLAIN.fullmatch(text):
        whole, fraction = plain.groups()
    else:
        return None
    return Decimal(f"{whole}.{fraction or ''}")


def _from_text(text: str) -> Reading:
    """Common notations such as ``1.234,56 €``, ``1,234.56``, ``EUR 12,50`` or ``-5,00``."""
    match = _TEXT.fullmatch(text)
    if not match or (match["pre"] and match["post"]) or (match["sign1"] and match["sign2"]):
        return Unread.UNREADABLE
    currency = match["pre"] or match["post"]
    if currency and not re.fullmatch("[A-Z]{3}", currency):
        symbol = currency[-1]
        if symbol != "円" and unicodedata.category(symbol) != "Sc":
            return Unread.UNREADABLE
        currency = _SYMBOL_CURRENCIES.get(currency)
    number = _number(match["number"])
    if number is None:
        return Unread.UNREADABLE
    sign = match["sign1"] or match["sign2"]
    return _amount(-number if sign in ("-", "\u2212") else number, currency)


def _from_monetary(text: str, default_currency: str | None) -> Reading:
    """The Paperless format, ``EUR123.45`` or ``123.45``."""
    match = _MONETARY.fullmatch(text)
    if not match:
        return Unread.UNREADABLE
    return _amount(Decimal(match[2]), match[1] or default_currency or None)


def read_value(value: object, data_type: str, default_currency: str | None = None) -> Reading:
    """The amount in the value of a custom field of ``data_type``."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return Unread.EMPTY
    if data_type in ("float", "integer"):
        if isinstance(value, bool) or not isinstance(value, int | float):
            return Unread.UNREADABLE
        return _amount(Decimal(str(value)), None)
    if not isinstance(value, str) or len(value) > _MAX_CHARS:
        return Unread.UNREADABLE
    text = value.strip()
    return _from_monetary(text, default_currency) if data_type == "monetary" else _from_text(text)


def sum_by_currency(amounts: Iterable[Amount]) -> dict[str | None, Decimal]:
    """One sum per currency; amounts of unknown currency (None) are a group of their own."""
    sums: dict[str | None, Decimal] = {}
    for amount in amounts:
        sums[amount.currency] = sums.get(amount.currency, Decimal(0)) + amount.value
    return sums
