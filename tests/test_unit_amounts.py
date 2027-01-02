"""Amount fields: detection, reading a value, one amount per document, sums (D-77)."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from backend.amounts.fields import AmountField, document_amount, select_fields
from backend.amounts.values import Amount, Unread, read_value, sum_by_currency


def _definitions(*fields: tuple[str, str]) -> list[dict[str, Any]]:
    return [
        {"id": i, "name": name, "data_type": data_type, "extra_data": {}}
        for i, (name, data_type) in enumerate(fields, 1)
    ]


@pytest.mark.parametrize(
    ("fields", "state", "ids"),
    [
        pytest.param([], "none", [], id="no field"),
        pytest.param([("Beleg", "monetary"), ("Notiz", "string")], "detected", [1], id="one monetary"),
        pytest.param([("Limit", "monetary"), ("Total amount", "monetary")], "detected", [2], id="one telling name"),
        pytest.param([("Limit", "monetary"), ("Credit", "monetary")], "ambiguous", [], id="several without"),
        pytest.param([("Betrag", "string")], "detected", [1], id="only a string field"),
        pytest.param([("Amount", "string"), ("Total", "monetary")], "detected", [2, 1], id="monetary first"),
        pytest.param([("Total", "float"), ("Summe", "integer")], "detected", [1, 2], id="number types"),
        pytest.param([("Total", "date"), ("Amount", "boolean")], "none", [], id="other types"),
        pytest.param([("MwSt Betrag", "monetary"), ("Gesamtbetrag", "monetary")], "detected", [2], id="tax"),
        pytest.param([("Steuerbetrag", "monetary")], "none", [], id="only a tax field"),
        pytest.param([("Net amount", "monetary"), ("Discount", "monetary")], "none", [], id="only parts"),
        pytest.param([("Deposit", "monetary"), ("Limit", "monetary")], "detected", [2], id="part not counted"),
        pytest.param([("Total VAT", "string"), ("Total net", "string")], "none", [], id="totals of parts"),
        pytest.param([("Total incl. VAT", "string")], "detected", [1], id="total with tax"),
        pytest.param([("Betrag (inkl. MwSt.)", "string")], "detected", [1], id="total with tax, German"),
        pytest.param([("VAT included", "string")], "none", [], id="the tax that is included"),
        pytest.param([("VAT included", "monetary")], "none", [], id="included tax, only monetary"),
        pytest.param(
            [("Included VAT amount", "monetary"), ("Total", "monetary")], "detected", [2], id="included tax and total"
        ),
        pytest.param([("Total pages", "integer"), ("Gross weight", "float")], "none", [], id="unknown words"),
        pytest.param([("Amounts", "string"), ("Summertime", "string")], "none", [], id="whole words only"),
    ],
)
def test_detection(fields: list[tuple[str, str]], state: str, ids: list[int]) -> None:
    selection = select_fields(_definitions(*fields), [])
    assert (selection.state, [f.id for f in selection.fields]) == (state, ids)


@pytest.mark.parametrize(
    "name",
    [
        "Amount", "Total", "Total amount", "Invoice amount", "Gross",  # en
        "Betrag", "Gesamtbetrag", "Rechnungsbetrag", "SUMME", "Brutto",  # de
        "Montant", "Montant total TTC", "Montant de la facture", "Montant à payer",  # fr
        "Importe", "Importe total", "Total factura",  # es
        "Importo", "Totale fattura",  # it
        "金額", "合計金額", "ご請求金額", "金額（税込）", "税込金額",  # ja
        # The tax is included in these totals.
        "Total incl. VAT", "Total (incl. tax)", "Betrag (inkl. MwSt.)", "Gesamtbetrag inkl. Umsatzsteuer",
        "Importe IVA incluido", "Totale IVA inclusa", "Montant TVA incluse", "Montant TTC",
    ],
)
def test_total_names_in_all_ui_languages(name: str) -> None:
    # Two monetary fields without telling names, so only the name can find the string field.
    definitions = _definitions(("Limit", "monetary"), ("Credit", "monetary"), (name, "string"))
    assert [f.id for f in select_fields(definitions, []).fields] == [3]


@pytest.mark.parametrize(
    "name",
    [
        "Tax amount", "Nettobetrag", "Montant HT", "Montant TVA", "Importe neto", "Total IVA",
        "Importo netto", "消費税", "税抜金額", "Mahngebühr",
        # Compounds and plurals.
        "Umsatzsteuerbetrag", "Mehrwertsteuerbetrag", "Steuern", "Steueranteil", "Nettopreis",
        "Versandgebühr", "Bearbeitungsgebühr", "Rabatte", "Mietkaution", "Anzahlungsbetrag", "Skontobetrag",
        "Taxable amount", "Discounts", "Deposits", "Remises", "Impuestos", "Descuentos", "Gastos de envío",
        "Imposte", "Sconti", "Commissioni", "Spese di spedizione",
        "消費税額", "うち消費税", "税抜き金額", "税抜合計", "税別金額", "割引額", "手数料額", "源泉徴収税額",
        # The tax that is included, not the total that includes it.
        "Included VAT amount", "VAT amount included", "Tax amount included", "Amount of VAT included",
        "VAT included in total", "Included tax (total)", "Montant de la TVA incluse", "Importe del IVA incluido",
        "Incl. VAT", "Incl. VAT amount", "Total included VAT",
        "Subtotals", "Zwischensummen", "Teilsumme", "Teilzahlung", "Portokosten", "Pfandbetrag", "Tips", "Acomptes",
        "Anticipi", "Depositi", "Depósitos", "Fianzas", "Comisiones", "Cauzioni", "税金", "内税", "外税",
    ],
)
def test_part_names_are_never_detected(name: str) -> None:
    assert select_fields(_definitions((name, "monetary")), []).state == "none"


@pytest.mark.parametrize(
    "name",
    [
        "Gesamtbetrag inkl. 19% MwSt.", "Betrag inkl. 19 % MwSt", "Total incl. 20% VAT", "Total VAT incl.",
        "Betrag MwSt. inkl.", "Total incl. all taxes", "Gesamtbetrag (inkl. gesetzl. MwSt.)",
        "Montant TVA 20% incluse", "Importe IVA 21% incluido", "Totale IVA 22% inclusa", "消費税込金額",
        "金額（消費税込）", "Total incl. shipping", "Gesamtbetrag inkl. Versand", "Gesamtbetrag inkl. Versandkosten",
        "Total incl. fees",
        # Other ways to say that something is included.
        "Total with VAT", "Total after discount", "Gesamtbetrag mit MwSt.", "Betrag einschl. MwSt.",
        "Total toutes taxes comprises", "Montant avec TVA", "Total con IVA", "送料込合計", "合計（内税）",
    ],
)  # fmt: skip
def test_left_out_total_does_not_make_another_field_the_only_one(name: str) -> None:
    selection = select_fields(_definitions((name, "monetary"), ("Restwert", "monetary")), [])
    assert selection.state == "ambiguous" or [f.id for f in selection.fields] == [1]


@pytest.mark.parametrize("name", ["Tax amount", "Steuern"])
def test_plain_part_leaves_the_other_field_the_only_one(name: str) -> None:
    selection = select_fields(_definitions((name, "monetary"), ("Restwert", "monetary")), [])
    assert (selection.state, [f.id for f in selection.fields]) == ("detected", [2])


def test_chosen_fields_keep_their_order_and_report_missing_ones() -> None:
    definitions = _definitions(("VAT", "monetary"), ("Total", "monetary"), ("Note", "string"))
    selection = select_fields(definitions, [3, 9, 1])
    assert (selection.state, [f.id for f in selection.fields], selection.missing_ids) == ("configured", [3, 1], (9,))
    # None left: no silent switch to detection.
    gone = select_fields(definitions, [9])
    assert (gone.state, gone.fields, gone.missing_ids) == ("none", (), (9,))


def test_default_currency_comes_from_the_field() -> None:
    definitions = _definitions(("Total", "monetary"))
    definitions[0]["extra_data"] = {"default_currency": "CHF"}
    field = select_fields(definitions, []).fields[0]
    assert document_amount([{"field": 1, "value": "12.50"}], [field]) == Amount(Decimal("12.50"), "CHF")
    assert document_amount([{"field": 1, "value": "EUR1.00"}], [field]) == Amount(Decimal("1.00"), "EUR")


@pytest.mark.parametrize(
    ("value", "data_type", "amount", "currency"),
    [
        ("EUR123.45", "monetary", "123.45", "EUR"),
        ("123.45", "monetary", "123.45", None),
        ("USD-5.00", "monetary", "-5.00", "USD"),
        (1234.56, "float", "1234.56", None),
        (-7, "integer", "-7", None),
        ("1.234,56 €", "string", "1234.56", "EUR"),
        ("1,234.56", "string", "1234.56", None),
        ("EUR 12,50", "string", "12.50", "EUR"),
        ("12.50 CHF", "string", "12.50", "CHF"),
        ("-5,00", "string", "-5.00", None),
        ("-€5,00", "string", "-5.00", "EUR"),
        ("€ -5,00", "string", "-5.00", "EUR"),
        ("£1,000,000", "string", "1000000", "GBP"),
        ("$12.50", "string", "12.50", None),
        ("US$ 12.50", "string", "12.50", None),
        ("1200円", "string", "1200", None),
        ("1 234,56", "string", "1234.56", None),
        ("1\u202f234\u202f567,8 €", "string", "1234567.8", "EUR"),
        ("CHF 1'234.50", "string", "1234.50", "CHF"),
        ("1.234.567", "string", "1234567", None),
        ("1234.567", "string", "1234.567", None),
        ("0,125", "string", "0.125", None),
        ("42", "string", "42", None),
    ],
)
def test_reading_a_value(value: object, data_type: str, amount: str, currency: str | None) -> None:
    assert read_value(value, data_type) == Amount(Decimal(amount), currency)


@pytest.mark.parametrize("value", [None, "", "  "])
@pytest.mark.parametrize("data_type", ["monetary", "float", "string"])
def test_empty(value: object, data_type: str) -> None:
    assert read_value(value, data_type) is Unread.EMPTY


@pytest.mark.parametrize(
    ("value", "data_type"),
    [
        ("1.234", "string"),  # a thousand or not
        ("1,234 €", "string"),
        ("about 5", "string"),
        ("5 Euro", "string"),
        ("12%", "string"),
        ("12,-", "string"),
        ("5,00-", "string"),
        ("12 34", "string"),
        ("1.234.56", "string"),
        ("1.234 567", "string"),
        ("€12 EUR", "string"),
        ("-€-5", "string"),
        ("2027-01-31", "string"),
        ("9" * 16, "string"),
        ("abc", "monetary"),
        ("12,50", "monetary"),
        (float("nan"), "float"),
        (1e300, "float"),
        (True, "integer"),
        ("12", "float"),
        (True, "boolean"),
        ([3], "documentlink"),
    ],
)
def test_unreadable(value: object, data_type: str) -> None:
    assert read_value(value, data_type) is Unread.UNREADABLE


FIELDS = (AmountField(1, "Total", "monetary"), AmountField(2, "Amount", "string"))


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        pytest.param({1: "EUR10.00", 2: "8,00 €"}, Amount(Decimal("10.00"), "EUR"), id="two count once"),
        pytest.param({1: "", 2: "8,00 €"}, Amount(Decimal("8.00"), "EUR"), id="first empty"),
        pytest.param({2: "8,00 €"}, Amount(Decimal("8.00"), "EUR"), id="first absent"),
        pytest.param({1: "n/a", 2: "8,00 €"}, Unread.UNREADABLE, id="first unreadable"),
        pytest.param({3: "8,00 €"}, Unread.EMPTY, id="another field"),
    ],
)
def test_one_amount_per_document(values: dict[int, str], expected: object) -> None:
    custom_fields = [{"field": field, "value": value} for field, value in values.items()]
    assert document_amount(custom_fields, FIELDS) == expected


def test_one_sum_per_currency_and_exact_cents() -> None:
    amounts = [Amount(Decimal("0.10"), "EUR")] * 1000 + [Amount(Decimal("0.20"), "USD"), Amount(Decimal("5"), None)]
    assert sum_by_currency(amounts) == {"EUR": Decimal("100.00"), "USD": Decimal("0.20"), None: Decimal("5")}
