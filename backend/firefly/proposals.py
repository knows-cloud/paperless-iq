"""Build split proposals: match uploaded orders to Firefly transactions.

Read-only towards Firefly — nothing here writes to Firefly. Proposals are
stored in ``firefly_proposals``; applying them is a separate, approved step.
"""

from __future__ import annotations

import dataclasses
import json
import re
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, cast
from zoneinfo import ZoneInfo

from sqlalchemy import CursorResult, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.firefly import mapping, splitter
from backend.firefly.client import FireflyClient
from backend.firefly.matcher import BankTx, components, parse_group
from backend.models import PaperlessIQConfig
from backend.orm_models import (
    FireflyCategoryRuleORM,
    FireflyOrderItemORM,
    FireflyProposalORM,
    FireflyShopProfileORM,
)

# Reason codes (beyond the splitter's deviation codes)
MULTI_ORDER = "multi_order"
LLM_CATEGORY = "llm_category"
UNMAPPED = "unmapped_category"
REFUND = "refund"

_LOW = {splitter.LARGE_DEVIATION, UNMAPPED}
_MEDIUM = {
    LLM_CATEGORY, splitter.SURCHARGE, splitter.PARTIAL_SHIPMENT, splitter.SPLIT_EXACT,
    splitter.SPLIT_PARTIAL, splitter.SPLIT_APPROX, splitter.SPLIT_PROPORTIONAL, MULTI_ORDER,
}
CONFIDENCES = ("high", "medium", "low")
_FETCH_BEFORE = timedelta(days=7)   # bank booking a few days before the export date (time zones, pre-orders)
_FETCH_AFTER = timedelta(days=90)   # late shipments and refunds
_MAX_UNMATCHED = 200


def confidence(reasons: list[str]) -> str:
    if _LOW & set(reasons):
        return "low"
    if _MEDIUM & set(reasons):
        return "medium"
    return "high"


async def load_rules(session: AsyncSession) -> list[mapping.Rule]:
    rows = (await session.execute(select(FireflyCategoryRuleORM))).scalars().all()
    return [mapping.Rule(r.id, r.kind, r.pattern, r.firefly_category, r.source) for r in rows]


def _item(row: FireflyOrderItemORM) -> mapping.Item:
    return mapping.Item(asin=row.asin, title=row.title, shop_category=row.shop_category)


def _line_total(row: FireflyOrderItemORM) -> Decimal:
    return (Decimal(row.unit_price) * row.quantity).quantize(splitter.CENT)


def _split(row: FireflyOrderItemORM, amount: Decimal, rule: mapping.Rule | None, shop: str = "") -> dict[str, Any]:
    return {
        "shop": shop,
        "item_id": row.id,
        "title": row.title[:255],
        "amount": str(amount),
        "category": rule.category if rule else None,
        "category_source": rule.source if rule else "unmapped",
        "rule_id": rule.id if rule else None,
        "order_id": row.order_id,
        "asin": row.asin,
        "shop_category": row.shop_category,
        "quantity": row.quantity,
    }


def _category_reasons(splits: list[dict[str, Any]]) -> list[str]:
    out = []
    if any(s["category_source"] == "llm" for s in splits):
        out.append(LLM_CATEGORY)
    if any(s["category"] is None for s in splits):
        out.append(UNMAPPED)
    return out


async def _fetch_bank(
    client: FireflyClient, start: date, end: date, pattern: re.Pattern[str], tz: ZoneInfo,
) -> list[BankTx]:
    txs = []
    for tx_type in ("withdrawal", "deposit"):
        for g in await client.list_transactions(start.isoformat(), end.isoformat(), tx_type):
            tx = parse_group(g, pattern, tz)
            if tx is not None and tx.tx_type in ("withdrawal", "deposit"):
                txs.append(tx)
    return txs


