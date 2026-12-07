"""Unit tests for splitting debits over order lines, rule mapping and bank parsing."""

from __future__ import annotations

import re
from decimal import Decimal as D
from zoneinfo import ZoneInfo

import pytest

from backend.firefly import mapping, splitter
from backend.firefly.matcher import components, find_order_ids, parse_group
from backend.firefly.splitter import Line, allocate, classify_deviation, plan_debits

ORDER_RE = re.compile(r"\b(\d{3}|D01)[-.](\d{7})[-.](\d{7})\b")


# ── allocate / deviation ─────────────────────────────────────────────────────

@pytest.mark.parametrize(("amount", "weights"), [
    (D("10.00"), [D("3"), D("3"), D("3")]),
    (D("0.05"), [D("1"), D("1"), D("1")]),
    (D("99.99"), [D("12.34"), D("0.01"), D("50")]),
    (D("7.00"), [D("0"), D("0")]),
])
def test_allocate_always_sums_exactly(amount, weights) -> None:
    parts = allocate(amount, weights)
    assert sum(parts) == amount
    assert all(p >= 0 for p in parts)


def test_allocate_is_proportional() -> None:
    assert allocate(D("9.00"), [D("20"), D("10")]) == [D("6.00"), D("3.00")]


@pytest.mark.parametrize(("charged", "items", "code"), [
    (D("10.00"), D("10.01"), None),
    (D("9.00"), D("10.00"), splitter.DISCOUNT),
    (D("11.00"), D("10.00"), splitter.SURCHARGE),
    (D("5.00"), D("10.00"), splitter.LARGE_DEVIATION),
    (D("5.00"), D("0"), splitter.LARGE_DEVIATION),
])
def test_classify_deviation(charged, items, code) -> None:
    assert classify_deviation(charged, items) == code


# ── plan_debits ──────────────────────────────────────────────────────────────

def _alloc(plan):
    return dict(plan.allocations)


def test_single_debit_exact() -> None:
    [p] = plan_debits([Line(1, D("9.99")), Line(2, D("4.90"))], [D("14.89")])
    assert _alloc(p) == {1: D("9.99"), 2: D("4.90")} and p.reasons == []


def test_single_debit_discount_is_proportional() -> None:
    [p] = plan_debits([Line(1, D("10.00")), Line(2, D("10.00"))], [D("19.00")])
    assert _alloc(p) == {1: D("9.50"), 2: D("9.50")} and p.reasons == [splitter.DISCOUNT]


def test_single_debit_matching_a_subset_is_partial_shipment() -> None:
    [p] = plan_debits([Line(1, D("30.00")), Line(2, D("12.50")), Line(3, D("7.50"))], [D("20.00")])
    assert _alloc(p) == {2: D("12.50"), 3: D("7.50")} and p.reasons == [splitter.PARTIAL_SHIPMENT]


def test_two_debits_each_one_discounted_item() -> None:
    plans = plan_debits([Line(1, D("10.00")), Line(2, D("10.00"))], [D("9.00"), D("9.00")])
    assert [_alloc(p) for p in plans] == [{1: D("9.00")}, {2: D("9.00")}] or [_alloc(p) for p in plans] == [{2: D("9.00")}, {1: D("9.00")}]
    assert all(p.reasons == [splitter.SPLIT_APPROX] for p in plans)


def test_free_items_are_not_charged() -> None:
    [p] = plan_debits([Line(1, D("5.00")), Line(2, D("0"))], [D("5.00")])
    assert _alloc(p) == {1: D("5.00")}


def test_two_debits_exact_partition() -> None:
    plans = plan_debits([Line(1, D("20.00")), Line(2, D("5.00")), Line(3, D("3.00"))], [D("8.00"), D("20.00")])
    assert [_alloc(p) for p in plans] == [{2: D("5.00"), 3: D("3.00")}, {1: D("20.00")}]
    assert all(p.reasons == [splitter.SPLIT_EXACT] for p in plans)


def test_two_debits_without_exact_partition_fall_back_to_proportional() -> None:
    plans = plan_debits([Line(1, D("10.00")), Line(2, D("10.00"))], [D("5.00"), D("13.00")])
    assert all(p.reasons == [splitter.SPLIT_PROPORTIONAL] for p in plans)
    assert [sum(_alloc(p).values()) for p in plans] == [D("5.00"), D("13.00")]


# ── mapping ──────────────────────────────────────────────────────────────────

def test_rule_precedence() -> None:
    rules = mapping.RuleSet([
        mapping.Rule(1, "shop_category_prefix", "Electronics", "Tech", "manual"),
        mapping.Rule(2, "shop_category_prefix", "Electronics › Cables", "Cables", "manual"),
        mapping.Rule(3, "asin", "b000000001", "Special", "learned"),
        mapping.Rule(4, "keyword", "battery", "Household", "manual"),
    ])
    assert rules.match(mapping.Item("B000000001", "x", "Electronics›Cables")).id == 3
    assert rules.match(mapping.Item("B9", "x", "Electronics›Cables›USB")).id == 2
    assert rules.match(mapping.Item("B9", "x", "Electronics›Phones")).id == 1
    assert rules.match(mapping.Item("B9", "AA Battery pack", "")).id == 4
    # prefix matches whole segments only
    assert rules.match(mapping.Item("B9", "x", "Electronics Outlet")) is None


