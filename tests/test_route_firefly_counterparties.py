"""Counterparty rules, review lists and importer status against an in-memory Firefly."""

from __future__ import annotations

import asyncio
import copy
import json
from datetime import UTC, datetime, timedelta
from typing import ClassVar
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from backend.firefly import counterparties as cp
from backend.firefly import importer_status, uncategorised
from backend.firefly.client import FireflyError
from backend.orm_models import AuditLogORM, FireflyCounterpartyIgnoreORM

GROUP = "PIQ – counterparty categories"
NOW = datetime.now(UTC)


def _acc(aid, name, kind, days_ago=1, active=True):
    return {"id": str(aid), "attributes": {
        "name": name, "type": kind, "active": active,
        "last_activity": (NOW - timedelta(days=days_ago)).isoformat() if days_ago is not None else None,
    }}


def _tx(jid, kind, cp_id, cp_name, desc, category=None):
    side = "destination" if kind == "withdrawal" else "source"
    other = "source" if side == "destination" else "destination"
    return {
        "transaction_journal_id": str(jid), "type": kind, "date": NOW.isoformat(), "amount": "12.50",
        "currency_code": "EUR", "description": desc, "category_name": category, "category_id": None,
        f"{side}_id": str(cp_id), f"{side}_name": cp_name, f"{other}_id": "1", f"{other}_name": "Giro",
    }


class FakeFirefly:
    accounts: ClassVar[list[dict]] = []
    groups: ClassVar[list[dict]] = []
    rules: ClassVar[dict[str, dict]] = {}
    tx: ClassVar[dict[str, dict]] = {}
    calls: ClassVar[list[tuple]] = []
    next_id = 100

    @classmethod
    def reset(cls):
        cls.accounts = [
            _acc(11, "Bakery", "expense"), _acc(12, "Fuel Station", "expense"), _acc(13, "Payment Provider", "expense"),
            _acc(14, "Old Shop", "expense", days_ago=90), _acc(21, "Employer", "revenue"),
        ]
        cls.groups, cls.rules, cls.calls, cls.next_id = [], {}, [], 100
        cls.prefs = {}
        cls.tx = {
            "1": {"id": "1", "attributes": {"group_title": None, "transactions": [_tx(10, "withdrawal", 11, "Bakery", "Bread")]}},
            "2": {"id": "2", "attributes": {"group_title": None, "transactions": [
                _tx(20, "withdrawal", 12, "Fuel Station", "Diesel", category="Car")]}},
            "3": {"id": "3", "attributes": {"group_title": "Split", "transactions": [
                _tx(30, "withdrawal", 13, "Payment Provider", "Order A"),
                _tx(31, "withdrawal", 13, "Payment Provider", "Order B", category="Media")]}},
            "4": {"id": "4", "attributes": {"group_title": None, "transactions": [_tx(40, "deposit", 21, "Employer", "Salary")]}},
        }

    async def list_accounts(self, kind="all"):
        return [copy.deepcopy(a) for a in self.accounts if a["attributes"]["type"] == kind]

    async def list_categories(self):
        return [{"attributes": {"name": n}} for n in ("Food", "Car", "Media", "Income", "Fees")]

    async def list_rule_groups(self):
        return copy.deepcopy(self.groups)

    async def create_rule_group(self, title, description):
        FakeFirefly.calls.append(("create_group", title))
        g = {"id": str(len(self.groups) + 1), "attributes": {"title": title}}
        self.groups.append(g)
        return copy.deepcopy(g)

    async def list_group_rules(self, gid):
        return [copy.deepcopy(r) for r in self.rules.values() if r["group"] == str(gid)]

    def _store(self, rid, body):
        self.rules[rid] = {"id": rid, "group": str(body["rule_group_id"]), "attributes": {
            "title": body["title"], "triggers": body["triggers"], "actions": body["actions"]}}

    async def create_rule(self, body):
        FakeFirefly.next_id += 1
        FakeFirefly.calls.append(("create_rule", body["title"]))
        self._store(str(FakeFirefly.next_id), body)
        return {"id": str(FakeFirefly.next_id)}

    async def update_rule(self, rid, body):
        FakeFirefly.calls.append(("update_rule", body["title"]))
        self._store(str(rid), body)
        return {"id": str(rid)}

    async def delete_rule(self, rid):
        FakeFirefly.calls.append(("delete_rule", self.rules[str(rid)]["attributes"]["title"]))
        del self.rules[str(rid)]

    async def test_rule_group(self, gid, start, end):
        mapped = {aid for r in self.rules.values() for aid in (cp.parse_rule(r) or ([], None))[0]}
        return [t for g in self.tx.values() for t in g["attributes"]["transactions"]
                if not t["category_name"] and int(t.get("destination_id") or t.get("source_id")) in mapped]

    async def trigger_rule_group(self, gid, start, end):
        FakeFirefly.calls.append(("trigger", start, end))

    async def list_transactions(self, start, end, kind="all"):
        return [copy.deepcopy(g) for g in self.tx.values() if g["attributes"]["transactions"][0]["type"] == kind]

    async def get_group(self, gid):
        return copy.deepcopy(self.tx[str(gid)])

    async def put_group(self, gid, body):
        FakeFirefly.calls.append(("put_group", str(gid), copy.deepcopy(body)))
        g = self.tx[str(gid)]
        old = {t["transaction_journal_id"]: t for t in g["attributes"]["transactions"]}
        g["attributes"]["transactions"] = [  # Firefly returns ids as strings
            {**old[str(t["transaction_journal_id"])], **{k: str(v) if k.endswith("_id") else v for k, v in t.items()}}
            for t in body["transactions"]]
        return copy.deepcopy(g)

    def _groups_of(self, aid):
        return [g for g in self.tx.values() if any(
            str(aid) in (t.get("source_id"), t.get("destination_id")) for t in g["attributes"]["transactions"])]

    async def list_account_transactions(self, aid):
        return [copy.deepcopy(g) for g in self._groups_of(aid)]

    async def count_account_transactions(self, aid):
        return len(self._groups_of(aid))

    async def get_account(self, aid):
        return copy.deepcopy(next(a for a in self.accounts if a["id"] == str(aid)))

    async def update_account(self, aid, body):
        next(a for a in self.accounts if a["id"] == str(aid))["attributes"].update(body)

    async def delete_account(self, aid):
        FakeFirefly.accounts = [a for a in self.accounts if a["id"] != str(aid)]

    prefs: ClassVar[dict] = {}

    async def get_preference(self, name):
        return copy.deepcopy(self.prefs.get(name))

    async def set_preference(self, name, data):
        FakeFirefly.prefs[name] = copy.deepcopy(data)

    async def aclose(self):
        pass


