"""Counterparty → category mapping, stored as Firefly rules (Step 8).

Firefly is the source of truth. PIQ owns one rule group (setting
``firefly_counterparty_group``) with one rule per (category, tags):

    triggers  has_no_category  AND  account_id = id1,id2,…   (strict)
    actions   set_category <category>, add_tag <tag> …

A rule only fires while a transaction has no category, so manual categories and
rules in earlier groups win. ``account_id`` trigger values are limited to 255
characters; longer ID lists spill into "<category> (2)", "(3)" … — the same
layout the previous hand-maintained script produced, so taking over its group
keeps every rule title stable.

Rules in the group that do not have this exact shape are "foreign": they are
reported and never touched.
"""

from __future__ import annotations

import csv
import io
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.firefly.aliases import csv_unescape, parse_notes
from backend.firefly.client import FireflyClient, FireflyError
from backend.orm_models import AuditLogORM, FireflyCounterpartyIgnoreORM

logger = logging.getLogger(__name__)

_MAX_TRIGGER = 250  # Firefly limit is 255 characters per trigger value
GROUP_DESCRIPTION = "Managed by Paperless IQ (Firefly → Counterparties). Edits made here are overwritten."


class CounterpartyError(ValueError):
    """User-facing problem (unknown category, bad CSV, …)."""


@dataclass(frozen=True)
class Assignment:
    category: str
    tags: tuple[str, ...] = ()


@dataclass
class RuleState:
    group_id: int | None
    mapping: dict[int, Assignment]
    rules: list[dict[str, Any]]   # raw Firefly rules of the group
    foreign: list[str]            # titles of rules PIQ does not manage


def norm_tags(tags: Any) -> tuple[str, ...]:
    """Tags as a sorted, de-duplicated tuple (input: list or space-separated string)."""
    if isinstance(tags, str):
        tags = tags.split()
    return tuple(sorted({str(t).strip() for t in tags or [] if str(t).strip()}))


def parse_rule(rule: dict[str, Any]) -> tuple[list[int], Assignment] | None:
    """``(account_ids, assignment)`` for a rule PIQ manages, else ``None``."""
    a = rule.get("attributes") or {}
    triggers = [t for t in a.get("triggers") or [] if t.get("active", True)]
    actions = [x for x in a.get("actions") or [] if x.get("active", True)]
    kinds = sorted(t.get("type") for t in triggers)
    if kinds != ["account_id", "has_no_category"] or any(t.get("prohibited") for t in triggers):
        return None
    ids_raw = next(str(t.get("value") or "") for t in triggers if t.get("type") == "account_id")
    try:
        ids = [int(x) for x in ids_raw.split(",") if x.strip()]
    except ValueError:
        return None
    cats = [str(x.get("value") or "").strip() for x in actions if x.get("type") == "set_category"]
    tags = [str(x.get("value") or "") for x in actions if x.get("type") == "add_tag"]
    if len(cats) != 1 or not cats[0] or len(cats) + len(tags) != len(actions) or not ids:
        return None
    return ids, Assignment(cats[0], norm_tags(tags))


async def find_group(client: FireflyClient, title: str) -> int | None:
    for g in await client.list_rule_groups():
        if str((g.get("attributes") or {}).get("title") or "") == title:
            return int(g["id"])
    return None


async def read_state(client: FireflyClient, group_title: str) -> RuleState:
    gid = await find_group(client, group_title)
    if gid is None:
        return RuleState(None, {}, [], [])
    rules = await client.list_group_rules(gid)
    mapping: dict[int, Assignment] = {}
    foreign: list[str] = []
    for r in rules:
        parsed = parse_rule(r)
        title = str((r.get("attributes") or {}).get("title") or "")
        if parsed is None:
            foreign.append(title)
            continue
        for aid in parsed[0]:
            mapping.setdefault(aid, parsed[1])  # first rule wins, as in Firefly (strict, in order)
    return RuleState(gid, mapping, rules, foreign)


def rule_title(a: Assignment, part: int, parts: int) -> str:
    title = a.category + (f" [{' '.join(a.tags)}]" if a.tags else "")
    return title + (f" ({part})" if parts > 1 else "")


def plan_rules(mapping: dict[int, Assignment]) -> list[tuple[str, Assignment, list[int]]]:
    """Desired rules ``(title, assignment, account_ids)``, ID lists chunked to the trigger limit."""
    groups: dict[Assignment, list[int]] = defaultdict(list)
    for aid, a in mapping.items():
        groups[a].append(aid)
    out = []
    for a in sorted(groups, key=lambda x: (x.category.casefold(), x.tags)):
        chunks: list[list[int]] = [[]]
        for aid in sorted(groups[a]):
            if chunks[-1] and len(",".join(map(str, [*chunks[-1], aid]))) > _MAX_TRIGGER:
                chunks.append([])
            chunks[-1].append(aid)
        for n, ids in enumerate(chunks, 1):
            out.append((rule_title(a, n, len(chunks)), a, ids))
    return out


def rule_body(group_id: int, title: str, a: Assignment, ids: list[int]) -> dict[str, Any]:
    def step(kind: str, value: str) -> dict[str, Any]:
        return {"type": kind, "value": value, "active": True, "stop_processing": False}
    return {
        "title": title, "rule_group_id": group_id, "trigger": "store-journal",
        "strict": True, "active": True, "stop_processing": False,
        "triggers": [step("has_no_category", "true"), step("account_id", ",".join(map(str, ids)))],
        "actions": [step("set_category", a.category)] + [step("add_tag", t) for t in a.tags],
    }


