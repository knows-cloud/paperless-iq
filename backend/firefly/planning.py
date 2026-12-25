"""Planning: subscription and budget suggestions from past withdrawals (v1.4).

Everything here is pure: :func:`bookings_from_groups` turns Firefly transaction
groups into :class:`Booking` rows, and the analysis functions work on those
rows plus Firefly's subscriptions, budgets and budget limits. The router loads
the data, caches it briefly and does the writes.

Subscriptions
    Withdrawals to the same counterparty with a similar amount (±15 %) that
    repeat at a regular interval (weekly … yearly) are a recurring payment.
    Streams whose bookings are already linked to a Firefly subscription are
    "covered"; existing subscriptions are checked for missing payments and
    changed amounts.

Budgets
    Variable spending (withdrawals that are neither linked to a subscription
    nor part of a detected recurring stream) is summed per category and month.
    Three levels are derived from the user's own months: *keep* (75th
    percentile), *realistic* (median − 10 %, never below the 25th percentile)
    and *aggressive* (25th percentile). Existing budgets are compared with what
    was actually spent.
"""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal, InvalidOperation
from itertools import pairwise
from typing import Any

CENT = Decimal("0.01")
MAX_MONTHS = 24
LOOKBACK_MONTHS = 25          # recurring detection needs two yearly payments
SUBSCRIPTION_GROUP = "PIQ – subscriptions"
BUDGET_GROUP = "PIQ – budgets"
GROUP_DESCRIPTION = "Created by Paperless IQ (Firefly → Planning)."

# name → (days, tolerance in days, minimum occurrences)
FREQUENCIES: dict[str, tuple[float, float, int]] = {
    "weekly": (7.0, 2.0, 4),
    "monthly": (30.44, 6.0, 3),
    "quarterly": (91.31, 15.0, 3),
    "half-year": (182.62, 20.0, 2),
    "yearly": (365.25, 30.0, 2),
}
AUTO_PERIOD_DAYS = {"daily": 1.0, "weekly": 7.0, "monthly": 30.44, "quarterly": 91.31,
                    "half-year": 182.62, "yearly": 365.25}
AMOUNT_TOLERANCE = Decimal("0.15")
REGULARITY = 0.75             # share of gaps that must fit the interval
FIXED_SHARE = 0.6             # categories mostly made of fixed costs get no budget
COVERED_SHARE = 0.5           # share of a category's spend already carrying a budget
TOP_N = 5


@dataclass(frozen=True)
class Booking:
    group_id: int
    journal_id: int
    day: date
    amount: Decimal               # positive
    currency: str
    account_id: int | None        # counterparty (destination of the withdrawal)
    counterparty: str
    category: str
    budget_id: int | None
    subscription_id: int | None


def _int(v: Any) -> int | None:
    try:
        return int(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _dec(v: Any) -> Decimal:
    try:
        return abs(Decimal(str(v)))
    except (InvalidOperation, ValueError):
        return Decimal(0)


def bookings_from_groups(groups: list[dict[str, Any]]) -> list[Booking]:
    """Withdrawal splits of Firefly transaction groups as :class:`Booking` rows."""
    out = []
    seen: set[int] = set()  # a split group can appear on two pages
    for g in groups:
        for tx in (g.get("attributes") or {}).get("transactions") or []:
            if tx.get("type") != "withdrawal" or int(tx["transaction_journal_id"]) in seen:
                continue
            seen.add(int(tx["transaction_journal_id"]))
            try:
                day = date.fromisoformat(str(tx.get("date") or "")[:10])
            except ValueError:
                continue
            amount = _dec(tx.get("amount"))
            if amount <= 0:
                continue
            out.append(Booking(
                group_id=int(g["id"]), journal_id=int(tx["transaction_journal_id"]), day=day, amount=amount,
                currency=str(tx.get("currency_code") or ""),
                account_id=_int(tx.get("destination_id")), counterparty=str(tx.get("destination_name") or ""),
                category=str(tx.get("category_name") or ""), budget_id=_int(tx.get("budget_id")),
                subscription_id=_int(tx.get("subscription_id") or tx.get("bill_id")),
            ))
    return out


def main_currency(bookings: list[Booking]) -> str:
    counts = Counter(b.currency for b in bookings if b.currency)
    return counts.most_common(1)[0][0] if counts else ""


# ── Dates ────────────────────────────────────────────────────────────────────

def add_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    year, month = d.year + y, m + 1
    last = (date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)).day
    return date(year, month, min(d.day, last))