@pytest.fixture
def ff(db_engine):
    from backend.main import _settings_svc
    saved = _settings_svc._config
    _settings_svc._config = saved.model_copy(update={"firefly_enabled": True})
    factory = async_sessionmaker(bind=db_engine, expire_on_commit=False)
    FakeFirefly.reset()
    from backend.main import _firefly_router
    _firefly_router.reset_caches()
    with patch("backend.firefly.routes.context.client_from_config", lambda _c: FakeFirefly()), \
         patch("backend.database.AsyncSessionLocal", factory):
        yield factory
    _settings_svc._config = saved


# ── pure helpers ─────────────────────────────────────────────────────────────

def test_plan_rules_groups_by_category_and_chunks_long_id_lists() -> None:
    many = {i: cp.Assignment("Food") for i in range(10000, 10060)}  # 60 × 6 chars > 250
    plan = cp.plan_rules({**many, 5: cp.Assignment("Car", ("b", "a"))})
    titles = [t for t, _a, _ids in plan]
    assert titles[0] == "Car [b a]" or titles[0] == "Car [a b]"
    assert titles[1:] == ["Food (1)", "Food (2)"]
    assert all(len(",".join(map(str, ids))) <= 250 for _t, _a, ids in plan)
    assert sorted(i for _t, a, ids in plan if a.category == "Food" for i in ids) == list(range(10000, 10060))


def test_parse_rule_only_accepts_the_managed_shape() -> None:
    body = cp.rule_body(1, "Food", cp.Assignment("Food", ("x",)), [3, 4])
    assert cp.parse_rule({"attributes": body}) == ([3, 4], cp.Assignment("Food", ("x",)))
    foreign = copy.deepcopy(body)
    foreign["triggers"].append({"type": "description_contains", "value": "x", "active": True})
    assert cp.parse_rule({"attributes": foreign}) is None
    no_cat = copy.deepcopy(body)
    no_cat["actions"] = [{"type": "add_tag", "value": "x", "active": True}]
    assert cp.parse_rule({"attributes": no_cat}) is None


