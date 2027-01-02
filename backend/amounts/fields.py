"""Which custom fields hold the amount: chosen in the settings or detected by name (D-77)."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from backend.amounts.values import Reading, Unread, read_value
from backend.name_matching import normalise_name

# The field types that can be chosen.
TYPES = ("monetary", "float", "integer", "string")

State = Literal["configured", "detected", "ambiguous", "none"]


def _words(name: str) -> list[str]:
    return re.findall(r"[^\W_]+", normalise_name(name))


def _vocabulary(words: str) -> frozenset[str]:
    return frozenset(_words(words))


_TOTAL = _vocabulary(
    "amount total gross sum "
    "betrag gesamtbetrag rechnungsbetrag endbetrag zahlbetrag bruttobetrag "
    "summe gesamtsumme rechnungssumme bruttosumme gesamt brutto "
    "montant somme ttc "
    "importe monto suma bruto "
    "importo totale somma lordo "
    "金額 合計 総額 総計 合計金額 合計額 請求金額 請求額 ご請求金額 支払金額 支払額 お支払金額 税込金額 税込合計"
)
# Words that may stand next to a total without changing what it means.
_QUALIFIERS = _vocabulary(
    "invoice bill receipt payment order document grand final due paid to pay of the in "
    "rechnung der des zu zahlen "
    "de la le du l facture à payer payé "
    "del factura pagar "
    "di della dello da fattura pagare "
    "eur usd gbp chf jpy"
)
# "Total incl. VAT" is a total, not the tax.
_INCLUDING = _vocabulary(
    "incl inkl including included inklusive ttc incluse inclus compris comprise "
    "incluido incluida incluso inclusa compreso compresa 税込"
)
_TAX = _vocabulary(
    "tax taxes vat gst mwst ust steuer mehrwertsteuer umsatzsteuer tva taxe iva impuesto imposta tassa 税 消費税 税額"
)
_PART = _vocabulary(
    "net netto neto ht hors nettobetrag nettosumme steuerbetrag mwstbetrag base imponible imponibile "
    "sub subtotal sous zwischen zwischensumme zwischenbetrag teil teilbetrag "
    "discount rabatt rabattbetrag skonto remise descuento sconto "
    "deposit anzahlung kaution pfand acompte caution anticipo fianza deposito acconto cauzione "
    "fee fees gebühr gebuehr gebühren mahngebühr frais comisión commissione "
    "shipping versand versandkosten porto tip trinkgeld "
    "税抜 税抜金額 小計 割引 値引き 手数料 保証金 敷金 手付金 送料"
)


def _is_part(words: set[str]) -> bool:
    """The name means a part of an amount (tax, net, discount, fee …)."""
    return bool(words & _PART) or bool(words & _TAX and not (words & _INCLUDING and words & _TOTAL))


def _means_total(name: str) -> bool:
    """Every word is known, so that "Gross weight" or "Total pages" are not taken for amounts."""
    words = set(_words(name))
    known = _TOTAL | _QUALIFIERS | _INCLUDING
    if words & _INCLUDING:
        known |= _TAX
    return bool(words & _TOTAL) and words <= known and not _is_part(words)


@dataclass(frozen=True)
class AmountField:
    id: int
    name: str
    data_type: str
    default_currency: str | None = None


@dataclass(frozen=True)
class AmountFields:
    """The fields in use, in order of priority."""

    state: State
    fields: tuple[AmountField, ...] = ()
    missing_ids: tuple[int, ...] = ()


def select_fields(definitions: Sequence[Mapping[str, Any]], chosen_ids: Sequence[int]) -> AmountFields:
    """The chosen fields, or without a choice the detected ones. Detection never guesses.

    ``definitions`` are those of ``PaperlessNGXClient.list_custom_field_definitions``.
    """
    known = {
        d["id"]: AmountField(d["id"], d["name"], d["data_type"], d["extra_data"].get("default_currency") or None)
        for d in sorted(definitions, key=lambda d: d["id"])
    }
    if chosen_ids:
        present = tuple(known[i] for i in chosen_ids if i in known)
        missing = tuple(i for i in chosen_ids if i not in known)
        return AmountFields("configured" if present else "none", present, missing)

    named = [f for f in known.values() if f.data_type in TYPES and _means_total(f.name)]
    if named:
        # Monetary fields first; the sort keeps the ID order within both groups.
        return AmountFields("detected", tuple(sorted(named, key=lambda f: f.data_type != "monetary")))
    monetary = tuple(
        f for f in known.values() if f.data_type == "monetary" and not _is_part(set(_words(f.name)))
    )
    if len(monetary) == 1:
        return AmountFields("detected", monetary)
    return AmountFields("ambiguous" if monetary else "none")


def document_amount(custom_fields: Sequence[Mapping[str, Any]], fields: Sequence[AmountField]) -> Reading:
    """The one amount of a document, from its ``custom_fields`` as Paperless returns them.

    The first filled field decides, also if it is unreadable. Two fields are never added.
    """
    values = {entry.get("field"): entry.get("value") for entry in custom_fields}
    for field in fields:
        reading = read_value(values.get(field.id), field.data_type, field.default_currency)
        if reading is not Unread.EMPTY:
            return reading
    return Unread.EMPTY
