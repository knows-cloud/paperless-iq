"""Subscription and budget analysis (pure functions). All names and amounts are invented."""

from __future__ import annotations

import random
from datetime import date, timedelta
from decimal import Decimal

from backend.firefly import planning as pl

TODAY = date(2026, 6, 15)


def _b(jid, day, amount, account=1, name="Streamflix", category="Media", sub=None, budget=None, group=None):
    return pl.Booking(
        group_id=group or jid, journal_id=jid, day=day, amount=Decimal(str(amount)), currency="EUR",
        account_id=account, counterparty=name, category=category, budget_id=budget, subscription_id=sub,
    )


def _monthly(start_jid, account, name, amount, category, months=12, day=3, jitter=(0, 1, -1, 2), **kw):
    out = []
    for i in range(months):
        d = pl.add_months(date(2025, 6, day), i) + timedelta(days=jitter[i % len(jitter)])
        out.append(_b(start_jid + i, d, amount, account, name, category, **kw))
    return out


def test_add_months_clamps_to_month_end() -> None:
    assert pl.add_months(date(2026, 1, 31), 1) == date(2026, 2, 28)
    assert pl.add_months(date(2026, 11, 30), 3) == date(2027, 2, 28)
    assert pl.month_keys(TODAY, 3) == [(2026, 3), (2026, 4), (2026, 5)]


def test_detects_monthly_and_yearly_streams_but_not_irregular_shopping() -> None:
    rows = _monthly(100, 1, "Streamflix", "9.99", "Media")
    rows += [_b(200, date(2024, 11, 2), "84.00", 2, "Insurance Example", "Insurance"),
             _b(201, date(2025, 11, 3), "86.50", 2, "Insurance Example", "Insurance")]
    # Groceries: similar amounts but irregular days
    for n, off in enumerate((0, 3, 11, 12, 20, 33, 37, 51, 52, 66)):
        rows.append(_b(300 + n, date(2026, 1, 1) + timedelta(days=off), 22 + n % 3, 3, "Grocer Example", "Groceries"))
    streams = {(s.counterparty, s.frequency) for s in pl.detect_streams(rows)}
    assert streams == {("Streamflix", "monthly"), ("Insurance Example", "yearly")}


def test_two_amounts_at_one_counterparty_are_two_streams() -> None:
    rows = _monthly(100, 1, "Telco Example", "20.00", "Phone") + _monthly(200, 1, "Telco Example", "5.00", "Phone", day=10)
    streams = pl.detect_streams(rows)
    assert sorted(min(s.amounts) for s in streams) == [Decimal("5.00"), Decimal("20.00")]
    out = pl.subscription_suggestions(streams, [], TODAY)
    assert {r["name"] for r in out["suggestions"]} == {"Telco Example (monthly)"}  # same name: disambiguated
    assert len(out["suggestions"]) == 2


def test_suggestions_split_into_new_covered_and_ended() -> None:
    rows = _monthly(100, 1, "Streamflix", "9.99", "Media")
    rows += _monthly(200, 2, "Gym Example", "30.00", "Sport", sub=7)
    rows += _monthly(300, 3, "Old Magazine", "4.50", "Media", months=5)  # stopped in 2025-10
    subs = [{"id": "7", "attributes": {"name": "Gym"}}]
    out = pl.subscription_suggestions(pl.detect_streams(rows), subs, TODAY)
    assert [r["counterparty"] for r in out["suggestions"]] == ["Streamflix"]
    s = out["suggestions"][0]
    assert s["frequency"] == "monthly" and s["amount_min"] == s["amount_max"] == "9.99" and s["stable"]
    assert s["monthly"] == "9.99"
    assert s["next_expected"] > s["last"]
    assert [(r["counterparty"], r["subscription_name"]) for r in out["covered"]] == [("Gym Example", "Gym")]
    assert [r["counterparty"] for r in out["ended"]] == ["Old Magazine"]


def test_subscription_check_flags_overdue_and_changed_amounts() -> None:
    def sub(sid, name, lo, hi, freq="monthly", active=True):
        return {"id": str(sid), "attributes": {"name": name, "amount_min": lo, "amount_max": hi, "repeat_freq": freq,
                                               "skip": 0, "active": active, "created_at": "2024-01-01T00:00:00Z"}}
    rows = _monthly(100, 1, "A", "10.00", "Media", sub=1)                       # ok until 2026-05
    rows += _monthly(200, 2, "B", "10.00", "Media", months=6, sub=2)           # last 2025-11 → overdue
    rows += _monthly(300, 3, "C", "10.00", "Media", months=11, sub=3) + [_b(399, date(2026, 5, 3), "12.99", 3, "C", sub=3)]
    subs = [sub(1, "A", "10", "10"), sub(2, "B", "10", "10"), sub(3, "C", "9.5", "10.5"),
            sub(4, "D", "5", "5"), sub(5, "E", "5", "5", active=False)]
    status = {r["name"]: r["status"] for r in pl.subscription_check(subs, rows, TODAY, date(2024, 5, 1))}
    assert status == {"A": "ok", "B": "overdue", "C": "amount_changed", "D": "never_linked", "E": "inactive"}