def test_parse_csv_accepts_the_legacy_layout() -> None:
    rows = cp.parse_csv("﻿account_id;typ;konto;kategorie;tags;kosten\n11;Ausgabe;Bakery;Food;b a;fix\n13;;PP;;;\n")
    assert rows == [
        {"account_id": 11, "category": "Food", "tags": ("a", "b")},
        {"account_id": 13, "category": "", "tags": ()},
    ]
    with pytest.raises(cp.CounterpartyError):
        cp.parse_csv("id;name\n1;x\n")
    with pytest.raises(cp.CounterpartyError):
        cp.parse_csv("account_id,category\n1,A\n1,B\n")


def test_importer_status_summary_flags_expiring_consent_and_failures() -> None:
    now = datetime(2026, 12, 7, 12, tzinfo=UTC)
    s = importer_status.summarise({
        "finished": "2026-03-01T06:00:00Z", "ok": False, "imported": 3, "errors": ["secret detail"],
        "last_success": "2026-12-04T06:00:00Z", "consent_valid_until": "2026-12-15T00:00:00Z",
        "session_id": "must-not-leak",
    }, now)
    assert s["consent_days_left"] == 7 and s["errors"] == 1
    assert set(s["warnings"]) == {"consent_expiring", "last_run_failed", "stale"}
    assert "session_id" not in s and "secret detail" not in json.dumps(s)


@pytest.mark.asyncio
async def test_importer_status_fetch_is_size_capped_and_needs_an_object() -> None:
    def handler(request):
        if request.url.path == "/big":
            return httpx.Response(200, content=b"{" + b" " * (importer_status.MAX_BYTES + 10) + b"}")
        if request.url.path == "/list":
            return httpx.Response(200, json=[1])
        if request.url.path == "/moved":
            return httpx.Response(302, headers={"Location": "http://elsewhere/"})
        return httpx.Response(200, json={"ok": True})
    t = httpx.MockTransport(handler)
    assert (await importer_status.fetch_status("http://ops/ok", transport=t))["ok"] is True
    for path in ("/big", "/list", "/moved"):
        with pytest.raises(importer_status.StatusError):
            await importer_status.fetch_status(f"http://ops{path}", transport=t)


def test_new_counterparties_skips_mapped_ignored_inactive_and_old() -> None:
    accounts = [
        {"id": 1, "name": "a", "active": True, "last_activity": NOW.isoformat()},
        {"id": 2, "name": "b", "active": True, "last_activity": NOW.isoformat()},
        {"id": 3, "name": "c", "active": True, "last_activity": NOW.isoformat()},
        {"id": 4, "name": "d", "active": False, "last_activity": NOW.isoformat()},
        {"id": 5, "name": "e", "active": True, "last_activity": (NOW - timedelta(days=30)).isoformat()},
        {"id": 6, "name": "f", "active": True, "last_activity": None},
    ]
    out = uncategorised.new_counterparties(accounts, {1: cp.Assignment("X")}, {2}, 7)
    assert [a["id"] for a in out] == [3]


# ── routes ───────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_edit_counterparty_creates_group_and_rewrites_minimally(app_client, ff) -> None:
    r = await app_client.put("/api/firefly/counterparties/11", json={"category": "Food", "tags": ["art:bakery"]})
    assert r.status_code == 200, r.text
    assert r.json()["rules"] == {"created": 1, "updated": 0, "deleted": 0, "unchanged": 0}
    assert FakeFirefly.calls[:2] == [("create_group", GROUP), ("create_rule", "Food [art:bakery]")]

    # second account, same category+tags → the one rule is updated, nothing else
    FakeFirefly.calls.clear()
    await app_client.put("/api/firefly/counterparties/12", json={"category": "Food", "tags": ["art:bakery"]})
    assert FakeFirefly.calls == [("update_rule", "Food [art:bakery]")]

    data = (await app_client.get("/api/firefly/counterparties")).json()
    by_id = {a["id"]: a for a in data["accounts"]}
    assert data["group_exists"] and by_id[11]["category"] == "Food" and by_id[11]["tags"] == ["art:bakery"]
    assert by_id[13]["category"] == "" and len(data["accounts"]) == 5

    # removing both → the rule is deleted; ignore flag is stored in PIQ
    await app_client.put("/api/firefly/counterparties/11", json={"category": ""})
    FakeFirefly.calls.clear()
    r = (await app_client.put("/api/firefly/counterparties/12", json={"category": "", "ignored": True})).json()
    assert r["ignored"] is True and FakeFirefly.calls == [("delete_rule", "Food [art:bakery]")]
    async with ff() as s:
        assert (await s.execute(select(FireflyCounterpartyIgnoreORM.account_id))).scalars().all() == [12]
        assert (await s.execute(select(AuditLogORM).where(AuditLogORM.action_type == "firefly_counterparty"))).scalars().all()