async def write_mapping(
    client: FireflyClient, group_title: str, mapping: dict[int, Assignment], state: RuleState | None = None,
) -> dict[str, int]:
    """Make the group's managed rules match ``mapping`` with as few writes as possible."""
    state = state or await read_state(client, group_title)
    gid = state.group_id
    if gid is None:
        created = await client.create_rule_group(group_title, GROUP_DESCRIPTION)
        gid = int(created["id"])
    existing: dict[str, dict[str, Any]] = {}
    duplicates: list[dict[str, Any]] = []
    for r in state.rules:
        if parse_rule(r) is None:
            continue
        title = str((r.get("attributes") or {}).get("title") or "")
        if title in existing:
            duplicates.append(r)
        else:
            existing[title] = r
    stats = {"created": 0, "updated": 0, "deleted": 0, "unchanged": 0}
    for title, a, ids in plan_rules(mapping):
        current = existing.pop(title, None)
        if current is None:
            await client.create_rule(rule_body(gid, title, a, ids))
            stats["created"] += 1
            continue
        parsed = parse_rule(current)
        if parsed is not None and sorted(parsed[0]) == ids and parsed[1] == a:
            stats["unchanged"] += 1
            continue
        await client.update_rule(current["id"], rule_body(gid, title, a, ids))
        stats["updated"] += 1
    for r in [*existing.values(), *duplicates]:
        await client.delete_rule(r["id"])
        stats["deleted"] += 1
    return stats


# ── Accounts ─────────────────────────────────────────────────────────────────

OWN_KINDS = ("asset", "liabilities")


async def list_counterparty_accounts(client: FireflyClient, own: bool = True) -> list[dict[str, Any]]:
    """Expense and revenue accounts, plus (``own``) the user's asset and liability
    accounts — those only carry spellings (a bank string naming one of them makes
    the importer book a transfer). ``{id, name, type, own, active, last_activity, …}``."""
    out = []
    for kind in ("expense", "revenue", *(OWN_KINDS if own else ())):
        for acc in await client.list_accounts(kind):
            a = acc.get("attributes") or {}
            sp, _ = parse_notes(a.get("notes"))
            out.append({
                "id": int(acc["id"]), "name": str(a.get("name") or ""), "type": kind, "own": kind in OWN_KINDS,
                "active": bool(a.get("active", True)), "last_activity": a.get("last_activity"),
                **sp.as_dict(),
            })
    return out


# ── CSV import (one-time migration from a hand-maintained file) ──────────────

def parse_csv(text: str) -> list[dict[str, Any]]:
    """Rows of ``account_id;…;category;tags`` (``;`` or ``,``, header required).

    Accepts the column names ``account_id`` and ``category``/``kategorie`` plus an
    optional ``tags`` column. An empty category means "deliberately no rule".
    """
    text = text.lstrip("﻿")
    sample = text.split("\n", 1)[0]
    delim = ";" if sample.count(";") >= sample.count(",") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delim)
    fields = {f.strip().casefold(): f for f in reader.fieldnames or []}
    id_col = fields.get("account_id")
    cat_col = fields.get("category") or fields.get("kategorie")
    tag_col = fields.get("tags")
    if not id_col or not cat_col:
        raise CounterpartyError("CSV needs the columns account_id and category (or kategorie).")
    rows, seen = [], set()
    for n, r in enumerate(reader, start=2):
        raw = str(r.get(id_col) or "").strip()
        if not raw:
            continue
        if not raw.isdigit():
            raise CounterpartyError(f"Line {n}: account_id {raw!r} is not a number.")
        aid = int(raw)
        if aid in seen:
            raise CounterpartyError(f"Line {n}: account {aid} appears twice.")
        seen.add(aid)
        rows.append({
            "account_id": aid,
            "category": csv_unescape(str(r.get(cat_col) or "").strip()),
            "tags": norm_tags(csv_unescape(str(r.get(tag_col) or "")) if tag_col else ""),
        })
    if not rows:
        raise CounterpartyError("The CSV contains no rows.")
    return rows


def validate_rows(rows: list[dict[str, Any]], accounts: dict[int, dict[str, Any]], categories: set[str]) -> list[str]:
    errors = []
    for r in rows:
        if r["account_id"] not in accounts:
            errors.append(f"Account {r['account_id']} is not an expense/revenue account in Firefly.")
        elif r["category"] and r["category"] not in categories:
            errors.append(f"Account {r['account_id']}: category {r['category']!r} does not exist in Firefly.")
    return errors


async def safe_read_state(client: FireflyClient, group_title: str) -> RuleState:
    try:
        return await read_state(client, group_title)
    except FireflyError:
        raise
    except Exception as exc:  # malformed rule data must not take the page down
        logger.warning("Could not read Firefly rule group %r: %s", group_title, type(exc).__name__)
        raise FireflyError("Could not read the counterparty rule group from Firefly.") from exc


# ── PIQ-side ignore list + audit ─────────────────────────────────────────────

async def ignored_ids(session: AsyncSession) -> set[int]:
    return set((await session.execute(select(FireflyCounterpartyIgnoreORM.account_id))).scalars().all())


async def set_ignored(session: AsyncSession, account_id: int, name: str, ignored: bool) -> None:
    await session.execute(delete(FireflyCounterpartyIgnoreORM).where(FireflyCounterpartyIgnoreORM.account_id == account_id))
    if ignored:
        session.add(FireflyCounterpartyIgnoreORM(account_id=account_id, account_name=name[:255]))


def audit(session: AsyncSession, actor: str, account_id: int, name: str, text: str) -> None:
    session.add(AuditLogORM(
        id=str(uuid4()), document_id=0, document_title=f"Firefly account #{account_id} {name}"[:500],
        field_name="_event", previous_value=None, new_value=text[:2000],
        change_source=f"user:{actor}" if actor else "system", action_type="firefly_counterparty",
        changed_at=datetime.now(UTC),
    ))
