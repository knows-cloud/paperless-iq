"""Review, approval, apply and revert of split proposals (Steps 5 + 6).

Status flow::

    pending ──approve──▶ approved ──apply──▶ applied ──revert──▶ reverted
       │  ▲                 │                  (failed on error)
     reject│reset          reject
       ▼  │                 ▼
    rejected ◀──────────────┘          failed / reverted ──reset──▶ pending

Only ``apply`` and ``revert`` write to Firefly, both one group at a time, each
with an audit-log entry. ``original_json`` (the full Firefly group before the
change) is stored right before the write so a revert restores it exactly.
"""

from __future__ import annotations

import json
import logging
import math
import secrets
from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.firefly import mapping
from backend.firefly.client import FireflyClient, FireflyError
from backend.models import PaperlessIQConfig
from backend.orm_models import AuditLogORM, FireflyCategoryRuleORM, FireflyProposalORM

logger = logging.getLogger(__name__)

CENT = Decimal("0.01")
SAMPLE_SHARE = 0.05
SAMPLE_MIN, SAMPLE_MAX = 10, 30
MAX_CORRECTIONS = 1  # a sample with more corrections stops bulk approval


class ReviewError(ValueError):
    """User-facing problem (wrong status, missing category …)."""


def _splits(p: FireflyProposalORM) -> list[dict[str, Any]]:
    return json.loads(p.splits_json or "[]")


def _audit(session: AsyncSession, actor: str, action: str, p: FireflyProposalORM, text: str) -> None:
    session.add(AuditLogORM(
        id=str(uuid4()), document_id=0, document_title=f"Firefly #{p.tx_group_id}",
        field_name="_event", previous_value=None, new_value=text[:2000],
        change_source=f"user:{actor}" if actor else "system", action_type=action,
        changed_at=datetime.now(UTC),
    ))


# ── Editing + status changes ─────────────────────────────────────────────────

async def edit_split(session: AsyncSession, proposal_id: int, index: int, category: str) -> FireflyProposalORM:
    """Change one split's category on a pending proposal.

    The first edit remembers what the rule had suggested (``suggested``) so the
    sample review can tell which rule produced the error.
    """
    p = await session.get(FireflyProposalORM, proposal_id)
    if p is None:
        raise ReviewError("Unknown proposal.")
    if p.status != "pending":
        raise ReviewError("Only pending proposals can be edited.")
    category = (category or "").strip()
    if not category or len(category) > 255:
        raise ReviewError("Category must be 1–255 characters.")
    splits = _splits(p)
    if not 0 <= index < len(splits):
        raise ReviewError("Unknown split.")
    s = splits[index]
    if s.get("category") == category:
        return p
    if s.get("category_source") != "edited":
        s["suggested"] = s.get("category")
        s["suggested_source"] = s.get("category_source")
    s["category"] = category
    s["category_source"] = "edited"
    p.splits_json = json.dumps(splits, ensure_ascii=False)
    await session.flush()
    return p


async def _learn(session: AsyncSession, splits: list[dict[str, Any]]) -> int:
    """Edited splits become ``learned`` product (ASIN) rules."""
    n = 0
    for s in splits:
        if s.get("category_source") != "edited" or not s.get("asin"):
            continue
        asin = str(s["asin"]).strip().upper()
        rule = (await session.execute(select(FireflyCategoryRuleORM).where(
            FireflyCategoryRuleORM.kind == "asin", FireflyCategoryRuleORM.pattern == asin,
        ))).scalar_one_or_none()
        if rule is None:
            session.add(FireflyCategoryRuleORM(kind="asin", pattern=asin, firefly_category=s["category"], source="learned"))
        elif rule.firefly_category != s["category"] or rule.source == "llm":
            rule.firefly_category, rule.source = s["category"], "learned"
        n += 1
    return n


PREFIX_LEARN_MIN = 2  # consistent corrections of one shop category path before it becomes a rule