@pytest.mark.asyncio
async def test_edit_counterparty_refuses_unknown_category_and_account(app_client, ff) -> None:
    r = await app_client.put("/api/firefly/counterparties/11", json={"category": "Typo"})
    assert r.status_code == 400 and "does not exist" in r.json()["detail"]
    assert (await app_client.put("/api/firefly/counterparties/999", json={"category": "Food"})).status_code == 404
    assert FakeFirefly.rules == {}


@pytest.mark.asyncio
async def test_foreign_rules_are_reported_and_left_alone(app_client, ff) -> None:
    FakeFirefly.groups = [{"id": "1", "attributes": {"title": GROUP}}]
    FakeFirefly.rules = {"50": {"id": "50", "group": "1", "attributes": {
        "title": "Hand-made", "triggers": [{"type": "description_contains", "value": "x", "active": True}],
        "actions": [{"type": "set_category", "value": "Fees", "active": True}]}}}
    await app_client.put("/api/firefly/counterparties/11", json={"category": "Food"})
    assert "50" in FakeFirefly.rules
    data = (await app_client.get("/api/firefly/counterparties")).json()
    assert data["foreign_rules"] == ["Hand-made"]


@pytest.mark.asyncio
async def test_csv_import_dry_run_then_apply(app_client, ff) -> None:
    csv_text = "account_id;konto;kategorie;tags\n11;Bakery;Food;\n12;Fuel;Car;\n13;PP;;\n"
    r = (await app_client.post("/api/firefly/counterparties/import", json={"content": csv_text})).json()
    assert r == {"rows": 3, "mapped": 2, "without_rule": 1, "rules": 2, "errors": [], "error_count": 0, "applied": False}
    assert FakeFirefly.rules == {}

    bad = (await app_client.post("/api/firefly/counterparties/import",
                                 json={"content": "account_id;kategorie\n11;Nope\n999;Food\n", "dry_run": False})).json()
    assert bad["applied"] is False and bad["error_count"] == 2 and FakeFirefly.rules == {}

    r = (await app_client.post("/api/firefly/counterparties/import", json={"content": csv_text, "dry_run": False})).json()
    assert r["applied"] is True and r["stats"]["created"] == 2
    by_id = {a["id"]: a for a in (await app_client.get("/api/firefly/counterparties")).json()["accounts"]}
    assert by_id[11]["category"] == "Food" and by_id[12]["category"] == "Car" and by_id[13]["ignored"] is True


@pytest.mark.asyncio
async def test_preview_and_apply_rules_to_existing(app_client, ff) -> None:
    assert (await app_client.get("/api/firefly/counterparties/preview")).json()["matches"] == 0
    await app_client.put("/api/firefly/counterparties/11", json={"category": "Food"})
    assert (await app_client.get("/api/firefly/counterparties/preview?days=30")).json() == {"matches": 1, "days": 30}
    r = await app_client.post("/api/firefly/counterparties/apply", json={"days": 30})
    assert r.status_code == 200 and FakeFirefly.calls[-1][0] == "trigger"


@pytest.mark.asyncio
async def test_review_lists_uncategorised_with_rule_suggestion(app_client, ff) -> None:
    await app_client.put("/api/firefly/counterparties/11", json={"category": "Food"})
    data = (await app_client.get("/api/firefly/review/uncategorised?days=30")).json()
    rows = {r["journal_id"]: r for r in data["rows"]}
    assert set(rows) == {10, 30, 40}  # categorised journals are skipped, deposits included
    assert rows[10]["suggestion"] == "Food" and rows[10]["suggestion_source"] == "rule"
    assert rows[30]["suggestion"] == "" and rows[30]["splits"] == 2 and rows[40]["account_id"] == 21


