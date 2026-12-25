"""Canonical counterparties: spellings, patterns and merging (Step 11).

Firefly stays the source of truth. Every expense/revenue account carries its
alternative spellings in its notes, one per line, next to whatever else the
notes contain::

    piq:alias VISA CORNER BAKERY 0815 MAIN ST
    piq:pattern *Deliverio*
    piq:exclude *Northgas Tools*

* ``alias`` — an exact bank spelling. Import tooling builds its name → account
  map from these (the Firefly Data Importer only matches exact strings), so an
  alias can prevent the duplicate from being created at all.
* ``pattern`` — a case-insensitive wildcard (``*`` any text, ``?`` one
  character).
* ``exclude`` — a wildcard that stops a match (``*Northgas*`` but not
  ``*Northgas Tools*``).

*After* the import, :func:`plan_matches` folds accounts named like a spelling
(alias, card-prefix variant or pattern) into the right account, also across the
expense/revenue direction (refunds).

Merging moves every booking of the source account to the target, keeps the
source name as an alias of the target, and deletes the then-empty source.
"""

from __future__ import annotations

import fnmatch
import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from backend.firefly.client import FireflyClient, FireflyError

OWN_TYPES = ("asset", "liabilities")
PREFIX = {"alias": "piq:alias ", "pattern": "piq:pattern ", "exclude": "piq:exclude "}
KINDS = tuple(PREFIX)
MAX_NOTES = 32_000          # Firefly limit is 32 768 characters per account note
MAX_SPELLING = 255
PREFIX_MIN = 8               # shortest key that may group with longer keys starting with it
WORD_PREFIX_MIN = 4          # shorter keys group only when whole words match


class AliasError(ValueError):
    pass


@dataclass
class Spellings:
    alias: list[str] = field(default_factory=list)
    pattern: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, list[str]]:
        return {"aliases": self.alias, "patterns": self.pattern, "excludes": self.exclude}

    def empty(self) -> bool:
        return not (self.alias or self.pattern or self.exclude)


def clean(value: str) -> str:
    return " ".join(str(value or "").split())


FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def csv_escape(value: object) -> object:
    """Prefix text that a spreadsheet would run as a formula (CSV injection)."""
    if isinstance(value, str) and value.startswith(FORMULA_START):
        return "'" + value
    return value


def csv_unescape(value: str) -> str:
    """Undo :func:`csv_escape` so exported files re-import unchanged."""
    return value[1:] if value.startswith("'") and value[1:].startswith(FORMULA_START) else value


def parse_notes(notes: str | None) -> tuple[Spellings, list[str]]:
    """Split notes into PIQ spellings and the remaining (user) lines."""
    sp, rest = Spellings(), []
    for line in (notes or "").splitlines():
        for kind, prefix in PREFIX.items():
            if line.startswith(prefix):
                value = clean(line[len(prefix):])
                bucket = getattr(sp, kind)
                if value and value not in bucket:
                    bucket.append(value)
                break
        else:
            rest.append(line)
    while rest and not rest[-1].strip():
        rest.pop()
    return sp, rest


def render_notes(rest: list[str], sp: Spellings) -> str:
    lines = list(rest)
    piq = [PREFIX[k] + v for k in KINDS for v in sorted(set(getattr(sp, k)), key=str.casefold)]
    if lines and piq:
        lines.append("")
    text = "\n".join(lines + piq)
    if len(text) > MAX_NOTES:
        raise AliasError(f"Too many spellings for one account (notes would exceed {MAX_NOTES} characters).")
    return text


def validate_spellings(sp: Spellings) -> None:
    for kind in KINDS:
        for v in getattr(sp, kind):
            if len(v) > MAX_SPELLING:
                raise AliasError(f"Spelling too long (max {MAX_SPELLING}): {v[:40]}…")
    for v in sp.pattern:
        if v.strip("*?") == "" or len(v.replace("*", "").replace("?", "")) < 3:
            raise AliasError(f"Pattern {v!r} is too broad — use at least three fixed characters.")


PREFIX_PREFERENCE = "piq_card_prefixes"   # Firefly user preference read by import tooling too


def normalise_prefixes(prefixes: Any) -> list[str]:
    """Card prefixes as stored: non-empty, max 30 chars, one trailing space kept."""
    out: list[str] = []
    for p in prefixes if isinstance(prefixes, list) else []:
        p = " ".join(str(p).split())
        if p and len(p) <= 30:
            p += " " if p[-1].isalnum() else ""
            if p not in out:
                out.append(p)
    return out[:10]