async def _learn_prefixes(session: AsyncSession) -> int:
    """Shop category paths corrected ≥ ``PREFIX_LEARN_MIN`` times, always to the
    same category, become ``learned`` prefix rules. Manual rules are never changed."""
    rows = (await session.execute(select(FireflyProposalORM.splits_json).where(
        FireflyProposalORM.status.in_(("approved", "applied")),
    ))).scalars().all()
    seen: dict[str, Counter[str]] = defaultdict(Counter)
    for raw in rows:
        try:
            splits = json.loads(raw or "[]")
        except ValueError:
            continue
        for sp in splits:
            path = mapping.normalise_path(str(sp.get("shop_category") or ""))
            if sp.get("category_source") == "edited" and path and sp.get("category"):
                seen[path][sp["category"]] += 1
    n = 0
    for path, cats in seen.items():
        if len(cats) != 1:
            continue  # contradicting corrections: leave it to the ASIN rules
        cat, count = next(iter(cats.items()))
        if count < PREFIX_LEARN_MIN:
            continue
        rule = (await session.execute(select(FireflyCategoryRuleORM).where(
            FireflyCategoryRuleORM.kind == "shop_category_prefix", FireflyCategoryRuleORM.pattern == path,
        ))).scalar_one_or_none()
        if rule is None:
            session.add(FireflyCategoryRuleORM(kind="shop_category_prefix", pattern=path, firefly_category=cat, source="learned"))
            n += 1
        elif rule.source != "manual" and (rule.firefly_category != cat or rule.source == "llm"):
            rule.firefly_category, rule.source = cat, "learned"
            n += 1
    return n


_TRANSITIONS = {
    "approve": ({"pending"}, "approved"),
    "reject": ({"pending", "approved"}, "rejected"),
    "reset": ({"rejected", "failed", "reverted", "approved"}, "pending"),
}


def unknown_categories(splits: list[dict[str, Any]], known: set[str] | None) -> list[str]:
    """Split categories that do not exist in Firefly (Firefly would silently create them)."""
    if known is None:
        return []
    return sorted({s["category"] for s in splits if s.get("category") and s["category"] not in known})


async def change_status(
    session: AsyncSession, ids: list[int], action: str, actor: str = "", known_categories: set[str] | None = None,
) -> dict[str, Any]:
    """Approve / reject / reset proposals. Unsuitable ones are skipped with a reason.

    ``known_categories``: Firefly's category names; approving a proposal with
    any other category is refused (typo protection).
    """
    if action not in _TRANSITIONS:
        raise ReviewError(f"Unknown action: {action}")
    allowed, target = _TRANSITIONS[action]
    rows = (await session.execute(select(FireflyProposalORM).where(FireflyProposalORM.id.in_(ids)))).scalars().all()
    changed, learned, skipped = 0, 0, []
    for p in rows:
        if p.status not in allowed:
            skipped.append({"id": p.id, "reason": f"status {p.status}"})
            continue
        splits = _splits(p)
        if action == "approve":
            if any(not s.get("category") for s in splits):
                skipped.append({"id": p.id, "reason": "category missing"})
                continue
            if bad := unknown_categories(splits, known_categories):
                skipped.append({"id": p.id, "reason": f"unknown category: {', '.join(bad)}"})
                continue
            learned += await _learn(session, splits)
        if action == "reset":
            p.error = None
        p.status = target
        _audit(session, actor, f"firefly_{action}", p, f"{action}: {p.description[:200]} {p.amount}")
        changed += 1
    await session.flush()
    if action == "approve" and changed:
        learned += await _learn_prefixes(session)
        await session.flush()
    return {"changed": changed, "learned_rules": learned, "skipped": skipped}


# ── Sampling for bulk approval ───────────────────────────────────────────────

def sample_size(population: int) -> int:
    if population <= 0:
        return 0
    return min(population, max(SAMPLE_MIN, min(SAMPLE_MAX, math.ceil(population * SAMPLE_SHARE))))


async def draw_sample(session: AsyncSession, confidence: str = "high") -> dict[str, Any]:
    """Random sample of the pending, fully categorised proposals of one confidence."""
    rows = (await session.execute(select(FireflyProposalORM).where(
        FireflyProposalORM.status == "pending", FireflyProposalORM.confidence == confidence,
    ))).scalars().all()
    population = [p.id for p in rows if all(s.get("category") for s in _splits(p))]
    rng = secrets.SystemRandom()
    sample = sorted(rng.sample(population, sample_size(len(population))))
    return {"population": sorted(population), "sample": sample}