@pytest.mark.asyncio
async def test_categorise_touches_only_the_listed_split_and_can_remember(app_client, ff) -> None:
    r = (await app_client.post("/api/firefly/review/categorise", json={"remember": True, "items": [
        {"group_id": 3, "journal_id": 30, "category": "Fees", "account_id": 13},
        {"group_id": 3, "journal_id": 31, "category": "Fees", "account_id": 13},  # already "Media"
    ]})).json()
    assert r["categorised"] == 1 and r["skipped"] == [{"group_id": 3, "journal_id": 31, "reason": "already_categorised"}]
    _, gid, body = next(c for c in FakeFirefly.calls if c[0] == "put_group")
    assert gid == "3" and body["group_title"] == "Split" and body["apply_rules"] is False
    assert body["transactions"] == [
        {"transaction_journal_id": 30, "category_name": "Fees"}, {"transaction_journal_id": 31},
    ]
    assert r["rules_written"] == 1
    by_id = {a["id"]: a for a in (await app_client.get("/api/firefly/counterparties")).json()["accounts"]}
    assert by_id[13]["category"] == "Fees"
    assert r["budgets"] == {"status": "no_group"}  # no budget rules yet

    bad = await app_client.post("/api/firefly/review/categorise", json={"items": [
        {"group_id": 1, "journal_id": 10, "category": "Typo"}]})
    assert bad.status_code == 400

    # "remember" only writes rules for existing expense/revenue counterparties
    other = (await app_client.post("/api/firefly/review/categorise", json={"remember": True, "items": [
        {"group_id": 1, "journal_id": 10, "category": "Fees", "account_id": 999}]})).json()
    assert other["rules_written"] == 0


# ── backfill of existing bookings ────────────────────────────────────────────

def _add_booking(jid: int, account_id: int, category: str | None = None) -> None:
    FakeFirefly.tx[str(jid)] = {"id": str(jid), "attributes": {"group_title": None, "transactions": [
        _tx(jid, "withdrawal", account_id, "Shop", "Purchase", category=category)]}}


def _split(gid: int, index: int = 0) -> dict:
    return FakeFirefly.tx[str(gid)]["attributes"]["transactions"][index]


def _writes() -> list[str]:
    return [c[1] for c in FakeFirefly.calls if c[0] == "put_group"]


async def _merge(app_client, source: int, target: int) -> dict:
    await app_client.post("/api/firefly/counterparties/merge", json={"pairs": [[source, target]]})
    state = (await app_client.get("/api/firefly/job")).json()
    while state["running"]:
        await asyncio.sleep(0.01)
        state = (await app_client.get("/api/firefly/job")).json()
    return state["stats"]


@pytest.mark.asyncio
async def test_saving_a_rule_offers_and_applies_only_the_uncategorised_bookings(app_client, ff) -> None:
    _add_booking(5, 11)
    _add_booking(6, 11)
    _add_booking(7, 11, category="Fees")
    _add_booking(8, 12)  # other account
    _split(5)["tags"] = ["kept"]

    saved = (await app_client.put("/api/firefly/counterparties/11",
                                  json={"category": "Food", "tags": ["art:bakery"]})).json()
    assert saved["uncategorised"] == 3
    assert _writes() == []  # declining leaves the bookings as they are

    r = (await app_client.post("/api/firefly/counterparties/11/backfill", json={"category": "Food"})).json()
    assert r["categorised"] == 3 and r["failed"] == [] and r["skipped"] == []
    assert sorted(_writes()) == ["1", "5", "6"]
    assert [_split(g)["category_name"] for g in (1, 5, 6)] == ["Food", "Food", "Food"]
    assert _split(5)["tags"] == ["art:bakery", "kept"]
    assert _split(7)["category_name"] == "Fees" and _split(8)["category_name"] is None
    assert r["budgets"] == {"status": "no_group"}
    async with ff() as s:
        rows = (await s.execute(select(AuditLogORM.new_value))).scalars().all()
    assert [v for v in rows if v.startswith("Backfill")] == ["Backfill: category 'Food' set on 3 existing bookings"]


@pytest.mark.asyncio
async def test_backfill_needs_a_rule_and_removing_a_rule_offers_nothing(app_client, ff) -> None:
    assert (await app_client.post("/api/firefly/counterparties/11/backfill", json={"category": "Food"})).status_code == 404
    r = (await app_client.put("/api/firefly/counterparties/11", json={"category": ""})).json()
    assert r["uncategorised"] == 0 and _writes() == []