async def _map_items(
    session: AsyncSession, rows: list[FireflyOrderItemORM], client: FireflyClient, llm: Any | None,
) -> tuple[dict[int, mapping.Rule | None], dict[str, int]]:
    """Rule per item id; unmapped items go to the LLM (if given) and become ``llm`` rules."""
    rules = mapping.RuleSet(await load_rules(session))
    result = {r.id: rules.match(_item(r)) for r in rows}
    stats = {"llm_queries": 0, "llm_rules_created": 0}
    unmapped = [r for r in rows if result[r.id] is None]
    if not unmapped or llm is None:
        return result, stats

    categories = [str((c.get("attributes") or {}).get("name") or "") for c in await client.list_categories()]
    categories = [c for c in categories if c]
    queries = mapping.build_queries([_item(r) for r in unmapped])
    stats["llm_queries"] = len(queries)
    examples = [
        (r.pattern, r.category) for r in await load_rules(session)
        if r.source in ("manual", "learned") and r.kind != "asin"
    ]
    answers = await mapping.llm_classify(llm, categories, queries, examples)
    existing = {(r.kind, r.pattern) for r in await load_rules(session)}
    for key, category in answers.items():
        kind, pattern = ("asin", key.removeprefix("asin:")) if key.startswith("asin:") else ("shop_category_prefix", key)
        if (kind, pattern) in existing:
            continue
        session.add(FireflyCategoryRuleORM(kind=kind, pattern=pattern, firefly_category=category, source="llm"))
        existing.add((kind, pattern))
        stats["llm_rules_created"] += 1
    await session.flush()
    rules = mapping.RuleSet(await load_rules(session))
    for r in unmapped:
        result[r.id] = rules.match(_item(r))
    return result, stats