async def sample_corrections(session: AsyncSession, sample_ids: list[int]) -> list[dict[str, Any]]:
    """Corrected splits in the sample, grouped by the rule that had suggested them."""
    rows = (await session.execute(select(FireflyProposalORM).where(FireflyProposalORM.id.in_(sample_ids)))).scalars().all()
    by_rule: dict[Any, dict[str, Any]] = {}
    for p in rows:
        for s in _splits(p):
            if s.get("category_source") != "edited" or s.get("suggested") == s.get("category"):
                continue
            key = s.get("rule_id") or f"none:{s.get('suggested')}"
            e = by_rule.setdefault(key, {
                "rule_id": s.get("rule_id"), "suggested": s.get("suggested"),
                "suggested_source": s.get("suggested_source"), "proposals": set(), "corrected_to": set(),
                "shop_category": s.get("shop_category") or "",
            })
            e["proposals"].add(p.id)
            e["corrected_to"].add(s["category"])
    out = []
    for e in by_rule.values():
        out.append({**e, "proposals": sorted(e["proposals"]), "corrected_to": sorted(e["corrected_to"])})
    if out:
        ids = [e["rule_id"] for e in out if e["rule_id"]]
        rules = {r.id: r for r in (await session.execute(
            select(FireflyCategoryRuleORM).where(FireflyCategoryRuleORM.id.in_(ids))
        )).scalars().all()}
        for e in out:
            r = rules.get(e["rule_id"])
            e["rule"] = {"id": r.id, "kind": r.kind, "pattern": r.pattern, "category": r.firefly_category, "source": r.source} if r else None
    return out


# ── Apply + revert (write to Firefly) ────────────────────────────────────────

def _money(v: Any) -> Decimal | None:
    try:
        return abs(Decimal(str(v))).quantize(CENT)
    except (InvalidOperation, TypeError, ValueError):
        return None


def _item_note(s: dict[str, Any]) -> str:
    parts = [s.get("title") or ""]
    if s.get("quantity", 1) and int(s.get("quantity", 1)) > 1:
        parts.append(f"Quantity: {s['quantity']}")
    if s.get("asin"):
        parts.append(f"ASIN: {s['asin']}")
    if s.get("order_id"):
        parts.append(f"Order: {s['order_id']}")
    return "\n".join(p for p in parts if p)


def build_apply_body(p: FireflyProposalORM, group: dict[str, Any], prefix: str) -> dict[str, Any]:
    """PUT body that turns the single-split group into one split per item.

    The existing journal is updated in place (keeps external_id and import
    hash, so the bank importer still recognises the booking as a duplicate);
    further items become new splits with the same date and accounts.
    """
    t0 = group["attributes"]["transactions"][0]
    splits = _splits(p)
    shop = next((s.get("shop") for s in splits if s.get("shop")), "") or "shop"
    tags = list(dict.fromkeys([*(t0.get("tags") or []), f"{prefix}:split", f"{prefix}:{shop}"]))
    orig_notes = (t0.get("notes") or "").strip()
    txs = []
    for i, s in enumerate(splits):
        note = _item_note(s)
        tx: dict[str, Any] = {
            "amount": s["amount"], "description": (s.get("title") or p.description)[:255],
            "category_name": s["category"], "tags": tags,
            "notes": f"{note}\n\n{orig_notes}" if i == 0 and orig_notes else note,
        }
        if i == 0:
            tx["transaction_journal_id"] = str(t0["transaction_journal_id"])
        else:
            tx.update({
                "type": t0["type"], "date": t0["date"],
                "source_id": str(t0["source_id"]), "destination_id": str(t0["destination_id"]),
            })
            if t0.get("currency_code"):
                tx["currency_code"] = t0["currency_code"]
        txs.append(tx)
    if p.tx_type == "deposit" and len(txs) == 1:
        txs[0]["description"] = t0.get("description") or txs[0]["description"]
    body: dict[str, Any] = {"apply_rules": False, "fire_webhooks": False, "transactions": txs}
    if len(txs) > 1:
        orders = ", ".join(json.loads(p.order_ids or "[]"))
        body["group_title"] = f"{shop.capitalize()} {orders}"[:255]
    return body


def build_revert_body(original: dict[str, Any]) -> dict[str, Any]:
    """PUT body that restores the original single split (extra splits are dropped)."""
    t0 = original["attributes"]["transactions"][0]
    return {
        "apply_rules": False, "fire_webhooks": False,
        "group_title": original["attributes"].get("group_title") or "",
        "transactions": [{
            "transaction_journal_id": str(t0["transaction_journal_id"]),
            "amount": str(t0["amount"]), "description": t0.get("description") or "",
            "category_name": t0.get("category_name") or "", "tags": t0.get("tags") or [],
            "notes": t0.get("notes") or "",
        }],
    }