@pytest.mark.asyncio
async def test_backfill_writes_nothing_if_the_rule_changed_since_the_offer(app_client, ff) -> None:
    await app_client.put("/api/firefly/counterparties/11", json={"category": "Food"})
    await app_client.put("/api/firefly/counterparties/11", json={"category": "Fees"})
    r = await app_client.post("/api/firefly/counterparties/11/backfill", json={"category": "Food"})
    assert r.status_code == 409
    assert _writes() == [] and _split(1)["category_name"] is None


@pytest.mark.asyncio
async def test_merge_that_fails_part_way_still_offers_the_moved_bookings(app_client, ff) -> None:
    await app_client.put("/api/firefly/counterparties/11", json={"category": "Food"})
    _add_booking(5, 14)
    _add_booking(6, 14)
    put_group = FakeFirefly.put_group

    async def fail_second(self, gid, body):
        if str(gid) == "6":
            raise FireflyError("Firefly is unavailable.")
        return await put_group(self, gid, body)

    with patch.object(FakeFirefly, "put_group", fail_second):
        stats = await _merge(app_client, 14, 11)
    assert stats["merged"] == 0 and len(stats["errors"]) == 1
    assert stats["backfill"] == [{"account_id": 11, "name": "Bakery", "category": "Food", "journal_ids": [5]}]


@pytest.mark.asyncio
async def test_merge_offers_the_rule_for_the_moved_bookings_only(app_client, ff) -> None:
    await app_client.put("/api/firefly/counterparties/11", json={"category": "Food"})
    _add_booking(5, 14)
    _add_booking(6, 14, category="Fees")

    stats = await _merge(app_client, 14, 11)
    offer = {"account_id": 11, "name": "Bakery", "category": "Food", "journal_ids": [5]}
    assert stats["backfill"] == [offer]
    assert _split(5)["category_name"] is None  # the merge itself categorises nothing

    FakeFirefly.calls.clear()
    r = (await app_client.post("/api/firefly/counterparties/11/backfill", json={"category": "Food", "journal_ids": [5]})).json()
    assert r["categorised"] == 1 and _writes() == ["5"]
    assert _split(1)["category_name"] is None  # the target's older booking was not part of the offer
    assert _split(6)["category_name"] == "Fees"


@pytest.mark.asyncio
async def test_new_counterparties_route(app_client, ff) -> None:
    await app_client.put("/api/firefly/counterparties/11", json={"category": "Food"})
    await app_client.put("/api/firefly/counterparties/13", json={"category": "", "ignored": True})
    rows = (await app_client.get("/api/firefly/review/new-counterparties?days=7")).json()
    assert sorted(a["id"] for a in rows) == [12, 21]
    # the UI renders these with the counterparty row component → same fields as /counterparties
    listed = (await app_client.get("/api/firefly/counterparties")).json()["accounts"][0]
    assert all(set(a) == set(listed) for a in rows)


@pytest.mark.asyncio
async def test_importer_status_route_without_url(app_client, ff) -> None:
    assert (await app_client.get("/api/firefly/importer-status")).json() == {"configured": False}


# ── Step 7: prefix learning + scheduled re-match ─────────────────────────────

@pytest.mark.asyncio
async def test_consistent_path_corrections_become_a_learned_prefix_rule(ff) -> None:
    from datetime import date

    from backend.firefly import review
    from backend.orm_models import FireflyCategoryRuleORM, FireflyProposalORM

    def prop(gid, splits, status="approved"):
        return FireflyProposalORM(
            tx_group_id=gid, journal_id=gid, tx_type="withdrawal", tx_date=date(2026, 3, 1), amount="1.00",
            status=status, splits_json=json.dumps(splits),
        )

    def sp(path, cat, source="edited"):
        return {"shop_category": path, "category": cat, "category_source": source}

    async with ff() as s:
        s.add_all([
            prop(1, [sp("Toys › Cards", "Media")]),
            prop(2, [sp("Toys›Cards", "Media"), sp("Garden", "Household")]),
            prop(3, [sp("Garden", "Household")], status="pending"),  # not approved → ignored
            prop(4, [sp("Home", "Household"), ]), prop(5, [sp("Home", "Media")]),  # contradicting
            prop(6, [sp("Books", "Media", source="rule")]), prop(7, [sp("Books", "Media", source="rule")]),
        ])
        s.add(FireflyCategoryRuleORM(kind="shop_category_prefix", pattern="Toys › Cards", firefly_category="X", source="manual"))
        await s.commit()
        assert await review._learn_prefixes(s) == 0  # manual rule wins
        await s.execute(FireflyCategoryRuleORM.__table__.delete())
        assert await review._learn_prefixes(s) == 1
        await s.commit()
        rules = (await s.execute(select(FireflyCategoryRuleORM))).scalars().all()
        assert [(r.kind, r.pattern, r.firefly_category, r.source) for r in rules] == [
            ("shop_category_prefix", "Toys › Cards", "Media", "learned"),
        ]