def prefix_variants(name: str, prefixes: list[str]) -> list[str]:
    """Spellings implied by card prefixes: ``"VISA "`` + ``"Bakery"`` → ``VISA Bakery``,
    ``VISA BAKERY``, ``Visa Bakery``. Names that already carry a prefix get none."""
    out: list[str] = []
    if any(name.casefold().startswith(p.casefold()) for p in prefixes):
        return out
    for p in prefixes:
        for v in (p + name, p.upper() + name.upper(), p.capitalize() + name):
            if v not in out:
                out.append(v)
    return out


def glob_match(pattern: str, name: str) -> bool:
    return fnmatch.fnmatchcase(name.casefold(), pattern.casefold())


# ── Normalisation for duplicate suggestions ──────────────────────────────────

_LEADING = re.compile(
    r"^(visa|mastercard|maestro|girocard|sumup|zettle|izettle|sq|paypal|lastschrift|kartenzahlung|ec)\b[\s*.:/-]*",
)
_LEGAL = {
    "gmbh", "mbh", "ag", "ev", "se", "kg", "co", "ohg", "gbr", "ug", "sarl", "sa", "rl", "sca", "scs",
    "ltd", "limited", "inc", "llc", "bv", "nv", "plc", "kgaa", "eg", "und", "the",
}
_UMLAUT = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})


def normkey(name: str) -> str:
    """:func:`_words` joined into one key."""
    return "".join(_words(name))


def _words(name: str) -> list[str]:
    """Words of a name without card prefixes, legal forms, order numbers, case and punctuation.

    ``"VISA GREENMART Markt GmbH 4711"`` → ``["greenmart", "markt"]``. Used to
    *suggest* duplicates; nothing is merged on this alone.
    """
    s = name.casefold().translate(_UMLAUT).replace("e.v.", " ").replace("s.a r.l.", " ")
    s = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))
    for _ in range(3):
        s2 = _LEADING.sub("", s.strip())
        if s2 == s:
            break
        s = s2
    tokens = []
    for t in re.findall(r"[a-z0-9]+", s):
        digits = sum(c.isdigit() for c in t)
        if t in _LEGAL or (t.isdigit() and len(t) >= 4) or digits >= 3:
            continue
        tokens.append(t)
    return tokens