def _check_unchanged(p: FireflyProposalORM, group: dict[str, Any], prefix: str) -> str | None:
    txs = (group.get("attributes") or {}).get("transactions") or []
    if len(txs) != 1:
        return "The booking has been split in Firefly in the meantime."
    t0 = txs[0]
    if str(t0.get("transaction_journal_id")) != str(p.journal_id):
        return "The booking was replaced in Firefly."
    if _money(t0.get("amount")) != Decimal(p.amount):
        return "The amount changed in Firefly."
    if f"{prefix}:split" in (t0.get("tags") or []):
        return "The booking is already tagged as split."
    return None


async def apply_proposals(
    session: AsyncSession, client: FireflyClient, config: PaperlessIQConfig,
    ids: list[int] | None = None, actor: str = "",
    progress: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    """Write approved proposals to Firefly, one group at a time; commits per proposal."""
    q = select(FireflyProposalORM).where(FireflyProposalORM.status == "approved")
    if ids:
        q = q.where(FireflyProposalORM.id.in_(ids))
    rows = (await session.execute(q.order_by(FireflyProposalORM.tx_date))).scalars().all()
    stats: dict[str, Any] = {"applied": 0, "failed": 0, "errors": [], "dates": []}
    prefix = config.firefly_tag_prefix
    known = {str((c.get("attributes") or {}).get("name") or "") for c in await client.list_categories()} if rows else set()
    for done, p in enumerate(rows):
        if progress:
            progress(done, len(rows))
        try:
            if bad := unknown_categories(_splits(p), known):
                raise ReviewError(f"Category does not exist in Firefly: {', '.join(bad)}. Create it in Firefly or pick another one.")
            group = await client.get_group(p.tx_group_id)
            problem = _check_unchanged(p, group, prefix)
            if problem:
                raise ReviewError(problem)
            body = build_apply_body(p, group, prefix)
            p.original_json = json.dumps(group, ensure_ascii=False)
            await session.commit()  # snapshot is safe before the write
            result = await client.put_group(p.tx_group_id, body)
            n = len((result.get("attributes") or {}).get("transactions") or [])
            if n != len(body["transactions"]):
                raise ReviewError(f"Firefly returned {n} splits instead of {len(body['transactions'])}.")
            p.status, p.error, p.applied_at = "applied", None, datetime.now(UTC)
            _audit(session, actor, "firefly_apply", p, f"split into {n}: {p.description[:200]} {p.amount}")
            stats["applied"] += 1
            stats["dates"].append(p.tx_date.isoformat())
        except (FireflyError, ReviewError, KeyError) as exc:
            msg = str(exc)[:500] or type(exc).__name__
            p.status, p.error = "failed", msg
            _audit(session, actor, "firefly_apply_failed", p, msg)
            stats["failed"] += 1
            stats["errors"].append({"id": p.id, "error": msg})
        await session.commit()
    return stats


async def revert_proposals(
    session: AsyncSession, client: FireflyClient, config: PaperlessIQConfig,
    ids: list[int] | None = None, actor: str = "",
    progress: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    """Restore applied proposals from their snapshot."""
    # "failed" with a snapshot: the write may have reached Firefly before the error.
    q = select(FireflyProposalORM).where(
        FireflyProposalORM.status.in_(("applied", "failed")), FireflyProposalORM.original_json.is_not(None),
    )
    if ids:
        q = q.where(FireflyProposalORM.id.in_(ids))
    rows = (await session.execute(q)).scalars().all()
    stats = {"reverted": 0, "failed": 0, "errors": []}
    for done, p in enumerate(rows):
        if progress:
            progress(done, len(rows))
        try:
            if not p.original_json:
                raise ReviewError("No snapshot stored for this booking.")
            original = json.loads(p.original_json)
            current = await client.get_group(p.tx_group_id)
            cur_ids = {str(t.get("transaction_journal_id")) for t in (current.get("attributes") or {}).get("transactions") or []}
            if str(p.journal_id) not in cur_ids:
                raise ReviewError("The original split no longer exists in Firefly.")
            result = await client.put_group(p.tx_group_id, build_revert_body(original))
            n = len((result.get("attributes") or {}).get("transactions") or [])
            if n != 1:
                raise ReviewError(f"Firefly still shows {n} splits after the revert.")
            p.status, p.error = "reverted", None
            _audit(session, actor, "firefly_revert", p, f"reverted: {p.description[:200]} {p.amount}")
            stats["reverted"] += 1
        except (FireflyError, ReviewError, KeyError, ValueError) as exc:
            msg = str(exc)[:500] or type(exc).__name__
            p.error = msg
            _audit(session, actor, "firefly_revert_failed", p, msg)
            stats["failed"] += 1
            stats["errors"].append({"id": p.id, "error": msg})
        await session.commit()
    return stats
