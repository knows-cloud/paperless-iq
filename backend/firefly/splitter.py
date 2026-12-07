"""Split one or more bank debits over the line items of the orders they paid.

Pure functions, no I/O. All money is ``Decimal`` with two places; every split
plan sums exactly to the debit it belongs to.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal

CENT = Decimal("0.01")
EXACT_TOLERANCE = Decimal("0.02")  # bank vs. shop rounding
_MAX_SEARCH_LINES = 14             # subset-sum search is exponential; orders are small
_MAX_SEARCH_STEPS = 200_000        # hard budget (≈ <1 s) whatever the number of debits

# Deviation codes for "amount charged vs. item sum"
DISCOUNT = "discount"                # 0.85 ≤ ratio < 1
SURCHARGE = "surcharge"              # 1 < ratio ≤ 1.15
LARGE_DEVIATION = "large_deviation"  # anything else
PARTIAL_SHIPMENT = "partial_shipment"
SPLIT_EXACT = "split_shipment_exact"
SPLIT_PARTIAL = "split_shipment_partial"
SPLIT_APPROX = "split_shipment_approx"          # each debit ≈ its items (discount/surcharge per parcel)
SPLIT_PROPORTIONAL = "split_shipment_proportional"
_APPROX_LOW, _APPROX_HIGH = Decimal("0.85"), Decimal("1.15")


@dataclass(frozen=True)
class Line:
    """One order line (quantity × unit price) to be paid by a debit."""

    ref: int          # caller's id (order item id)
    total: Decimal    # line total in the shop's currency


@dataclass
class DebitPlan:
    """Which lines a debit pays and how much of the debit each line gets."""

    amount: Decimal
    allocations: list[tuple[int, Decimal]] = field(default_factory=list)  # (line ref, amount)
    reasons: list[str] = field(default_factory=list)


def to_cents(v: Decimal) -> int:
    return int((v / CENT).to_integral_value())


def allocate(amount: Decimal, weights: list[Decimal]) -> list[Decimal]:
    """Distribute ``amount`` proportionally to ``weights`` (largest remainder).

    The result always sums to ``amount`` exactly. Zero total weight → equal parts.
    """
    if not weights:
        return []
    total_cents = to_cents(amount)
    w = [max(x, Decimal(0)) for x in weights]
    wsum = sum(w)
    if wsum == 0:
        w, wsum = [Decimal(1)] * len(weights), Decimal(len(weights))
    raw = [Decimal(total_cents) * x / wsum for x in w]
    floors = [int(r.to_integral_value(rounding=ROUND_DOWN)) for r in raw]
    rest = total_cents - sum(floors)
    order = sorted(range(len(raw)), key=lambda i: (raw[i] - floors[i], w[i]), reverse=True)
    for i in order[:rest]:
        floors[i] += 1
    return [Decimal(c) * CENT for c in floors]


def classify_deviation(charged: Decimal, item_sum: Decimal) -> str | None:
    """``None`` when the debit equals the item sum (within bank rounding)."""
    if abs(charged - item_sum) <= EXACT_TOLERANCE:
        return None
    if item_sum <= 0:
        return LARGE_DEVIATION
    ratio = charged / item_sum
    if Decimal("0.85") <= ratio < 1:
        return DISCOUNT
    if 1 < ratio <= Decimal("1.15"):
        return SURCHARGE
    return LARGE_DEVIATION


def _assign(lines: list[Line], debits: list[Decimal], allow_unassigned: bool) -> list[int] | None:
    """Assign each line to one debit (index) or -1 so every debit sum matches.

    Depth-first search over lines sorted by size, pruning partial sums that
    overshoot. Returns ``None`` if no exact assignment exists or the order is
    too large to search (line count or step budget exceeded).
    """
    if len(lines) > _MAX_SEARCH_LINES or not debits:
        return None
    tol = to_cents(EXACT_TOLERANCE)
    targets = [to_cents(d) for d in debits]
    cents = [to_cents(ln.total) for ln in lines]
    order = sorted(range(len(lines)), key=lambda i: cents[i], reverse=True)
    sums = [0] * len(debits)
    assign = [-1] * len(lines)
    choices = list(range(len(debits))) + ([-1] if allow_unassigned else [])
    steps = 0

    class _Budget(Exception):
        pass

    def dfs(pos: int) -> bool:
        nonlocal steps
        steps += 1
        if steps > _MAX_SEARCH_STEPS:
            raise _Budget
        if pos == len(order):
            return all(abs(s - t) <= tol for s, t in zip(sums, targets, strict=True))
        i = order[pos]
        for d in choices:
            if d >= 0:
                if sums[d] + cents[i] > targets[d] + tol:
                    continue
                sums[d] += cents[i]
            assign[i] = d
            if dfs(pos + 1):
                return True
            if d >= 0:
                sums[d] -= cents[i]
        assign[i] = -1
        return False

    try:
        return assign if dfs(0) else None
    except _Budget:
        return None


def _assign_approx(lines: list[Line], debits: list[Decimal]) -> list[int] | None:
    """Best assignment of every line to one debit when no exact one exists.

    Minimises the total deviation; accepted only if every debit gets at least
    one line and lies within 0.85–1.15 × its lines (a discount or surcharge per
    parcel). Bounded by the same step budget as the exact search.
    """
    if len(lines) > _MAX_SEARCH_LINES or not debits or len(lines) < len(debits):
        return None
    targets = [to_cents(d) for d in debits]
    cents = [to_cents(ln.total) for ln in lines]
    order = sorted(range(len(lines)), key=lambda i: cents[i], reverse=True)
    sums = [0] * len(debits)
    counts = [0] * len(debits)
    assign = [-1] * len(lines)
    best: list[int] | None = None
    best_cost = None
    steps = 0
    limit = [int(t / _APPROX_LOW) + 1 for t in targets]  # subset sum may not exceed this

    def ok() -> bool:
        for s, t, n in zip(sums, targets, counts, strict=True):
            if n == 0 or s <= 0:
                return False
            ratio = Decimal(t) / Decimal(s)
            if not _APPROX_LOW <= ratio <= _APPROX_HIGH:
                return False
        return True

    def dfs(pos: int) -> None:
        nonlocal best, best_cost, steps
        steps += 1
        if steps > _MAX_SEARCH_STEPS:
            return
        if pos == len(order):
            if ok():
                cost = sum(abs(s - t) for s, t in zip(sums, targets, strict=True))
                if best_cost is None or cost < best_cost:
                    best, best_cost = assign.copy(), cost
            return
        i = order[pos]
        for d in range(len(debits)):
            if sums[d] + cents[i] > limit[d]:
                continue
            sums[d] += cents[i]
            counts[d] += 1
            assign[i] = d
            dfs(pos + 1)
            sums[d] -= cents[i]
            counts[d] -= 1
        assign[i] = -1

    dfs(0)
    return best


def _exact_plan(amount: Decimal, lines: list[Line]) -> DebitPlan:
    amounts = allocate(amount, [ln.total for ln in lines])
    return DebitPlan(amount, [(ln.ref, a) for ln, a in zip(lines, amounts, strict=True)])


def plan_debits(lines: list[Line], debits: list[Decimal]) -> list[DebitPlan]:
    """Split ``debits`` (positive amounts, booking order) over ``lines``.

    * one debit, sum matches → exact
    * one debit, an exact subset matches → that subset (``partial_shipment``:
      the remaining items are presumably charged by a debit not booked yet)
    * one debit otherwise → proportional over all lines with a deviation code
    * several debits → exact partition (``split_shipment_exact``), exact
      partition leaving some lines unpaid (``split_shipment_partial``), closest
      partition within ±15 % per debit (``split_shipment_approx``), or as a last
      resort each debit proportionally over all lines (``split_shipment_proportional``)
    """
    if not debits:
        return []
    paid = [ln for ln in lines if ln.total > 0]
    free = [ln for ln in lines if ln.total <= 0]
    item_sum = sum((ln.total for ln in paid), Decimal(0))

    if len(debits) == 1:
        amount = debits[0]
        dev = classify_deviation(amount, item_sum)
        if dev is None:
            return [_exact_plan(amount, paid)]
        if len(paid) > 1 and amount < item_sum:
            assign = _assign(paid, [amount], allow_unassigned=True)
            if assign is not None:
                subset = [ln for ln, a in zip(paid, assign, strict=True) if a == 0]
                plan = _exact_plan(amount, subset)
                plan.reasons.append(PARTIAL_SHIPMENT)
                return [plan]
        plan = _exact_plan(amount, paid or free)
        plan.reasons.append(dev)
        return [plan]

    for allow_unassigned, code in ((False, SPLIT_EXACT), (True, SPLIT_PARTIAL)):
        assign = _assign(paid, debits, allow_unassigned)
        if assign is not None and all(any(a == d for a in assign) for d in range(len(debits))):
            plans = []
            for d, amount in enumerate(debits):
                subset = [ln for ln, a in zip(paid, assign, strict=True) if a == d]
                plan = _exact_plan(amount, subset)
                plan.reasons.append(code)
                plans.append(plan)
            return plans

    assign = _assign_approx(paid, debits)
    if assign is not None:
        plans = []
        for d, amount in enumerate(debits):
            subset = [ln for ln, a in zip(paid, assign, strict=True) if a == d]
            plan = _exact_plan(amount, subset)
            plan.reasons.append(SPLIT_APPROX)
            plans.append(plan)
        return plans

    plans = []
    for amount in debits:
        plan = _exact_plan(amount, paid or free)
        plan.reasons.append(SPLIT_PROPORTIONAL)
        plans.append(plan)
    return plans