def _excluded(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """One account's exceptions name the other — the user said they are different."""
    return any(glob_match(x, b["name"]) for x in a.get("excludes") or []) or any(
        glob_match(x, a["name"]) for x in b.get("excludes") or [])


def duplicate_groups(accounts: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Accounts of one type whose keys are equal, or where one key starts with the
    other and the shorter one has at least ``PREFIX_MIN`` characters
    (``"examplegrocer"`` / ``"examplegrocermainst"``) — or ``WORD_PREFIX_MIN``
    when its words are the first words of the longer name."""
    by_type: dict[str, list[tuple[str, list[str], dict[str, Any]]]] = defaultdict(list)
    for a in accounts:
        if a.get("own"):
            continue
        words = _words(a["name"])
        key = "".join(words)
        if len(key) >= 3:
            by_type[a["type"]].append((key, words, a))
    out: list[list[dict[str, Any]]] = []
    for items in by_type.values():
        items.sort(key=lambda t: t[0])
        parent = list(range(len(items)))

        def find(i: int, parent: list[int] = parent) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i
        # sorted keys: the keys that start with k follow k directly
        for i, (k, words, a) in enumerate(items):
            for j in range(i + 1, len(items)):
                kj, words_j, b = items[j]
                if not kj.startswith(k):
                    break
                similar = kj == k or len(k) >= PREFIX_MIN or (
                    len(k) >= WORD_PREFIX_MIN and words_j[:len(words)] == words)
                if similar and not _excluded(a, b):
                    parent[find(j)] = find(i)
        groups: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for i, (_k, _w, a) in enumerate(items):
            groups[find(i)].append(a)
        out += [g for g in groups.values() if len(g) > 1]
    return out


# ── Matching after the import ────────────────────────────────────────────────

@dataclass
class Match:
    """One step: merge ``account`` into ``target_id``, or rename it to ``name``
    (``target_id`` None). ``owner`` is the account whose spelling matched."""

    owner: dict[str, Any]
    account: dict[str, Any]
    target_id: int | None
    name: str                   # name of the account that remains


def _key(name: str) -> str:
    return clean(name).casefold()


def _exact_spellings(account: dict[str, Any], prefixes: list[str]) -> set[str]:
    implied = [v for n in [account["name"], *account["aliases"]] for v in prefix_variants(n, prefixes)]
    return {_key(v) for v in [*account["aliases"], *implied]}


def _blocks(account: dict[str, Any], name: str) -> bool:
    return any(glob_match(x, name) for x in account["excludes"])


def _match_target(
    cand: dict[str, Any], exact: set[int], pattern_owners: list[int], state: dict[int, dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any] | None] | None:
    """``(owner, target)`` for one candidate, target None = rename; None = leave it alone.

    Same type beats other type, an exact spelling beats a pattern, and two targets
    of equal rank are ambiguous.
    """
    ranked: list[tuple[int, dict[str, Any]]] = []
    for i in {*exact, *pattern_owners}:
        o = state.get(i)  # None: merged away in an earlier step
        if o is None or i == cand["id"] or _blocks(o, cand["name"]):
            continue
        if i not in exact and not any(glob_match(p, cand["name"]) for p in o["patterns"]):
            continue
        ranked.append((2 * (o["type"] != cand["type"]) + (i not in exact), o))
    if not ranked:
        return None
    best = min(rank for rank, _ in ranked)
    owners = [o for rank, o in ranked if rank == best]
    if best < 2:
        return (owners[0], owners[0]) if len(owners) == 1 else None
    # Other direction (refunds): the target is the own-type twin of the owner.
    names = {_key(o["name"]) for o in owners}
    if len(names) != 1 or _key(cand["name"]) in names:  # ambiguous, or cand is the twin itself
        return None
    wanted = names.pop()
    taken = [a for a in state.values() if a["type"] == cand["type"]
             and wanted in {_key(v) for v in [a["name"], *a["aliases"]]}]
    if not taken:
        return owners[0], None
    twin = taken[0]
    if len(taken) > 1 or _key(twin["name"]) != wanted or _blocks(twin, cand["name"]):
        return None
    return owners[0], twin


def plan_matches(accounts: list[dict[str, Any]], prefixes: list[str]) -> list[Match]:
    """Renames and merges that fold uncurated expense/revenue accounts into the right one.

    Candidates carry no spellings or patterns of their own. Each step is applied to
    a copy of the accounts until nothing matches, so running the result once leaves
    nothing for a second run. A step may build on an earlier one.
    """
    originals = {a["id"]: a for a in accounts if not a.get("own")}
    state = {i: {**a, "aliases": list(a["aliases"]), "excludes": list(a["excludes"])} for i, a in originals.items()}
    spelled: dict[str, set[int]] = defaultdict(set)

    def index(a: dict[str, Any]) -> None:
        for v in _exact_spellings(a, prefixes):
            spelled[v].add(a["id"])

    for a in state.values():
        index(a)
    pattern_owners = [i for i, a in state.items() if a["patterns"]]
    pending = [i for i, a in state.items() if not (a["aliases"] or a["patterns"])]
    out: list[Match] = []
    changed = True
    while changed:
        changed = False
        for cid in list(pending):
            cand = state[cid]
            found = _match_target(cand, spelled.get(_key(cand["name"]), set()), pattern_owners, state)
            if found is None:
                continue
            owner, target = found
            pending.remove(cid)
            changed = True
            if target is None:
                name = clean(owner["name"])
                out.append(Match(originals[owner["id"]], originals[cid], None, name))
                cand["aliases"].append(clean(cand["name"]))
                cand["name"] = name
                index(cand)
            else:
                out.append(Match(originals[owner["id"]], originals[cid], target["id"], target["name"]))
                del state[cid]
                target["aliases"] += [v for v in [clean(cand["name"]), *cand["aliases"]]
                                      if _key(v) != _key(target["name"])]
                target["excludes"] += cand["excludes"]
                index(target)
    return out


async def read_matches(client: FireflyClient, accounts: list[dict[str, Any]]) -> list[Match]:
    """:func:`plan_matches` with the card prefixes stored in Firefly."""
    return plan_matches(accounts, normalise_prefixes(await client.get_preference(PREFIX_PREFERENCE)))


def alias_conflicts(accounts: list[dict[str, Any]], account_id: int, account_type: str, aliases: list[str]) -> list[str]:
    """Aliases already used by another account of the same type (or as its name)."""
    taken: dict[str, str] = {}
    for a in accounts:
        # an expense and a revenue account may share a spelling (direction decides);
        # a spelling of one of the user's own accounts must be unique everywhere
        shared_ok = a["type"] != account_type and a["type"] not in OWN_TYPES and account_type not in OWN_TYPES
        if a["id"] == account_id or shared_ok:
            continue
        for v in [a["name"], *a["aliases"]]:
            taken.setdefault(v.casefold(), a["name"])
    return [f"{v} → {taken[v.casefold()]}" for v in aliases if v.casefold() in taken]


# ── Firefly writes ───────────────────────────────────────────────────────────

async def write_spellings(client: FireflyClient, account_id: int, sp: Spellings) -> None:
    validate_spellings(sp)
    acc = await client.get_account(account_id)
    _, rest = parse_notes((acc.get("attributes") or {}).get("notes"))
    await client.update_account(account_id, {"notes": render_notes(rest, sp)})


async def rename(client: FireflyClient, account_id: int, new_name: str) -> tuple[str, Spellings]:
    """Rename and keep the old name as an alias (so the importer still recognises it)."""
    new_name = clean(new_name)
    if not new_name or len(new_name) > MAX_SPELLING:
        raise AliasError("Name must be 1–255 characters.")
    acc = await client.get_account(account_id)
    attrs = acc.get("attributes") or {}
    old = str(attrs.get("name") or "")
    sp, rest = parse_notes(attrs.get("notes"))
    if old and old != new_name and old not in sp.alias:
        sp.alias.append(old)
    sp.alias = [a for a in sp.alias if a.casefold() != new_name.casefold()]
    await client.update_account(account_id, {"name": new_name, "notes": render_notes(rest, sp)})
    return old, sp


def _retarget_body(group: dict[str, Any], source_id: int, target_id: int) -> tuple[dict[str, Any], int]:
    attrs = group.get("attributes") or {}
    splits = attrs.get("transactions") or []
    body_splits, moved = [], 0
    for tx in splits:
        entry: dict[str, Any] = {"transaction_journal_id": int(tx["transaction_journal_id"])}
        if str(tx.get("source_id")) == str(source_id):
            entry["source_id"] = target_id
            moved += 1
        if str(tx.get("destination_id")) == str(source_id):
            entry["destination_id"] = target_id
            moved += 1
        body_splits.append(entry)
    body: dict[str, Any] = {"apply_rules": False, "fire_webhooks": False, "transactions": body_splits}
    if len(splits) > 1:
        body["group_title"] = attrs.get("group_title") or str(splits[0].get("description") or "")
    return body, moved


async def merge(
    client: FireflyClient, source_id: int, target_id: int,
    progress: Callable[[int, int], None] | None = None,
    moved_open: list[int] | None = None,
) -> dict[str, Any]:
    """Move every booking of ``source`` to ``target``, fold spellings, delete ``source``.

    ``moved_open`` collects the journal ids of moved bookings without category as they are
    written, so the caller still has them if the merge fails part-way.
    """
    if source_id == target_id:
        raise AliasError("An account cannot be merged into itself.")
    src, dst = await client.get_account(source_id), await client.get_account(target_id)
    sa, da = src.get("attributes") or {}, dst.get("attributes") or {}
    if sa.get("type") != da.get("type") or sa.get("type") not in ("expense", "revenue"):
        raise AliasError("Only two expense accounts or two revenue accounts can be merged.")
    groups = await client.list_account_transactions(source_id)
    moved = 0
    moved_open = [] if moved_open is None else moved_open
    for n, g in enumerate(groups, 1):
        body, m = _retarget_body(g, source_id, target_id)
        if m:
            await client.put_group(g["id"], body)
            moved += m
            moved_open += [
                int(t["transaction_journal_id"]) for t in (g.get("attributes") or {}).get("transactions") or []
                if str(source_id) in (str(t.get("source_id")), str(t.get("destination_id")))
                and t.get("type") in ("withdrawal", "deposit")
                and not (t.get("category_name") or t.get("category_id"))
            ]
        if progress:
            progress(n, len(groups))
    remaining = await client.count_account_transactions(source_id)
    s_sp, _ = parse_notes(sa.get("notes"))
    t_sp, t_rest = parse_notes(da.get("notes"))
    target_name = str(da.get("name") or "")
    for v in [str(sa.get("name") or ""), *s_sp.alias]:
        if v and v.casefold() != target_name.casefold() and v not in t_sp.alias:
            t_sp.alias.append(v)
    t_sp.pattern += [p for p in s_sp.pattern if p not in t_sp.pattern]
    t_sp.exclude += [x for x in s_sp.exclude if x not in t_sp.exclude]
    await client.update_account(target_id, {"notes": render_notes(t_rest, t_sp)})
    deleted = False
    if remaining == 0:
        await client.delete_account(source_id)
        deleted = True
    return {"moved": moved, "groups": len(groups), "remaining": remaining, "deleted": deleted,
            "source": str(sa.get("name") or ""), "target": target_name}


# ── CSV import of spellings (migration from import tooling) ──────────────────

def parse_spellings_csv(text: str) -> list[tuple[str, str, int]]:
    """``kind;value;account_id`` rows (kind = alias | pattern | exclude), header required."""
    import csv
    import io
    text = text.lstrip("﻿")
    first = text.split("\n", 1)[0]
    delim = ";" if first.count(";") >= first.count(",") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delim)
    cols = {c.strip().casefold(): c for c in reader.fieldnames or []}
    if not {"kind", "value", "account_id"} <= set(cols):
        raise AliasError("CSV needs the columns kind, value and account_id.")
    rows = []
    for n, r in enumerate(reader, start=2):
        kind = str(r.get(cols["kind"]) or "").strip().casefold()
        value = clean(csv_unescape(str(r.get(cols["value"]) or "")))
        raw = str(r.get(cols["account_id"]) or "").strip()
        if not kind and not value:
            continue
        if kind not in KINDS:
            raise AliasError(f"Line {n}: kind must be alias, pattern or exclude.")
        if not value or not raw.isdigit():
            raise AliasError(f"Line {n}: value and a numeric account_id are required.")
        rows.append((kind, value, int(raw)))
    if not rows:
        raise AliasError("The CSV contains no rows.")
    return rows


def plan_import(
    rows: list[tuple[str, str, int]], accounts: dict[int, dict[str, Any]],
) -> tuple[dict[int, Spellings], list[str], dict[int, int]]:
    """New spellings per account (existing ones kept), problems, and duplicate
    accounts to merge first (``{duplicate_id: target_id}``) — accounts whose name
    is one of the imported spellings of another account."""
    errors: list[str] = []
    merges: dict[int, int] = {}
    new: dict[int, Spellings] = {}
    owner: dict[tuple[str, str], int] = {}
    def okey(t: str, v: str) -> tuple[str, str]:
        return ("own" if t in OWN_TYPES else t, v.casefold())

    for a in accounts.values():
        for v in [a["name"], *a["aliases"]]:
            owner.setdefault(okey(a["type"], v), a["id"])
    for kind, value, aid in rows:
        acc = accounts.get(aid)
        if acc is None:
            errors.append(f"Account {aid} is not an expense/revenue account.")
            continue
        if kind != "alias" and acc["type"] in OWN_TYPES:
            errors.append(f"Account {aid} ({acc['name']}) is one of your own accounts — only exact spellings are possible.")
            continue
        sp = new.setdefault(aid, Spellings(list(acc["aliases"]), list(acc["patterns"]), list(acc["excludes"])))
        bucket = getattr(sp, kind)
        if kind == "alias":
            if value.casefold() == acc["name"].casefold():
                continue
            other = owner.get(okey(acc["type"], value)) or (
                None if acc["type"] in OWN_TYPES else owner.get(("own", value.casefold())))
            if other is not None and other != aid:
                o = accounts[other]
                if o["name"].casefold() == value.casefold() and not (o["aliases"] or o["patterns"]):
                    # the spelling IS another, uncurated account → a duplicate to merge, not an error
                    merges.setdefault(other, aid)
                else:
                    errors.append(f"{value!r} already belongs to account {other} ({o['name']}).")
                continue
            owner[okey(acc["type"], value)] = aid
        if value not in bucket:
            bucket.append(value)
    for aid, sp in new.items():
        try:
            validate_spellings(sp)
            render_notes([], sp)
        except AliasError as exc:
            errors.append(f"Account {aid}: {exc}")
    # a merge chain (a duplicate that is itself a target) cannot run in one job
    targets = set(merges.values())
    merges = {s: t for s, t in merges.items() if s not in targets}
    return new, errors, merges


async def safe_get(client: FireflyClient, account_id: int) -> dict[str, Any] | None:
    try:
        return await client.get_account(account_id)
    except FireflyError as exc:
        if exc.status == 404:
            return None
        raise