@pytest.mark.asyncio
async def test_scheduled_match_runs_only_when_enabled(ff) -> None:
    from backend.main import _firefly_router, _settings_svc

    with patch("backend.firefly.proposals.run_matching") as run:
        async def fake(session, client, config, llm):
            assert llm is None  # unattended runs never call the LLM
            return {"ok": 1}
        run.side_effect = fake
        await _firefly_router.scheduled_match()
        assert run.call_count == 1
        _settings_svc._config = _settings_svc._config.model_copy(update={"firefly_enabled": False})
        await _firefly_router.scheduled_match()
        assert run.call_count == 1


@pytest.mark.asyncio
async def test_importer_status_from_prometheus() -> None:
    seen = {}

    def handler(request):
        seen["query"] = request.url.params["query"]
        series = [
            ("firefly_import_last_run_timestamp_seconds", "1796600000"), ("firefly_import_last_success_timestamp_seconds", "1796300000"),
            ("firefly_import_session_valid_until_seconds", "1802000000"), ("firefly_import_last_run_ok", "0"),
            ("firefly_import_last_run_imported", "5"), ("node_load1", "1"),
        ]
        return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": [
            {"metric": {"__name__": n, "instance": "x"}, "value": [1796700000, v]} for n, v in series]}})
    s = await importer_status.fetch_prometheus("http://prom:9090/", "firefly_import_", transport=httpx.MockTransport(handler))
    assert seen["query"].startswith('{__name__=~"firefly_import_(')
    assert s["ok"] is False and s["imported"] == 5 and "last_run_failed" in s["warnings"]
    assert s["finished"].startswith("2026-") and s["consent_valid_until"] is not None

    def empty(request):
        return httpx.Response(200, json={"status": "success", "data": {"result": []}})
    with pytest.raises(importer_status.StatusError):
        await importer_status.fetch_prometheus("http://prom:9090", "firefly_import_", transport=httpx.MockTransport(empty))


def test_metric_prefix_is_validated() -> None:
    from backend.models import PaperlessIQConfig
    base = {"llm_provider": "ollama", "llm_model": "m"}
    with pytest.raises(ValueError, match="metric name prefix"):
        PaperlessIQConfig(**base, firefly_status_metric_prefix='x"}) or vector(1')
    assert PaperlessIQConfig(**base, firefly_status_source="prometheus").firefly_status_source == "prometheus"


@pytest.mark.asyncio
async def test_rules_export_round_trips(app_client, ff) -> None:
    await app_client.put("/api/firefly/counterparties/11", json={"category": "Food", "tags": ["b", "a"]})
    await app_client.put("/api/firefly/counterparties/13", json={"category": "", "ignored": True})
    text = (await app_client.get("/api/firefly/counterparties/export")).content.decode("utf-8-sig")
    assert text.splitlines() == ["account_id;type;name;category;tags", "11;expense;Bakery;Food;a b",
                                 "13;expense;Payment Provider;;"]
    r = (await app_client.post("/api/firefly/counterparties/import", json={"content": text})).json()
    assert r["error_count"] == 0 and r["mapped"] == 1 and r["without_rule"] == 1


@pytest.mark.asyncio
async def test_categorise_runs_budget_rules_over_the_changed_days(app_client, ff) -> None:
    FakeFirefly.groups.append({"id": "40", "attributes": {"title": "PIQ – budgets", "active": True}})
    r = (await app_client.post("/api/firefly/review/categorise", json={"items": [
        {"group_id": 1, "journal_id": 10, "category": "Food", "account_id": 11},
    ]})).json()
    day = NOW.date().isoformat()
    assert r["budgets"] == {"status": "ran", "start": day, "end": day}
    assert ("trigger", day, day) in FakeFirefly.calls
