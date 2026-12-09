"""Post-import automation (Step 12): description rules, split rules, re-running rule groups.

Rules are matched with plain text operations and fixed-shape patterns built by
PIQ — users never enter regular expressions, so a rule cannot make the server
spin (ReDoS).

* **Description rule** — bookings whose text contains ``contains`` (case-insensitive,
  optionally only for one counterparty) get the text after ``after`` (up to
  ``until``, if given) as their description; the original can go to the notes.
  Typical use: bank texts such as ``mandateref:…,purpose:<text>``.
* **Split rule** — a single-split withdrawal to ``account_id`` whose text matches
  ``template`` (literal text with ``{placeholder}`` amounts, e.g.
  ``Principal {p} Interest {i}``) is split into one part per placeholder with its own
  destination account, category and tags — only if the parts add up exactly.

Every change is logged with the original journal so it can be undone.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.firefly.client import FireflyClient, FireflyError
from backend.firefly.orders import parse_money
from backend.orm_models import FireflyAutomationLogORM, FireflyAutomationRuleORM

KINDS = ("description", "split")
MAX_TEXT = 200
MAX_PARTS = 6
_PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9_]{0,19})\}")
# 1.374,95 · 1 374,95 · 1374,95 · 812.40 · 12 — thousands groups need a separator, otherwise
# plain digits; (?!\d) stops "1374,95" from being read as "137". No nested free-text quantifier.
_AMOUNT = r"(-?(?:\d{1,3}(?:[.,\s]\d{3})+|\d+)(?:[.,]\d{1,2})?)(?!\d)"
CENT = Decimal("0.01")


class AutomationError(ValueError):
    pass


# ── Rule config validation ───────────────────────────────────────────────────

def _text(cfg: dict[str, Any], key: str, required: bool = False) -> str:
    v = " ".join(str(cfg.get(key) or "").split())
    if required and not v:
        raise AutomationError(f"{key} is required.")
    if len(v) > MAX_TEXT:
        raise AutomationError(f"{key} is too long (max {MAX_TEXT}).")
    return v


def _int_or_none(v: Any) -> int | None:
    if v in (None, "", 0):
        return None
    try:
        return int(v)
    except (TypeError, ValueError) as exc:
        raise AutomationError("Account ids must be numbers.") from exc


def validate_config(kind: str, cfg: dict[str, Any]) -> dict[str, Any]:
    if kind == "description":
        return {
            "account_id": _int_or_none(cfg.get("account_id")),
            "contains": _text(cfg, "contains", required=True),
            "after": _text(cfg, "after"),
            "until": _text(cfg, "until"),
            "original_to_notes": bool(cfg.get("original_to_notes", True)),
        }
    if kind == "split":
        template = _text(cfg, "template", required=True)
        names = _PLACEHOLDER.findall(template)
        if len(names) < 2 or len(set(names)) != len(names) or len(names) > MAX_PARTS:
            raise AutomationError(f"The text pattern needs 2–{MAX_PARTS} different {{placeholders}}.")
        # Text between two placeholders must contain a letter: an amount can never match
        # it, so neighbouring amount groups cannot overlap (keeps matching linear).
        for between in _PLACEHOLDER.split(template)[2:-1:2]:
            if not re.search(r"[^\W\d_]", between):
                raise AutomationError("Placeholders must be separated by a word (e.g. “Interest”).")
        account_id = _int_or_none(cfg.get("account_id"))
        if account_id is None:
            raise AutomationError("A split rule needs the counterparty account.")
        parts = []
        for p in cfg.get("parts") or []:
            amount = str(p.get("amount") or "")
            if amount not in names:
                raise AutomationError(f"Part amount {{{amount}}} is not a placeholder of the text pattern.")
            parts.append({
                "amount": amount,
                "destination_id": _int_or_none(p.get("destination_id")) or account_id,
                "category": _text(p, "category"),
                "tags": [t for t in dict.fromkeys(" ".join(str(x).split()) for x in p.get("tags") or []) if t][:10],
                "description": _text(p, "description"),
            })
        if sorted(p["amount"] for p in parts) != sorted(names):
            raise AutomationError("Every placeholder needs exactly one part.")
        return {"account_id": account_id, "template": template, "parts": parts}
    raise AutomationError(f"Unknown rule kind: {kind}")


def template_regex(template: str) -> re.Pattern[str]:
    """Literal text (whitespace-tolerant, case-insensitive) with amount groups."""
    out, pos = [], 0
    for m in _PLACEHOLDER.finditer(template):
        out.append(r"\s*".join(re.escape(w) for w in template[pos:m.start()].split(" ")))
        out.append(f"(?P<{m.group(1)}>{_AMOUNT})")
        pos = m.end()
    out.append(r"\s*".join(re.escape(w) for w in template[pos:].split(" ")))
    return re.compile("".join(out), re.IGNORECASE)


# ── Re-running Firefly rule groups ───────────────────────────────────────────

# Rule actions that change the booking again on every run (text appended twice,
# accounts flipped back, piggy bank topped up twice). Groups holding one are not
# re-run automatically.
NON_REPEATABLE_ACTIONS = frozenset({
    "append_description", "prepend_description", "append_notes", "prepend_notes",
    "append_descr_to_notes", "append_notes_to_descr", "move_descr_to_notes", "move_notes_to_descr",
    "switch_accounts", "update_piggy",
})


def non_repeatable(rules: list[dict[str, Any]]) -> list[str]:
    """Titles of active rules whose actions must not run twice."""
    out = []
    for r in rules:
        a = r.get("attributes") or {}
        if a.get("active", True) is False:
            continue
        if any((x.get("type") or "") in NON_REPEATABLE_ACTIONS for x in a.get("actions") or []):
            out.append(str(a.get("title") or r.get("id")))
    return out


# ── Matching ─────────────────────────────────────────────────────────────────

def _counterparty_id(tx: dict[str, Any]) -> int | None:
    raw = tx.get("destination_id") if tx.get("type") == "withdrawal" else tx.get("source_id")
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def describe(cfg: dict[str, Any], tx: dict[str, Any]) -> str | None:
    """New description for a journal, or None if the rule does not apply."""
    if cfg["account_id"] and _counterparty_id(tx) != cfg["account_id"]:
        return None
    desc = str(tx.get("description") or "")
    if cfg["contains"].casefold() not in desc.casefold():
        return None
    text = desc
    if cfg["after"]:
        i = desc.casefold().find(cfg["after"].casefold())
        if i < 0:
            return None
        text = desc[i + len(cfg["after"]):]
    if cfg["until"]:
        j = text.casefold().find(cfg["until"].casefold())
        if j >= 0:
            text = text[:j]
    text = " ".join(text.split())[:1000]
    return text if text and text != desc else None


@dataclass
class SplitPlan:
    parts: list[tuple[dict[str, Any], Decimal]]


def plan_split(cfg: dict[str, Any], group: dict[str, Any], rx: re.Pattern[str]) -> SplitPlan | str | None:
    """Parts for a matching group, a reason string when it matches but cannot be split, else None."""
    splits = (group.get("attributes") or {}).get("transactions") or []
    if len(splits) != 1:
        return None
    tx = splits[0]
    if tx.get("type") != "withdrawal" or _counterparty_id(tx) != cfg["account_id"]:
        return None
    text = f"{tx.get('description') or ''}\n{tx.get('notes') or ''}"
    return split_text(cfg, rx, text, abs(Decimal(str(tx.get("amount") or "0"))))


def split_text(cfg: dict[str, Any], rx: re.Pattern[str], text: str, amount: Decimal) -> SplitPlan | str | None:
    """Parts for a booking text and amount (also used to try a rule on sample text)."""
    m = rx.search(text[:4000])
    if not m:
        return None
    total = abs(amount).quantize(CENT)
    parts = []
    for p in cfg["parts"]:
        v = parse_money(m.group(p["amount"]))
        if v is None or v <= 0:
            return f"amount {{{p['amount']}}} not readable"
        parts.append((p, v))
    if sum(v for _p, v in parts) != total:
        return f"parts add up to {sum(v for _p, v in parts)}, booking is {total}"
    return SplitPlan(parts)


def split_body(group: dict[str, Any], plan: SplitPlan, marker_tag: str) -> dict[str, Any]:
    t0 = group["attributes"]["transactions"][0]
    base_tags = list(t0.get("tags") or [])
    txs = []
    for i, (p, amount) in enumerate(plan.parts):
        tags = list(dict.fromkeys([*base_tags, *p["tags"], marker_tag]))
        tx: dict[str, Any] = {
            "amount": str(amount), "destination_id": str(p["destination_id"]),
            "description": (p["description"] or t0.get("description") or "")[:255], "tags": tags,
        }
        if p["category"]:
            tx["category_name"] = p["category"]
        if i == 0:
            tx["transaction_journal_id"] = str(t0["transaction_journal_id"])  # keeps external id / import hash
        else:
            tx.update({"type": "withdrawal", "date": t0["date"], "source_id": str(t0["source_id"])})
            if t0.get("currency_code"):
                tx["currency_code"] = t0["currency_code"]
        txs.append(tx)
    return {"apply_rules": False, "fire_webhooks": False, "transactions": txs,
            "group_title": (t0.get("description") or "")[:255]}


def revert_body(original: dict[str, Any]) -> dict[str, Any]:
    """Restore the logged journal(s); journals added by a split are dropped by Firefly."""
    attrs = original["attributes"]
    txs = []
    for t in attrs["transactions"]:
        txs.append({
            "transaction_journal_id": str(t["transaction_journal_id"]),
            "amount": str(t["amount"]), "description": t.get("description") or "",
            "source_id": str(t["source_id"]), "destination_id": str(t["destination_id"]),
            "category_name": t.get("category_name") or "", "tags": t.get("tags") or [],
            "notes": t.get("notes") or "",
        })
    body: dict[str, Any] = {"apply_rules": False, "fire_webhooks": False, "transactions": txs}
    if len(txs) > 1 or attrs.get("group_title"):
        body["group_title"] = attrs.get("group_title") or txs[0]["description"]
    return body


# ── Running ──────────────────────────────────────────────────────────────────

def rule_dict(r: FireflyAutomationRuleORM) -> dict[str, Any]:
    return {"id": r.id, "kind": r.kind, "name": r.name, "active": r.active,
            "config": json.loads(r.config or "{}"),
            "last_run_at": r.last_run_at.isoformat() if r.last_run_at else None}


async def active_rules(session: AsyncSession, kind: str, rule_id: int | None = None) -> list[FireflyAutomationRuleORM]:
    q = select(FireflyAutomationRuleORM).where(FireflyAutomationRuleORM.kind == kind)
    q = q.where(FireflyAutomationRuleORM.id == rule_id) if rule_id else q.where(FireflyAutomationRuleORM.active.is_(True))
    return list((await session.execute(q.order_by(FireflyAutomationRuleORM.id))).scalars().all())


async def _groups(client: FireflyClient, days: int, today: date | None = None) -> list[dict[str, Any]]:
    end = today or datetime.now(UTC).date()
    start = (end - timedelta(days=max(1, min(days, 400)))).isoformat()
    out: list[dict[str, Any]] = []
    for kind in ("withdrawal", "deposit"):
        out += await client.list_transactions(start, end.isoformat(), kind)
    return out


def _log(session: AsyncSession, rule: FireflyAutomationRuleORM, group: dict[str, Any], summary: str,
         status: str = "applied", error: str | None = None) -> None:
    session.add(FireflyAutomationLogORM(
        rule_id=rule.id, kind=rule.kind, rule_name=rule.name, tx_group_id=int(group["id"]),
        original_json=json.dumps(group), summary=summary[:1000], status=status, error=error,
    ))


async def run_rules(
    session: AsyncSession, client: FireflyClient, kind: str, days: int, dry_run: bool,
    tag_prefix: str = "piq", rule_id: int | None = None, groups: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Apply (or preview) all active rules of one kind to the last ``days`` days."""
    rules = await active_rules(session, kind, rule_id)
    if not rules:
        return {"kind": kind, "changes": [], "skipped": [], "failed": []}
    groups = groups if groups is not None else await _groups(client, days)
    changes, skipped, failed = [], [], []
    for rule in rules:
        cfg = json.loads(rule.config or "{}")
        rx = template_regex(cfg["template"]) if kind == "split" else None
        for g in groups:
            attrs = g.get("attributes") or {}
            try:
                if kind == "description":
                    body_txs, items = [], []
                    for tx in attrs.get("transactions") or []:
                        new = describe(cfg, tx)
                        entry: dict[str, Any] = {"transaction_journal_id": str(tx["transaction_journal_id"])}
                        if new:
                            entry["description"] = new
                            if cfg["original_to_notes"]:
                                old_notes = (tx.get("notes") or "").strip()
                                orig = str(tx.get("description") or "")
                                entry["notes"] = orig if not old_notes else (
                                    old_notes if orig in old_notes else f"{old_notes}\n\n{orig}")
                            items.append({"before": tx.get("description"), "after": new})
                        body_txs.append(entry)
                    if not items:
                        continue
                    change = {"rule": rule.name, "group_id": int(g["id"]), "date": str(attrs["transactions"][0].get("date", ""))[:10],
                              "items": items}
                    if not dry_run:
                        body: dict[str, Any] = {"apply_rules": False, "fire_webhooks": False, "transactions": body_txs}
                        if len(body_txs) > 1:
                            body["group_title"] = attrs.get("group_title") or items[0]["after"]
                        await client.put_group(g["id"], body)
                        _log(session, rule, g, f"{items[0]['before']!s:.80} → {items[0]['after']!s:.80}")
                        await session.commit()
                    changes.append(change)
                else:
                    plan = plan_split(cfg, g, rx)  # type: ignore[arg-type]
                    if plan is None:
                        continue
                    t0 = attrs["transactions"][0]
                    if isinstance(plan, str):
                        skipped.append({"rule": rule.name, "group_id": int(g["id"]), "reason": plan,
                                        "description": str(t0.get("description") or "")[:120]})
                        continue
                    change = {"rule": rule.name, "group_id": int(g["id"]), "date": str(t0.get("date", ""))[:10],
                              "description": str(t0.get("description") or "")[:120], "amount": str(t0.get("amount")),
                              "parts": [{"amount": str(v), "destination_id": p["destination_id"],
                                         "category": p["category"]} for p, v in plan.parts]}
                    if not dry_run:
                        await client.put_group(g["id"], split_body(g, plan, f"{tag_prefix}:split-rule"))
                        _log(session, rule, g, " + ".join(str(v) for _p, v in plan.parts))
                        await session.commit()
                    changes.append(change)
            except FireflyError as exc:
                failed.append({"rule": rule.name, "group_id": int(g["id"]), "error": exc.generic})
        if not dry_run:
            rule.last_run_at = datetime.now(UTC)
    if not dry_run:
        await session.commit()
    return {"kind": kind, "changes": changes, "skipped": skipped, "failed": failed}


async def revert(session: AsyncSession, client: FireflyClient, log_id: int) -> FireflyAutomationLogORM:
    entry = await session.get(FireflyAutomationLogORM, log_id)
    if entry is None or entry.status != "applied":
        raise AutomationError("Only applied changes can be undone.")
    original = json.loads(entry.original_json)
    await client.put_group(entry.tx_group_id, revert_body(original))
    entry.status, entry.reverted_at = "reverted", datetime.now(UTC)
    await session.commit()
    return entry


def log_dict(e: FireflyAutomationLogORM) -> dict[str, Any]:
    return {"id": e.id, "rule_id": e.rule_id, "rule_name": e.rule_name, "kind": e.kind, "group_id": e.tx_group_id,
            "summary": e.summary, "status": e.status, "error": e.error,
            "created_at": e.created_at.isoformat() if e.created_at else None,
            "reverted_at": e.reverted_at.isoformat() if e.reverted_at else None}
