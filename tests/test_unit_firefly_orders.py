"""Parser tests for backend.firefly.orders (synthetic data only)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from backend.firefly.orders import (
    ParseError,
    normalize_order_id,
    parse_azad_items_csv,
    parse_money,
)

FIXTURE = Path(__file__).parent / "fixtures" / "azad_items_synthetic.csv"


@pytest.mark.parametrize(("raw", "expected"), [
    ("€26.99", "26.99"), ("26,99 €", "26.99"), ("€1,234.56", "1234.56"), ("1.234,56", "1234.56"),
    ("0", "0.00"), ("1,5", "1.50"), ("1,000", "1000.00"),
])
def test_parse_money(raw: str, expected: str) -> None:
    assert parse_money(raw) == Decimal(expected)


@pytest.mark.parametrize("raw", ["", "€", "abc", "-"])
def test_parse_money_invalid(raw: str) -> None:
    assert parse_money(raw) is None


def test_normalize_order_id() -> None:
    assert normalize_order_id("305.1234567.7654321") == "305-1234567-7654321"
    assert normalize_order_id(" d01-1234567-7654321 ") == "D01-1234567-7654321"
    assert normalize_order_id("P02.5161265") == "P02.5161265"


def test_parse_fixture() -> None:
    res = parse_azad_items_csv(FIXTURE.read_text(encoding="utf-8"))
    assert len(res.items) == 5            # summary row ignored, broken date skipped
    assert res.skipped == [(7, "invalid order date")]
    first = res.items[0]
    assert first.order_id == "111-0000001-0000001"
    assert first.order_date == date(2026, 3, 2)
    assert first.shop_category == "Electronics›Cables"
    batteries = res.items[1]
    assert batteries.quantity == 2 and batteries.line_total == Decimal("4.90")
    assert res.items[3].order_id == "222-0000002-0000002"   # dots normalised
    assert res.items[3].unit_price == Decimal("0.00") and res.items[3].shop_category == ""
    assert res.items[4].unit_price == Decimal("1234.50")


def test_wrong_file_is_rejected() -> None:
    with pytest.raises(ParseError):
        parse_azad_items_csv("date,amount\n2026-01-01,5\n")


def test_surplus_fields_are_ignored() -> None:
    text = FIXTURE.read_text(encoding="utf-8")
    text += "555-0000006-0000006,u,2026-06-01,1,Extra,u,€1.00,0,B1,Cat,surplus,fields\n"
    res = parse_azad_items_csv(text)
    assert res.items[-1].order_id == "555-0000006-0000006"


def test_detects_unit_and_total_price_columns() -> None:
    text = ("order id;order date;quantity;title;unit price;total price;ASIN;category\n"
            "111-0000001-0000001;2025-03-02;2;Cable;4,50 €;9,00 €;B01;Electronics\n")
    [it] = parse_azad_items_csv(text).items
    assert it.unit_price == Decimal("4.50") and it.quantity == 2 and it.title == "Cable"


def test_total_price_only_gives_unit_price() -> None:
    text = "order id,order date,quantity,description,total price\n111-0000001-0000001,2025-03-02,3,Pens,€9.00\n"
    [it] = parse_azad_items_csv(text).items
    assert it.unit_price == Decimal("3.00")


def test_missing_columns_report_header_and_accept_a_mapping() -> None:
    text = "Nr,Wann,Stk,Was,Betrag\n111-0000001-0000001,2025-03-02,1,Lamp,12.00\n"
    with pytest.raises(ParseError) as err:
        parse_azad_items_csv(text)
    assert err.value.code == "columns_missing" and err.value.columns == ["Nr", "Wann", "Stk", "Was", "Betrag"]
    assert set(err.value.missing) == {"order_id", "order_date", "quantity", "description", "unit_price"}
    mapping = {"order_id": "Nr", "order_date": "Wann", "quantity": "Stk", "description": "Was", "unit_price": "Betrag"}
    [it] = parse_azad_items_csv(text, mapping).items
    assert it.unit_price == Decimal("12.00") and it.title == "Lamp"