def add_period(d: date, freq: str) -> date:
    if freq == "weekly":
        return d + timedelta(days=7)
    return add_months(d, {"monthly": 1, "quarterly": 3, "half-year": 6, "yearly": 12}[freq])


def month_keys(today: date, months: int) -> list[tuple[int, int]]:
    """The last ``months`` complete calendar months before ``today``'s month, oldest first."""
    first = today.replace(day=1)
    return [(d.year, d.month) for d in (add_months(first, -n) for n in range(months, 0, -1))]


def window_start(today: date, months: int) -> date:
    return add_months(today.replace(day=1), -months)


# ── Recurring payments ───────────────────────────────────────────────────────

@dataclass
class Event:
    """One payment to a counterparty (splits of one group to the same account summed)."""
    day: date
    amount: Decimal
    journals: tuple[int, ...]
    categories: tuple[str, ...]
    subscription_ids: tuple[int, ...]


@dataclass
class Stream:
    account_id: int
    counterparty: str
    frequency: str
    events: list[Event] = field(default_factory=list)

    @property
    def amounts(self) -> list[Decimal]:
        return [e.amount for e in self.events]

    @property
    def journals(self) -> set[int]:
        return {j for e in self.events for j in e.journals}


def _events(bookings: list[Booking]) -> dict[int, list[Event]]:
    acc: dict[tuple[int, int], list[Booking]] = defaultdict(list)
    for b in bookings:
        if b.account_id is not None:
            acc[(b.account_id, b.group_id)].append(b)
    out: dict[int, list[Event]] = defaultdict(list)
    for (aid, _gid), rows in acc.items():
        out[aid].append(Event(
            day=min(r.day for r in rows), amount=sum((r.amount for r in rows), Decimal(0)),
            journals=tuple(r.journal_id for r in rows),
            categories=tuple(r.category for r in rows if r.category),
            subscription_ids=tuple(r.subscription_id for r in rows if r.subscription_id),
        ))
    return out


def _amount_clusters(events: list[Event]) -> list[list[Event]]:
    """Group events whose amounts lie within ±15 % (at least ±1) of the cluster's first amount."""
    clusters: list[list[Event]] = []
    for e in sorted(events, key=lambda x: x.amount):
        if clusters:
            base = clusters[-1][0].amount
            if e.amount <= base + max(Decimal(1), base * AMOUNT_TOLERANCE * 2):
                clusters[-1].append(e)
                continue
        clusters.append([e])
    return clusters


def _frequency(days: list[date]) -> str | None:
    """The interval that at least 75 % of the gaps fit, if any."""
    gaps = [(b - a).days for a, b in pairwise(days)]
    if not gaps:
        return None
    median = statistics.median(gaps)
    for name, (period, tol, minimum) in FREQUENCIES.items():
        if abs(median - period) > tol or len(days) < minimum:
            continue
        fitting = sum(1 for g in gaps if abs(g - period) <= tol)
        if fitting / len(gaps) >= REGULARITY:
            return name
    return None


def detect_streams(bookings: list[Booking]) -> list[Stream]:
    """Recurring payments: one stream per (counterparty, amount cluster, interval)."""
    names: dict[int, str] = {}
    for b in bookings:
        if b.account_id is not None:
            names.setdefault(b.account_id, b.counterparty)
    streams = []
    for aid, events in _events(bookings).items():
        for cluster in _amount_clusters(events):
            cluster.sort(key=lambda e: e.day)
            freq = _frequency([e.day for e in cluster])
            if freq and _plausible(cluster, events, freq):
                streams.append(Stream(aid, names.get(aid, ""), freq, cluster))
    return streams