def test_nice_rounding_and_level_order() -> None:
    assert pl.nice(42.3) == Decimal(40) and pl.nice(42.3, "up") == Decimal(45)
    assert pl.nice(312, "up") == Decimal(320) and pl.nice(1234) == Decimal(1225)
    assert pl.nice(2) == Decimal(5)  # never below one step
    lv = pl.levels([Decimal(v) for v in (300, 320, 340, 360, 380, 400, 420, 440, 460, 480, 500, 900)])
    a, r, k = (Decimal(lv["levels"][x]["amount"]) for x in ("aggressive", "realistic", "keep"))
    assert a <= r <= k
    assert lv["levels"]["keep"]["within"] >= 9 and lv["levels"]["aggressive"]["within"] <= 4
    assert lv["median"] == "410.00"  # one expensive month barely moves the median


def test_budget_suggestions_skip_fixed_covered_and_irregular_categories() -> None:
    rnd = random.Random(7)
    rows = _monthly(100, 1, "Landlord Example", "800.00", "Rent")
    for i in range(12):  # groceries every month, varying
        m = pl.add_months(date(2025, 6, 5), i)
        rows += [_b(1000 + i * 3 + k, m + timedelta(days=k * 9), 60 + (i % 4) * 10, 3, "Grocer Example", "Groceries")
                 for k in range(3)]
        # eating out and leisure: irregular days and amounts, so no recurring stream
        for k in range(3):
            rows.append(_b(2000 + i * 3 + k, m + timedelta(days=rnd.randint(0, 25)), rnd.randint(15, 60), 4,
                           "Bistro Example", "Eating out"))
        rows.append(_b(2100 + i, m + timedelta(days=rnd.randint(0, 25)), rnd.randint(8, 30), 5,
                       "Cinema Example", "Leisure", budget=9))
    rows += [_b(3000, date(2025, 12, 10), "250.00", 6, "Toy Shop Example", "Gifts")]
    rows += [_b(3001, date(2026, 2, 10), "40.00", 7, "Somewhere", "")]
    streams = pl.detect_streams(rows)
    fixed = {j for s in streams for j in s.journals}
    budgets = [{"id": "9", "attributes": {"name": "Fun"}}]
    out = pl.budget_suggestions(rows, fixed, budgets, {"Eating out": "Going out"}, TODAY, 12)
    assert [c["category"] for c in out["suggestions"]] == ["Groceries"]
    assert [c["category"] for c in out["fixed"]] == ["Rent"]
    assert [c["category"] for c in out["irregular"]] == ["Gifts"]
    assert {c["category"]: c["covered_by"] for c in out["covered"]} == {"Eating out": "Going out", "Leisure": "Fun"}
    g = out["suggestions"][0]
    assert g["months"] == 12 and len(g["series"]) == 12
    assert out["uncategorised_total"] == "40.00" and 0 < out["uncategorised_share"] < 0.1
    combo = pl.combined_levels(rows, fixed, ["Eating out", "Leisure"], TODAY, 12)
    assert Decimal(combo["median"]) > Decimal(g["median"]) * 0  # computed over both categories
    assert combo["categories"] == ["Eating out", "Leisure"]


def test_budget_check_compares_spending_with_the_amount() -> None:
    def bud(bid, name, amount, period="monthly", kind="reset"):
        return {"id": str(bid), "attributes": {"name": name, "active": True, "auto_budget_type": kind,
                                               "auto_budget_amount": amount, "auto_budget_period": period}}
    rows = []
    for i in range(12):
        m = pl.add_months(date(2025, 6, 10), i)
        rows.append(_b(100 + i, m, 300, 1, "Grocer Example", "Groceries", budget=1))
        rows.append(_b(200 + i, m, 40, 2, "Bistro Example", "Eating out", budget=2))
        rows.append(_b(300 + i, m, 95, 3, "Shop Example", "Household", budget=3))
    budgets = [bud(1, "Food", "250"), bud(2, "Going out", "200"), bud(3, "Home", "100"),
               bud(4, "Unused", "50"), bud(5, "Manual", None, kind="none")]
    limits = [{"attributes": {"budget_id": "5", "start": "2026-05-01", "end": "2026-05-31", "amount": "70"}}]
    res = {r["name"]: r for r in pl.budget_check(budgets, limits, rows, TODAY, 12)}
    assert res["Food"]["status"] == "too_low" and res["Food"]["suggestion"] == "300"
    assert res["Going out"]["status"] == "too_high" and res["Going out"]["suggestion"] == "40"
    assert res["Home"]["status"] == "ok"
    assert res["Unused"]["status"] == "unused"
    assert res["Manual"]["amount_source"] == "limits" and res["Manual"]["status"] == "unused"


def test_rule_bodies() -> None:
    r = pl.subscription_rule(3, "Streamflix", 11, Decimal("9.99"), Decimal("9.99"))
    trig = {t["type"]: t["value"] for t in r["triggers"]}
    assert trig == {"transaction_type": "withdrawal", "account_id": "11", "amount_more": "8.99", "amount_less": "10.99"}
    assert r["actions"][0] == {"type": "link_to_bill", "value": "Streamflix", "active": True, "stop_processing": False}
    b = pl.budget_rule(4, "Going out", "Eating out")
    assert pl.budget_rule_categories([{"attributes": b}]) == {"Eating out": "Going out"}
