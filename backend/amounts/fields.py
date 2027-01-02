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
    "incl inkl including included inklusive ttc incluse incluses inclus compris comprise "
    "incluido incluida incluidos incluidas incluso inclusa inclusi compreso compresa 税込"
)
# Only these may stand before the tax: "incl. VAT" is a total, "included VAT" is the tax.
_BEFORE_TAX = _vocabulary("incl inkl including inklusive")
_TAX = _vocabulary(
    "tax taxes vat gst mwst ust steuer mehrwertsteuer umsatzsteuer tva taxe impot impots iva "
    "impuesto impuestos imposta imposte tassa tasse 税 消費税 税額 税金"
)
_PART = _vocabulary(
    "net neto ht hors taxable base imponible imponibile 内税 外税 "
    "sub subtotal subtotals sous zwischen zwischensumme zwischensummen zwischenbetrag teil teilbetrag "
    "teilsumme teilzahlung "
    "discount discounts remise remises descuento descuentos sconto sconti "
    "deposit deposits depósitos depositi pfand pfandbetrag acompte acomptes caution anticipo anticipi "
    "fianza fianzas deposito acconto cauzione cauzioni "
    "fee fees frais comisión comisiones commissione commissioni "
    "shipping envío spedizione porto portokosten tip tips trinkgeld "
    "保証金 敷金 手付金"
)
# Also found inside a word ("Versandgebühr", "消費税額"), to exclude a field only.
_TAX_STEMS = _vocabulary("steuer mwst 消費税 税額")
_PART_STEMS = _vocabulary(
    "netto gebühr gebuehr rabatt kaution anzahlung skonto versand "
    "源泉 税抜 税別 小計 手数料 割引 値引 送料"
)
# A left out name with one of these can still be the total ("Total incl. 20% VAT", "Total with tax").
_MAY_BE_TOTAL = _INCLUDING | _vocabulary(
    "with after plus mit nach einschl einschließlich enthalten avec après comprises con comprensivo"
)
_MAY_BE_TOTAL_STEMS = ("込", "内税", "外税")


def _may_be_total(name: str) -> bool:
    return not _MAY_BE_TOTAL.isdisjoint(_words(name)) or any(stem in name for stem in _MAY_BE_TOTAL_STEMS)


def _is_part(words: Sequence[str]) -> bool:
    """The name means a part of an amount (tax, net, discount, fee …).

    A tax word is allowed in "total incl. <tax>" and "<total> <tax> included" only.
    """
    for i, word in enumerate(words):
        if word in _PART or any(stem in word for stem in _PART_STEMS):
            return True
        if word in _TAX or any(stem in word for stem in _TAX_STEMS):
            before = words[i - 1] if i else ""
            after = words[i + 1] if i + 1 < len(words) else ""
            if before in _BEFORE_TAX:
                if not _TOTAL.intersection(words[: i - 1]):
                    return True
            elif before not in _TOTAL or after not in _INCLUDING - _BEFORE_TAX:
                return True
    return False


def _means_total(name: str) -> bool:
    """Every word is known, so that "Gross weight" or "Total pages" are not taken for amounts."""
    words = _words(name)
    known = _TOTAL | _QUALIFIERS | _INCLUDING | _TAX
    return not _TOTAL.isdisjoint(words) and known.issuperset(words) and not _is_part(words)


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
    monetary = [f for f in known.values() if f.data_type == "monetary"]
    candidates = tuple(f for f in monetary if not _is_part(_words(f.name)))
    # If a left out field may be the real total, taking the other one would be a guess.
    if len(candidates) == 1 and not any(_may_be_total(f.name) for f in monetary if f not in candidates):
        return AmountFields("detected", candidates)
    return AmountFields("ambiguous" if candidates else "none")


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