def _plausible(cluster: list[Event], events: list[Event], freq: str) -> bool:
    """Reject streams that are probably a coincidence among frequent payments.

    A counterparty paid often (a restaurant, a shop) can contain a few payments
    of similar amounts that happen to be spaced like a quarter. Such a stream
    only counts when its amounts are (nearly) constant: ±2 % for quarterly and
    longer intervals (identical amounts if there are only two), ±5 % for
    monthly and weekly ones when there are more than twice as many other
    payments in the same period.
    """
    members = {id(e) for e in cluster}
    first, last = cluster[0].day, cluster[-1].day
    others = sum(1 for e in events if id(e) not in members and first <= e.day <= last)
    amounts = [e.amount for e in cluster]
    spread = (max(amounts) - min(amounts)) / max(amounts)
    if freq in ("quarterly", "half-year", "yearly"):
        if others and len(cluster) < 3:
            return spread == 0  # two payments among many: only identical amounts
        return others == 0 or spread <= Decimal("0.02")
    return others <= 2 * len(cluster) or spread <= Decimal("0.05")


def _money(v: Decimal) -> str:
    return str(v.quantize(CENT, ROUND_HALF_UP))


def _monthly(amount: Decimal, freq: str) -> Decimal:
    return (amount * Decimal(str(30.44 / FREQUENCIES[freq][0]))).quantize(CENT, ROUND_HALF_UP)


def subscription_suggestions(
    streams: list[Stream], subscriptions: list[dict[str, Any]], today: date,
) -> dict[str, list[dict[str, Any]]]:
    """``{"suggestions": [...], "covered": [...], "ended": [...]}`` for detected streams.

    *covered* streams already have bookings linked to a Firefly subscription;
    *ended* streams have not been paid for longer than one interval.
    """
    sub_names = {str((s.get("attributes") or {}).get("name") or "").casefold(): int(s["id"]) for s in subscriptions}
    sub_by_id = {int(s["id"]): str((s.get("attributes") or {}).get("name") or "") for s in subscriptions}
    out: dict[str, list[dict[str, Any]]] = {"suggestions": [], "covered": [], "ended": []}
    per_account = Counter(s.account_id for s in streams)
    for s in streams:
        amounts = s.amounts
        avg = sum(amounts, Decimal(0)) / len(amounts)
        last = s.events[-1]
        period, tol, _ = FREQUENCIES[s.frequency]
        nxt = add_period(last.day, s.frequency)
        linked = Counter(i for e in s.events for i in e.subscription_ids)
        name = s.counterparty if per_account[s.account_id] == 1 else f"{s.counterparty} ({s.frequency})"
        cats = Counter(c for e in s.events for c in e.categories)
        row = {
            "key": f"{s.account_id}:{s.frequency}:{_money(min(amounts))}",
            "account_id": s.account_id, "counterparty": s.counterparty, "name": name,
            "frequency": s.frequency, "occurrences": len(s.events),
            "amount_min": _money(min(amounts)), "amount_max": _money(max(amounts)), "amount_avg": _money(avg),
            "amount_last": _money(last.amount), "monthly": str(_monthly(avg, s.frequency)),
            "stable": (max(amounts) - min(amounts)) <= max(Decimal(1), avg * Decimal("0.1")),
            "first": s.events[0].day.isoformat(), "last": last.day.isoformat(), "next_expected": nxt.isoformat(),
            "category": cats.most_common(1)[0][0] if cats else "",
            "dates": [e.day.isoformat() for e in s.events][-12:],
            "subscription_id": None, "subscription_name": "",
            "name_taken": name.casefold() in sub_names,
        }
        if linked:
            sid = linked.most_common(1)[0][0]
            row.update(subscription_id=sid, subscription_name=sub_by_id.get(sid, ""))
            out["covered"].append(row)
        elif (today - last.day).days > period + tol + 7:
            out["ended"].append(row)
        else:
            out["suggestions"].append(row)
    for rows in out.values():
        rows.sort(key=lambda r: Decimal(r["monthly"]), reverse=True)
    return out