async def run_matching(
    session: AsyncSession,
    client: FireflyClient,
    config: PaperlessIQConfig,
    llm: Any | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """Recompute proposals for all uploaded orders. Returns run statistics.

    Proposals that are no longer ``pending`` (approved, applied, rejected …)
    are never touched. Caller commits.
    """
    rows = list((await session.execute(select(FireflyOrderItemORM))).scalars().all())
    stats: dict[str, Any] = {
        "orders_total": 0, "orders_matched": 0, "transactions_matched": 0,
        "proposals_created": 0, "proposals_updated": 0, "proposals_kept": 0,
        "skipped_already_split": 0, "refunds_unmatched": 0,
        "by_confidence": dict.fromkeys(CONFIDENCES, 0),
        "llm_queries": 0, "llm_rules_created": 0, "proposals_removed": 0, "unmatched_orders": [],
    }
    if not rows:
        removed = await session.execute(delete(FireflyProposalORM).where(FireflyProposalORM.status == "pending"))
        stats["proposals_removed"] = cast(CursorResult[Any], removed).rowcount or 0
        return stats

    by_order: dict[str, list[FireflyOrderItemORM]] = defaultdict(list)
    for r in rows:
        by_order[r.order_id].append(r)
    stats["orders_total"] = len(by_order)

    tz = ZoneInfo(config.firefly_timezone)
    pattern = re.compile(config.firefly_order_regex)
    today = today or date.today()
    start = min(r.order_date for r in rows) - _FETCH_BEFORE
    end = min(max(r.order_date for r in rows) + _FETCH_AFTER, today)
    bank = await _fetch_bank(client, start, end, pattern, tz)

    split_tag = f"{config.firefly_tag_prefix}:split"
    relevant: list[BankTx] = []
    for tx in bank:
        known = tuple(o for o in tx.order_ids if o in by_order)
        if not known:
            continue
        if tx.split_count > 1 or split_tag in tx.tags:
            stats["skipped_already_split"] += 1
            continue
        relevant.append(dataclasses.replace(tx, order_ids=known))
    matched_orders = {o for tx in relevant for o in tx.order_ids}
    stats["orders_matched"] = len(matched_orders)
    stats["transactions_matched"] = len(relevant)
    stats["unmatched_orders"] = sorted(
        ({
            "order_id": oid, "order_date": items[0].order_date.isoformat(),
            "total": str(sum((_line_total(i) for i in items), Decimal(0))),
            "items": len(items), "profile_id": items[0].profile_id,
        } for oid, items in by_order.items() if oid not in matched_orders),
        key=lambda x: x["order_date"], reverse=True,
    )[:_MAX_UNMATCHED]

    item_rows = [r for o in matched_orders for r in by_order[o]]
    rule_of, llm_stats = await _map_items(session, item_rows, client, llm)
    stats.update(llm_stats)
    item_by_id = {r.id: r for r in item_rows}
    shops = dict((await session.execute(select(FireflyShopProfileORM.id, FireflyShopProfileORM.shop))).all())

    existing = {
        p.tx_group_id: p for p in (await session.execute(
            select(FireflyProposalORM).where(FireflyProposalORM.tx_group_id.in_([t.group_id for t in relevant]))
        )).scalars().all()
    }

    touched: set[int] = set()

    def upsert(tx: BankTx, splits: list[dict[str, Any]], reasons: list[str]) -> None:
        conf = confidence(reasons)
        values = {
            "journal_id": tx.journal_id, "tx_type": tx.tx_type, "tx_date": tx.date,
            "amount": str(tx.amount), "currency": tx.currency, "description": tx.description[:2000],
            "counterparty": tx.counterparty[:255], "confidence": conf,
            "reasons": json.dumps(sorted(set(reasons))), "order_ids": json.dumps(list(tx.order_ids)),
            "splits_json": json.dumps(splits, ensure_ascii=False),
        }
        touched.add(tx.group_id)
        p = existing.get(tx.group_id)
        if p is None:
            session.add(FireflyProposalORM(tx_group_id=tx.group_id, status="pending", **values))
            stats["proposals_created"] += 1
        else:
            for k, v in values.items():
                setattr(p, k, v)
            stats["proposals_updated"] += 1
        stats["by_confidence"][conf] += 1

    def editable(tx: BankTx) -> bool:
        p = existing.get(tx.group_id)
        if p is not None and p.status != "pending":
            stats["proposals_kept"] += 1
            return False
        return True

    debits = [t for t in relevant if t.tx_type == "withdrawal"]
    for orders, txs in components(debits):
        lines = [
            splitter.Line(r.id, _line_total(r))
            for o in orders for r in sorted(by_order[o], key=lambda x: x.id)
        ]
        plans = splitter.plan_debits(lines, [t.amount for t in txs])
        for tx, plan in zip(txs, plans, strict=True):
            if not editable(tx):
                continue
            splits = [
                _split(item_by_id[ref], amount, rule_of.get(ref), shops.get(item_by_id[ref].profile_id, ""))
                for ref, amount in plan.allocations if amount > 0
            ]
            if not splits:
                continue
            reasons = [*plan.reasons, *_category_reasons(splits)]
            if len(orders) > 1:
                reasons.append(MULTI_ORDER)
            upsert(tx, splits, reasons)

    for tx in (t for t in relevant if t.tx_type == "deposit"):
        if not editable(tx):
            continue
        candidates = [
            r for o in tx.order_ids for r in by_order[o]
            if _line_total(r) == tx.amount or Decimal(r.unit_price) == tx.amount
        ]
        rules = {rule_of.get(r.id) for r in candidates}
        if not candidates or len({ru.category if ru else None for ru in rules}) != 1 or None in rules:
            stats["refunds_unmatched"] += 1
            continue
        split = _split(candidates[0], tx.amount, rule_of.get(candidates[0].id), shops.get(candidates[0].profile_id, ""))
        upsert(tx, [split], [REFUND, *_category_reasons([split])])

    # Pending proposals that this run no longer produces (upload deleted, booking
    # changed in Firefly …) would otherwise linger with stale data.
    stale = delete(FireflyProposalORM).where(FireflyProposalORM.status == "pending")
    if touched:
        stale = stale.where(FireflyProposalORM.tx_group_id.not_in(touched))
    stats["proposals_removed"] = cast(CursorResult[Any], await session.execute(stale)).rowcount or 0
    await session.flush()
    return stats


def proposal_dict(p: FireflyProposalORM) -> dict[str, Any]:
    return {
        "id": p.id, "tx_group_id": p.tx_group_id, "tx_type": p.tx_type,
        "tx_date": p.tx_date.isoformat(), "amount": p.amount, "currency": p.currency,
        "description": p.description, "counterparty": p.counterparty,
        "status": p.status, "confidence": p.confidence,
        "reasons": json.loads(p.reasons or "[]"), "order_ids": json.loads(p.order_ids or "[]"),
        "splits": json.loads(p.splits_json or "[]"), "error": p.error,
        "applied_at": p.applied_at.isoformat() if p.applied_at else None,
        "revertible": p.original_json is not None and p.status in ("applied", "failed"),
        "updated_at": p.updated_at.isoformat() if p.updated_at else None,
    }


async def proposals_by_ids(session: AsyncSession, ids: list[int]) -> list[dict[str, Any]]:
    rows = (await session.execute(
        select(FireflyProposalORM).where(FireflyProposalORM.id.in_(ids)).order_by(FireflyProposalORM.tx_date.desc())
    )).scalars().all()
    return [proposal_dict(p) for p in rows]


async def list_proposals(
    session: AsyncSession, status: str | None = None, confidence_: str | None = None,
    limit: int = 200, offset: int = 0,
) -> dict[str, Any]:
    q = select(FireflyProposalORM)
    if status:
        q = q.where(FireflyProposalORM.status == status)
    if confidence_:
        q = q.where(FireflyProposalORM.confidence == confidence_)
    total = (await session.execute(select(func.count()).select_from(q.subquery()))).scalar_one()
    rows = (await session.execute(
        q.order_by(FireflyProposalORM.tx_date.desc(), FireflyProposalORM.id.desc()).limit(limit).offset(offset)
    )).scalars().all()
    counts = Counter()
    for st, conf, n in (await session.execute(
        select(FireflyProposalORM.status, FireflyProposalORM.confidence, func.count())
        .group_by(FireflyProposalORM.status, FireflyProposalORM.confidence)
    )).all():
        counts[f"{st}:{conf}"] = int(n)
    return {"total": int(total), "items": [proposal_dict(p) for p in rows], "counts": dict(counts)}


# ── Category rules ───────────────────────────────────────────────────────────

class RuleError(ValueError):
    """User-facing rule validation problem."""


def rule_dict(r: FireflyCategoryRuleORM, items: int = 0) -> dict[str, Any]:
    return {
        "id": r.id, "kind": r.kind, "pattern": r.pattern, "category": r.firefly_category,
        "source": r.source, "items": items,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


async def list_rules(session: AsyncSession) -> list[dict[str, Any]]:
    """All rules with the number of uploaded items each one currently decides."""
    rows = list((await session.execute(select(FireflyCategoryRuleORM))).scalars().all())
    rules = mapping.RuleSet([mapping.Rule(r.id, r.kind, r.pattern, r.firefly_category, r.source) for r in rows])
    hits: Counter[int] = Counter()
    for asin, title, cat in (await session.execute(
        select(FireflyOrderItemORM.asin, FireflyOrderItemORM.title, FireflyOrderItemORM.shop_category)
    )).all():
        if (m := rules.match(mapping.Item(asin, title, cat))) is not None:
            hits[m.id] += 1
    out = [rule_dict(r, hits[r.id]) for r in rows]
    out.sort(key=lambda d: (-d["items"], d["pattern"].casefold()))
    return out


def _clean_rule(kind: str, pattern: str, category: str) -> tuple[str, str, str]:
    if kind not in mapping.KINDS:
        raise RuleError(f"Unknown rule type: {kind}")
    pattern = (pattern or "").strip()
    if kind == "shop_category_prefix":
        pattern = mapping.normalise_path(pattern)
    elif kind == "asin":
        pattern = pattern.upper()
    category = (category or "").strip()
    if not pattern or len(pattern) > 500:
        raise RuleError("Pattern must be 1–500 characters.")
    if not category or len(category) > 255:
        raise RuleError("Category must be 1–255 characters.")
    return kind, pattern, category


async def create_rule(session: AsyncSession, kind: str, pattern: str, category: str) -> FireflyCategoryRuleORM:
    kind, pattern, category = _clean_rule(kind, pattern, category)
    exists = (await session.execute(select(FireflyCategoryRuleORM).where(
        FireflyCategoryRuleORM.kind == kind, FireflyCategoryRuleORM.pattern == pattern,
    ))).scalar_one_or_none()
    if exists is not None:
        raise RuleError("A rule with this pattern already exists.")
    r = FireflyCategoryRuleORM(kind=kind, pattern=pattern, firefly_category=category, source="manual")
    session.add(r)
    await session.flush()
    return r


async def update_rule(session: AsyncSession, rule_id: int, category: str) -> FireflyCategoryRuleORM:
    """Change a rule's category. Any edit (also confirming an LLM rule) makes it ``manual``."""
    r = await session.get(FireflyCategoryRuleORM, rule_id)
    if r is None:
        raise RuleError("Unknown rule.")
    _, _, category = _clean_rule(r.kind, r.pattern, category)
    r.firefly_category = category
    r.source = "manual"
    await session.flush()
    return r


async def delete_rule(session: AsyncSession, rule_id: int) -> None:
    await session.execute(delete(FireflyCategoryRuleORM).where(FireflyCategoryRuleORM.id == rule_id))


async def confirm_rules(session: AsyncSession, rule_ids: list[int]) -> int:
    """Mark the given LLM rules as confirmed (``manual``). Other sources are left alone."""
    if not rule_ids:
        return 0
    rows = (await session.execute(select(FireflyCategoryRuleORM).where(
        FireflyCategoryRuleORM.id.in_(rule_ids), FireflyCategoryRuleORM.source == "llm",
    ))).scalars().all()
    for r in rows:
        r.source = "manual"
    await session.flush()
    return len(rows)