def test_build_queries_groups_by_path() -> None:
    qs = mapping.build_queries([
        mapping.Item("A1", "One", "Home›Kitchen"),
        mapping.Item("A2", "Two", "Home › Kitchen"),
        mapping.Item("A3", "Three", ""),
        mapping.Item("", "No key", ""),
    ])
    assert sorted(q.key for q in qs) == ["Home › Kitchen", "asin:A3"]
    assert next(q for q in qs if q.key == "Home › Kitchen").titles == ("One", "Two")


class _FakeLLM:
    def __init__(self, answer: str) -> None:
        self.answer, self.calls = answer, []

    async def chat(self, messages, max_tokens, output_schema=None, images=None):
        self.calls.append((messages, output_schema))
        return self.answer


@pytest.mark.asyncio
async def test_llm_classify_only_accepts_known_categories() -> None:
    llm = _FakeLLM('```json\n{"results": [{"id": 0, "category": "household"}, {"id": 1, "category": "Made up"}]}\n```')
    qs = [mapping.LlmQuery("Home", "Home", ("Pan",)), mapping.LlmQuery("Toys", "Toys", ("Ball",))]
    out = await mapping.llm_classify(llm, ["Household", "Leisure"], qs)
    assert out == {"Home": "Household"}
    assert llm.calls[0][1]["properties"]["results"]["items"]["properties"]["category"]["enum"] == ["Household", "Leisure", ""]


# ── matcher ──────────────────────────────────────────────────────────────────

def _group(gid, desc, amount, date="2026-03-03T23:00:00+00:00", tx_type="withdrawal", splits=1, tags=()):
    tx = {
        "transaction_journal_id": gid * 10, "type": tx_type, "date": date, "amount": amount,
        "description": desc, "notes": None, "currency_code": "EUR",
        "destination_name": "Shop", "source_name": "Bank", "tags": list(tags),
    }
    return {"id": str(gid), "attributes": {"group_title": None, "transactions": [tx] * splits}}


def test_find_order_ids_normalises_spellings() -> None:
    text = "AMZN 111.0000001.0000001 und 111-0000001-0000001, D01-0000003-0000003"
    assert find_order_ids(text, ORDER_RE) == ["111-0000001-0000001", "D01-0000003-0000003"]


def test_parse_group_uses_local_date() -> None:
    tx = parse_group(_group(5, "Order 111-0000001-0000001", "14.890000"), ORDER_RE, ZoneInfo("Europe/Berlin"))
    assert tx is not None
    assert str(tx.date) == "2026-03-04" and tx.amount == D("14.89") and tx.journal_id == 50
    assert parse_group(_group(6, "No order here", "1.00"), ORDER_RE, ZoneInfo("Europe/Berlin")) is None


def test_components_join_orders_sharing_a_debit() -> None:
    tz = ZoneInfo("UTC")
    a = parse_group(_group(1, "111-0000001-0000001 222-0000002-0000002", "5"), ORDER_RE, tz)
    b = parse_group(_group(2, "222-0000002-0000002", "5"), ORDER_RE, tz)
    c = parse_group(_group(3, "333-0000003-0000003", "5"), ORDER_RE, tz)
    comps = sorted(components([a, b, c]), key=lambda x: x[0])
    assert comps[0][0] == ["111-0000001-0000001", "222-0000002-0000002"]
    assert [t.group_id for t in comps[0][1]] == [1, 2]
    assert comps[1][0] == ["333-0000003-0000003"]


def test_search_is_bounded_with_many_debits() -> None:
    import time
    lines = [Line(i, D("1.00") + D(i) / 100) for i in range(14)]
    debits = [D("0.50")] * 13 + [D("999.00")]  # no exact partition exists
    t0 = time.monotonic()
    plans = plan_debits(lines, debits)
    assert time.monotonic() - t0 < 5
    assert all(p.reasons == [splitter.SPLIT_PROPORTIONAL] for p in plans)


def test_two_debits_with_discount_use_closest_partition() -> None:
    # washer 159.99 + gel 10.89, charged 157.99 and 9.79 → no exact split, but a clear one
    plans = plan_debits([Line(1, D("159.99")), Line(2, D("10.89"))], [D("9.79"), D("157.99")])
    assert [_alloc(p) for p in plans] == [{2: D("9.79")}, {1: D("157.99")}]
    assert all(p.reasons == [splitter.SPLIT_APPROX] for p in plans)


def test_approx_partition_needs_every_debit_within_band() -> None:
    # 0.34 cannot be any item at ±15 % → still proportional
    plans = plan_debits([Line(1, D("3.00")), Line(2, D("11.00")), Line(3, D("1.00"))], [D("0.34"), D("14.50")])
    assert all(p.reasons == [splitter.SPLIT_PROPORTIONAL] for p in plans)


def test_path_split_is_linear_on_long_whitespace() -> None:
    import time
    t0 = time.monotonic()
    assert mapping.path_segments("a" + " " * 50_000 + "b") == ("a" + " " * 50_000 + "b",)
    assert mapping.path_segments(" Home ›  Kitchen /Knives ") == ("home", "kitchen", "knives")
    assert time.monotonic() - t0 < 1