def subscription_check(
    subscriptions: list[dict[str, Any]], bookings: list[Booking], today: date, window: date,
) -> list[dict[str, Any]]:
    """Existing subscriptions with a status: ok, overdue, never_linked, amount_changed, inactive."""
    linked: dict[int, list[Booking]] = defaultdict(list)
    for b in bookings:
        if b.subscription_id:
            linked[b.subscription_id].append(b)
    out = []
    for s in subscriptions:
        a = s.get("attributes") or {}
        sid = int(s["id"])
        freq = str(a.get("repeat_freq") or "monthly")
        if freq not in FREQUENCIES:
            freq = "monthly"
        skip = _int(a.get("skip")) or 0
        period, tol, _ = FREQUENCIES[freq]
        period *= skip + 1
        lo, hi = _dec(a.get("amount_min")), _dec(a.get("amount_max"))
        rows = sorted(linked.get(sid, []), key=lambda b: b.day)
        # A payment split over several bookings of one group counts once.
        per_group: dict[int, Decimal] = defaultdict(Decimal)
        last_day: date | None = None
        for b in rows:
            per_group[b.group_id] += b.amount
            last_day = b.day
        last_amount = per_group[rows[-1].group_id] if rows else None
        status = "ok"
        if not a.get("active", True):
            status = "inactive"
        elif last_day is None:
            created = str(a.get("created_at") or "")[:10]
            status = "never_linked" if created and created < (today - timedelta(days=period + tol)).isoformat() else "new"
        elif (today - last_day).days > period + tol + 7:
            status = "overdue"
        elif last_amount is not None and (last_amount > hi * Decimal("1.02") or last_amount < lo * Decimal("0.98")):
            status = "amount_changed"
        out.append({
            "id": sid, "name": str(a.get("name") or ""), "active": bool(a.get("active", True)),
            "frequency": freq, "skip": skip, "amount_min": _money(lo), "amount_max": _money(hi),
            "payments": len(per_group), "last": last_day.isoformat() if last_day else None,
            "amount_last": _money(last_amount) if last_amount is not None else None,
            "monthly": str(_monthly((lo + hi) / 2, freq) / (skip + 1)) if lo or hi else "0",
            "status": status, "window_start": window.isoformat(),
        })
    order = {"overdue": 0, "amount_changed": 1, "never_linked": 2, "new": 3, "ok": 4, "inactive": 5}
    out.sort(key=lambda r: (order[r["status"]], r["name"].casefold()))
    return out


# ── Budgets ──────────────────────────────────────────────────────────────────

def nice(v: float, mode: str = "nearest") -> Decimal:
    """Round to a step that reads well: 5 below 100, 10 below 500, 25 below 2000, else 50."""
    if v <= 0:
        return Decimal(0)
    step = 5 if v < 100 else 10 if v < 500 else 25 if v < 2000 else 50
    q = Decimal(str(v)) / step
    rounding = {"up": ROUND_CEILING, "down": ROUND_FLOOR}.get(mode, ROUND_HALF_UP)
    return max(Decimal(step), q.quantize(Decimal(1), rounding) * step)


def monthly_series(bookings: list[Booking], keys: list[tuple[int, int]]) -> list[Decimal]:
    sums = {k: Decimal(0) for k in keys}
    for b in bookings:
        k = (b.day.year, b.day.month)
        if k in sums:
            sums[k] += b.amount
    return [sums[k] for k in keys]


def levels(series: list[Decimal]) -> dict[str, Any]:
    """Statistics and the three budget levels for a list of monthly sums."""
    vals = [float(v) for v in series]
    n = len(vals)
    if n == 0:
        return {"months": 0}
    if n == 1:
        p25 = med = p75 = vals[0]
    else:
        p25, med, p75 = statistics.quantiles(vals, n=4, method="inclusive")
    keep = nice(p75, "up")
    aggressive = nice(p25)
    realistic = min(keep, max(aggressive, nice(med * 0.9)))

    def within(level: Decimal) -> int:
        return sum(1 for v in vals if v <= float(level))

    return {
        "months": n, "months_with_spend": sum(1 for v in vals if v > 0),
        "median": f"{med:.2f}", "p25": f"{p25:.2f}", "p75": f"{p75:.2f}",
        "mean": f"{statistics.fmean(vals):.2f}", "max": f"{max(vals):.2f}", "total": f"{sum(vals):.2f}",
        "series": [f"{v:.2f}" for v in vals],
        "levels": {
            "keep": {"amount": str(keep), "within": within(keep)},
            "realistic": {"amount": str(realistic), "within": within(realistic)},
            "aggressive": {"amount": str(aggressive), "within": within(aggressive)},
        },
    }


def yearly_levels(series: list[Decimal]) -> dict[str, Any]:
    """For irregular categories: a yearly amount from the annualised total."""
    total = float(sum(series, Decimal(0)))
    per_year = total / max(1, len(series)) * 12
    keep = nice(per_year, "up")
    return {
        "per_year": f"{per_year:.2f}",
        "levels": {
            "keep": {"amount": str(keep)},
            "realistic": {"amount": str(min(keep, nice(per_year * 0.9)))},
            "aggressive": {"amount": str(min(keep, nice(per_year * 0.8)))},
        },
    }


def budget_rule_categories(rules: list[dict[str, Any]]) -> dict[str, str]:
    """``{category: budget}`` from rules ``category_is X → set_budget Y`` (any group)."""
    out: dict[str, str] = {}
    for r in rules:
        a = r.get("attributes") or {}
        if not a.get("active", True):
            continue
        cats = [str(t.get("value") or "") for t in a.get("triggers") or []
                if t.get("type") == "category_is" and t.get("active", True) and not t.get("prohibited")]
        budgets = [str(x.get("value") or "") for x in a.get("actions") or []
                   if x.get("type") == "set_budget" and x.get("active", True)]
        if len(cats) == 1 and len(budgets) == 1 and cats[0] and budgets[0]:
            out.setdefault(cats[0], budgets[0])
    return out


def variable_bookings(bookings: list[Booking], fixed_journals: set[int]) -> list[Booking]:
    return [b for b in bookings if not b.subscription_id and b.journal_id not in fixed_journals]


def budget_suggestions(
    bookings: list[Booking], fixed_journals: set[int], budgets: list[dict[str, Any]],
    rule_categories: dict[str, str], today: date, months: int,
) -> dict[str, Any]:
    """Per-category analysis of variable spending over the last ``months`` complete months."""
    keys = month_keys(today, months)
    in_window = [b for b in bookings if (b.day.year, b.day.month) in set(keys)]
    variable = variable_bookings(in_window, fixed_journals)
    budget_names = {int(b["id"]): str((b.get("attributes") or {}).get("name") or "") for b in budgets}

    total_all: dict[str, Decimal] = defaultdict(Decimal)
    for b in in_window:
        total_all[b.category] += b.amount
    by_cat: dict[str, list[Booking]] = defaultdict(list)
    for b in variable:
        by_cat[b.category].append(b)

    categories = []
    for cat in sorted(set(total_all) - {""}, key=str.casefold):
        rows = by_cat.get(cat, [])
        var_total = sum((b.amount for b in rows), Decimal(0))
        fixed_share = float(1 - var_total / total_all[cat]) if total_all[cat] else 0.0
        budgeted = Counter()
        for b in rows:
            if b.budget_id:
                budgeted[b.budget_id] += b.amount  # pyright: ignore[reportArgumentType]  # Counter holds Decimal sums
        covered_by = rule_categories.get(cat, "")
        if not covered_by and budgeted:
            bid, amount = budgeted.most_common(1)[0]
            if var_total and amount / var_total >= Decimal(str(COVERED_SHARE)):
                covered_by = budget_names.get(bid, f"#{bid}")
        series = monthly_series(rows, keys)
        stats = levels(series)
        if fixed_share >= FIXED_SHARE:
            kind = "fixed"
        elif stats["months_with_spend"] < max(2, months / 2):
            kind = "irregular"
            stats.update(yearly_levels(series))
        else:
            kind = "regular"
        categories.append({
            "category": cat, "kind": kind, "covered_by": covered_by,
            "fixed_share": round(fixed_share, 2), "variable_total": _money(var_total),
            "total": _money(total_all[cat]), **stats,
        })

    def rank(c: dict[str, Any]) -> float:
        return float(c.get("median") or 0) if c["kind"] == "regular" else float(c.get("per_year") or 0) / 12

    open_regular = sorted((c for c in categories if c["kind"] == "regular" and not c["covered_by"]), key=rank, reverse=True)
    uncategorised = sum((b.amount for b in variable if not b.category), Decimal(0))
    variable_total = sum((b.amount for b in variable), Decimal(0))
    return {
        "months": months, "keys": [f"{y}-{m:02d}" for y, m in keys],
        "suggestions": open_regular[:TOP_N],
        "more": open_regular[TOP_N:],
        "irregular": sorted((c for c in categories if c["kind"] == "irregular" and not c["covered_by"]), key=rank, reverse=True),
        "fixed": sorted((c for c in categories if c["kind"] == "fixed"), key=lambda c: float(c["total"]), reverse=True),
        "covered": [c for c in categories if c["covered_by"] and c["kind"] != "fixed"],
        "variable_total": _money(variable_total),
        "uncategorised_total": _money(uncategorised),
        "uncategorised_share": round(float(uncategorised / variable_total), 3) if variable_total else 0.0,
    }


def combined_levels(
    bookings: list[Booking], fixed_journals: set[int], categories: list[str], today: date, months: int,
    period: str = "monthly",
) -> dict[str, Any]:
    """Levels for a budget covering several categories."""
    wanted = set(categories)
    keys = month_keys(today, months)
    rows = [b for b in variable_bookings(bookings, fixed_journals) if b.category in wanted]
    series = monthly_series(rows, keys)
    stats = levels(series)
    if period == "yearly":
        stats.update(yearly_levels(series))
    return {"categories": sorted(wanted, key=str.casefold), "period": period, **stats}


def _budget_monthly_amount(budget: dict[str, Any], limits: list[dict[str, Any]]) -> tuple[Decimal | None, str]:
    """Monthly amount of a budget: its auto-budget, else the average of its limits."""
    a = budget.get("attributes") or {}
    kind = str(a.get("auto_budget_type") or "none")
    period = str(a.get("auto_budget_period") or "")
    amount = _dec(a.get("auto_budget_amount"))
    if kind in ("reset", "rollover", "adjusted") and amount > 0 and period in AUTO_PERIOD_DAYS:
        return (amount * Decimal(str(30.44 / AUTO_PERIOD_DAYS[period]))).quantize(CENT), "auto"
    per_month = []
    for lim in limits:
        la = lim.get("attributes") or {}
        if str(la.get("budget_id")) != str(budget["id"]):
            continue
        try:
            start = date.fromisoformat(str(la.get("start"))[:10])
            end = date.fromisoformat(str(la.get("end"))[:10])
        except ValueError:
            continue
        days = max(1, (end - start).days + 1)
        per_month.append(_dec(la.get("amount")) * Decimal(str(30.44 / days)))
    if per_month:
        return (sum(per_month, Decimal(0)) / len(per_month)).quantize(CENT), "limits"
    return None, "none"


def budget_check(
    budgets: list[dict[str, Any]], limits: list[dict[str, Any]], bookings: list[Booking], today: date, months: int,
) -> list[dict[str, Any]]:
    """Compare every active budget with what was spent on it per month.

    Months before the first booking with the budget do not count — the budget
    probably did not exist yet.
    """
    keys = month_keys(today, months)
    out = []
    for bud in budgets:
        a = bud.get("attributes") or {}
        if not a.get("active", True):
            continue
        bid = int(bud["id"])
        rows = [b for b in bookings if b.budget_id == bid]
        amount, source = _budget_monthly_amount(bud, limits)
        first = min((b.day for b in rows), default=None)
        used_keys = [k for k in keys if first is not None and k >= (first.year, first.month)]
        series = monthly_series(rows, used_keys)
        stats = levels(series) if used_keys else {"months": 0}
        status, suggestion = "ok", None
        if not rows:
            status = "unused"
        elif amount is None:
            status = "no_amount"
        elif len(used_keys) < 3:
            status = "too_new"
        else:
            over = sum(1 for v in series if v > amount)
            p75 = Decimal(stats["p75"])
            if over * 2 >= len(series):
                status, suggestion = "too_low", nice(float(p75), "up")
            elif p75 < amount * Decimal("0.7"):
                status, suggestion = "too_high", nice(float(p75), "up")
            stats["over"] = over
        out.append({
            "id": bid, "name": str(a.get("name") or ""), "amount": str(amount) if amount is not None else None,
            "amount_source": source, "auto_type": str(a.get("auto_budget_type") or "none"),
            "auto_period": str(a.get("auto_budget_period") or ""),
            "status": status, "suggestion": str(suggestion) if suggestion is not None else None, **stats,
        })
    order = {"too_low": 0, "too_high": 1, "unused": 2, "no_amount": 3, "too_new": 4, "ok": 5}
    out.sort(key=lambda r: (order[r["status"]], r["name"].casefold()))
    return out


# ── Rule bodies ──────────────────────────────────────────────────────────────

def _step(kind: str, value: str) -> dict[str, Any]:
    return {"type": kind, "value": value, "active": True, "stop_processing": False}


def rule_range(amount_min: Decimal, amount_max: Decimal) -> tuple[Decimal, Decimal]:
    """The amount range a subscription rule matches: ±10 %, at least ±1."""
    lo = max(Decimal(0), amount_min - max(Decimal(1), amount_min * Decimal("0.1")))
    hi = amount_max + max(Decimal(1), amount_max * Decimal("0.1"))
    return lo, hi


def subscription_rule(group_id: int, name: str, account_id: int, amount_min: Decimal, amount_max: Decimal) -> dict[str, Any]:
    """Link withdrawals to ``account_id`` within the amount range (±10 %, at least ±1) to the subscription."""
    lo, hi = rule_range(amount_min, amount_max)
    return {
        "title": f"Subscription: {name}"[:255], "rule_group_id": group_id, "trigger": "store-journal",
        "strict": True, "active": True, "stop_processing": False,
        "triggers": [
            _step("transaction_type", "withdrawal"), _step("account_id", str(account_id)),
            _step("amount_more", _money(lo)), _step("amount_less", _money(hi)),
        ],
        "actions": [_step("link_to_bill", name)],
    }


def budget_rule(group_id: int, budget: str, category: str) -> dict[str, Any]:
    """Withdrawals in ``category`` without a budget get ``budget``."""
    return {
        "title": f"Budget: {budget} ← {category}"[:255], "rule_group_id": group_id, "trigger": "store-journal",
        "strict": True, "active": True, "stop_processing": False,
        "triggers": [_step("transaction_type", "withdrawal"), _step("category_is", category), _step("has_no_budget", "true")],
        "actions": [_step("set_budget", budget)],
    }



# ── Local updates after a write ──────────────────────────────────────────────
# Reloading two years of bookings takes seconds; after PIQ's own writes the
# cached rows are updated the way the Firefly rule just did it.

def link_subscription(
    bookings: list[Booking], sub_id: int, account_id: int, amount_min: Decimal, amount_max: Decimal, start: date,
) -> list[Booking]:
    lo, hi = rule_range(amount_min, amount_max)
    return [replace(b, subscription_id=sub_id)
            if (b.account_id == account_id and b.day >= start and not b.subscription_id and lo < b.amount < hi) else b
            for b in bookings]


def assign_budget(
    bookings: list[Booking], budget_id: int, categories: set[str], start: date, end: date | None = None,
) -> list[Booking]:
    return [replace(b, budget_id=budget_id)
            if (b.category in categories and start <= b.day and (end is None or b.day <= end) and not b.budget_id) else b
            for b in bookings]
