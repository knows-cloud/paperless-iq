"""Planning routes (subscriptions, budgets) against an in-memory Firefly. All data is invented."""

from __future__ import annotations

import copy
from datetime import UTC, date, datetime, timedelta
from typing import ClassVar
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from backend.firefly import planning as pl
from backend.orm_models import AuditLogORM

TODAY = datetime.now(UTC).date()


def _tx(jid, day, amount, dest_id, dest, category, budget=None, sub=None):
    return {
        "transaction_journal_id": str(jid), "type": "withdrawal", "date": f"{day.isoformat()}T10:00:00+00:00",
        "amount": amount, "currency_code": "EUR", "description": dest, "category_name": category,
        "source_id": "1", "source_name": "Checking", "destination_id": str(dest_id), "destination_name": dest,
        "budget_id": str(budget) if budget else None, "subscription_id": str(sub) if sub else None,
    }


class FakeFirefly:
    tx: ClassVar[dict[str, dict]] = {}
    subs: ClassVar[list[dict]] = []
    budgets: ClassVar[list[dict]] = []
    groups: ClassVar[list[dict]] = []
    rules: ClassVar[dict[str, dict]] = {}
    calls: ClassVar[list[tuple]] = []
    next_id = 500

    @classmethod
    def reset(cls):
        cls.tx, cls.subs, cls.budgets, cls.groups, cls.rules, cls.calls, cls.next_id = {}, [], [], [], {}, [], 500
        gid = 0

        def add(day, amount, dest_id, dest, cat, **kw):
            nonlocal gid
            gid += 1
            cls.tx[str(gid)] = {"id": str(gid), "attributes": {"transactions": [_tx(gid, day, amount, dest_id, dest, cat, **kw)]}}

        first = TODAY.replace(day=1)
        # The last 12 due dates up to today, including the current month; otherwise
        # recurring payments would count as ended late in the month and the tests fail by date.
        for day, amount, dest_id, dest, cat in ((3, "12.99", 11, "Streamflix", "Media"),
                                                (1, "750.00", 12, "Landlord Example", "Rent")):
            due = [pl.add_months(first, -i).replace(day=day) for i in range(13)]
            for d in [d for d in due if d <= TODAY][:12]:
                add(d, amount, dest_id, dest, cat)
        for i in range(1, 13):
            m = pl.add_months(first, -i)
            for k, day in enumerate((4, 12, 19, 26)):
                add(m.replace(day=day), f"{40 + (i * 7 + k * 13) % 35}.{(i * k) % 100:02d}", 13, "Grocer Example", "Groceries")
            add(m.replace(day=(i * 5) % 25 + 2), f"{20 + (i * 9) % 30}.00", 14, "Bistro Example", "Eating out")

    async def list_transactions(self, start, end, kind="all"):
        FakeFirefly.calls.append(("list_transactions",))
        return [copy.deepcopy(g) for g in self.tx.values() if start <= g["attributes"]["transactions"][0]["date"][:10] <= end]

    async def list_subscriptions(self):
        return copy.deepcopy(self.subs)

    async def create_subscription(self, body):
        FakeFirefly.next_id += 1
        FakeFirefly.calls.append(("create_subscription", copy.deepcopy(body)))
        self.subs.append({"id": str(FakeFirefly.next_id), "attributes": {**body, "created_at": TODAY.isoformat()}})
        return {"id": str(FakeFirefly.next_id)}

    async def update_subscription(self, sid, body):
        FakeFirefly.calls.append(("update_subscription", str(sid), copy.deepcopy(body)))
        s = next(x for x in self.subs if x["id"] == str(sid))
        s["attributes"].update(body)
        return copy.deepcopy(s)

    async def delete_subscription(self, sid):
        FakeFirefly.calls.append(("delete_subscription", str(sid)))

    async def list_budgets(self):
        return copy.deepcopy(self.budgets)

    async def create_budget(self, body):
        FakeFirefly.next_id += 1
        FakeFirefly.calls.append(("create_budget", copy.deepcopy(body)))
        self.budgets.append({"id": str(FakeFirefly.next_id), "attributes": copy.deepcopy(body)})
        return {"id": str(FakeFirefly.next_id)}

    async def update_budget(self, bid, body):
        FakeFirefly.calls.append(("update_budget", str(bid), copy.deepcopy(body)))
        return {}

    async def delete_budget(self, bid):
        FakeFirefly.calls.append(("delete_budget", str(bid)))

    async def list_budget_limits(self, start, end):
        return []

    async def list_rule_groups(self):
        return copy.deepcopy(self.groups)

    async def create_rule_group(self, title, description):
        g = {"id": str(len(self.groups) + 1), "attributes": {"title": title, "active": True}}
        self.groups.append(g)
        FakeFirefly.calls.append(("create_group", title))
        return copy.deepcopy(g)

    async def list_group_rules(self, gid):
        return [copy.deepcopy(r) for r in self.rules.values() if r["group"] == str(gid)]

    async def create_rule(self, body):
        FakeFirefly.next_id += 1
        rid = str(FakeFirefly.next_id)
        self.rules[rid] = {"id": rid, "group": str(body["rule_group_id"]), "attributes": copy.deepcopy(body)}
        FakeFirefly.calls.append(("create_rule", body["title"]))
        return {"id": rid}

    async def trigger_rule_group(self, gid, start, end):
        FakeFirefly.calls.append(("trigger_group", str(gid), start, end))

    async def trigger_rule(self, rid, start, end):
        FakeFirefly.calls.append(("trigger_rule", str(rid), start, end))

    async def list_accounts(self, kind="all"):
        names = {11: "Streamflix", 12: "Landlord Example", 13: "Grocer Example", 14: "Bistro Example"}
        if kind != "expense":
            return []
        return [{"id": str(i), "attributes": {"name": n, "type": "expense", "active": True}} for i, n in names.items()]

    async def list_categories(self):
        return [{"attributes": {"name": n}} for n in ("Media", "Rent", "Groceries", "Eating out")]

    async def get_preference(self, name):
        return None

    async def aclose(self):
        pass


@pytest.fixture
def ff(db_engine):
    from backend.main import _settings_svc
    saved = _settings_svc._config
    _settings_svc._config = saved.model_copy(update={"firefly_enabled": True, "firefly_timezone": "UTC"})
    factory = async_sessionmaker(bind=db_engine, expire_on_commit=False)
    FakeFirefly.reset()
    from backend.main import _firefly_router
    _firefly_router.reset_caches()
    with patch("backend.firefly.routes.context.client_from_config", lambda _c: FakeFirefly()), \
         patch("backend.database.AsyncSessionLocal", factory):
        yield factory
    _settings_svc._config = saved


@pytest.mark.asyncio
async def test_overview_suggests_subscriptions_and_budgets(app_client, ff) -> None:
    r = await app_client.get("/api/firefly/planning", params={"months": 12})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["currency"] == "EUR"
    subs = {s["counterparty"]: s for s in d["subscriptions"]["suggestions"]}
    assert set(subs) == {"Streamflix", "Landlord Example"}
    assert subs["Streamflix"]["frequency"] == "monthly" and subs["Streamflix"]["amount_avg"] == "12.99"
    b = d["budgets"]
    assert [c["category"] for c in b["suggestions"]] == ["Groceries", "Eating out"]
    assert {c["category"] for c in b["fixed"]} == {"Media", "Rent"}
    lv = b["suggestions"][0]["levels"]
    assert float(lv["aggressive"]["amount"]) <= float(lv["realistic"]["amount"]) <= float(lv["keep"]["amount"])


@pytest.mark.asyncio
async def test_create_subscription_with_link_rule(app_client, ff) -> None:
    body = {"name": "Streamflix", "account_id": 11, "amount_min": "12.99", "amount_max": "12.99",
            "frequency": "monthly", "anchor": "2026-01-03", "link_from": "2025-01-01"}
    r = await app_client.post("/api/firefly/planning/subscriptions", json=body)
    assert r.status_code == 200, r.text
    kinds = [c[0] for c in FakeFirefly.calls if c[0] != "list_transactions"]
    assert kinds == ["create_subscription", "create_group", "create_rule", "trigger_rule"]
    created = next(c[1] for c in FakeFirefly.calls if c[0] == "create_subscription")
    assert created["repeat_freq"] == "monthly" and created["currency_code"] == "EUR"
    rule = next(iter(FakeFirefly.rules.values()))["attributes"]
    assert {t["type"]: t["value"] for t in rule["triggers"]}["account_id"] == "11"
    # same name again → conflict, own or unknown accounts → refused
    assert (await app_client.post("/api/firefly/planning/subscriptions", json=body)).status_code == 409
    assert (await app_client.post("/api/firefly/planning/subscriptions", json={**body, "name": "X", "account_id": 999})).status_code == 400
    assert (await app_client.post("/api/firefly/planning/subscriptions",
                              json={**body, "name": "Y", "amount_min": "20"})).status_code == 400
    async with ff() as s:
        rows = (await s.execute(select(AuditLogORM).where(AuditLogORM.action_type == "firefly_planning"))).scalars().all()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_update_subscription_deactivates_and_changes_amounts(app_client, ff) -> None:
    FakeFirefly.subs = [{"id": "7", "attributes": {"name": "Gym", "amount_min": "30", "amount_max": "30",
                                                     "repeat_freq": "monthly", "active": True}}]
    r = await app_client.put("/api/firefly/planning/subscriptions/7", json={"amount_max": "34.90"})
    assert r.status_code == 200, r.text
    assert FakeFirefly.calls[-1] == ("update_subscription", "7", {"name": "Gym", "amount_min": "30.00", "amount_max": "34.90"})
    r = await app_client.put("/api/firefly/planning/subscriptions/7", json={"active": False})
    assert FakeFirefly.calls[-1][2] == {"name": "Gym", "active": False}
    assert (await app_client.put("/api/firefly/planning/subscriptions/8", json={"active": False})).status_code == 404


@pytest.mark.asyncio
async def test_create_budget_for_several_categories(app_client, ff) -> None:
    r = await app_client.post("/api/firefly/planning/budgets/preview", json={"categories": ["Groceries", "Eating out"]})
    assert r.status_code == 200 and r.json()["months"] == 12
    body = {"name": "Food", "categories": ["Groceries", "Eating out"], "amount": "320", "auto_type": "rollover"}
    r = await app_client.post("/api/firefly/planning/budgets", json=body)
    assert r.status_code == 200, r.text
    assert r.json() == {"id": 501, "name": "Food", "rules": 2, "applied": True}
    created = next(c[1] for c in FakeFirefly.calls if c[0] == "create_budget")
    assert created == {"name": "Food", "active": True, "auto_budget_type": "rollover", "auto_budget_amount": "320.00",
                       "auto_budget_period": "monthly", "auto_budget_currency_code": "EUR"}
    titles = sorted(r["attributes"]["title"] for r in FakeFirefly.rules.values())
    assert titles == ["Budget: Food ← Eating out", "Budget: Food ← Groceries"]
    trig = FakeFirefly.calls[-1]
    assert trig[0] == "trigger_group" and trig[2] == TODAY.replace(day=1).isoformat()
    # the categories are now taken; the name too
    r = await app_client.post("/api/firefly/planning/budgets", json={**body, "name": "Other"})
    assert r.status_code == 409 and "Groceries" in r.json()["detail"]
    assert (await app_client.post("/api/firefly/planning/budgets", json={**body, "categories": ["Rent"]})).status_code == 409
    # unknown category → 400, nothing written
    n = len(FakeFirefly.calls)
    assert (await app_client.post("/api/firefly/planning/budgets", json={**body, "name": "Z", "categories": ["Nope"]})).status_code == 400
    assert len(FakeFirefly.calls) == n
    # the overview now lists them as covered
    d = (await app_client.get("/api/firefly/planning", params={"refresh": True})).json()
    assert {c["category"]: c["covered_by"] for c in d["budgets"]["covered"]} == {"Groceries": "Food", "Eating out": "Food"}


@pytest.mark.asyncio
async def test_budget_rules_failure_removes_the_budget(app_client, ff) -> None:
    from backend.firefly.client import FireflyError

    async def boom(self, body):
        raise FireflyError("Firefly III returned HTTP 422", 422, "invalid")
    with patch.object(FakeFirefly, "create_rule", boom):
        r = await app_client.post("/api/firefly/planning/budgets", json={"name": "Food", "categories": ["Groceries"], "amount": "300"})
    assert r.status_code == 502
    assert ("delete_budget", "501") in FakeFirefly.calls


@pytest.mark.asyncio
async def test_update_budget_amount_only_for_auto_budgets(app_client, ff) -> None:
    FakeFirefly.budgets = [
        {"id": "3", "attributes": {"name": "Food", "auto_budget_type": "reset", "auto_budget_period": "monthly",
                                   "auto_budget_amount": "250", "active": True}},
        {"id": "4", "attributes": {"name": "Manual", "auto_budget_type": None, "active": True}},
    ]
    r = await app_client.put("/api/firefly/planning/budgets/3", json={"amount": "300"})
    assert r.status_code == 200, r.text
    assert FakeFirefly.calls[-1] == ("update_budget", "3", {"name": "Food", "auto_budget_type": "reset",
                                                             "auto_budget_period": "monthly", "auto_budget_amount": "300.00"})
    assert (await app_client.put("/api/firefly/planning/budgets/4", json={"amount": "300"})).status_code == 400


def test_dates_in_fake() -> None:
    FakeFirefly.reset()
    first = TODAY.replace(day=1)
    by_category: dict[str, list[date]] = {}
    for g in FakeFirefly.tx.values():
        t = g["attributes"]["transactions"][0]
        by_category.setdefault(t["category_name"], []).append(date.fromisoformat(t["date"][:10]))
    assert min(min(days) for days in by_category.values()) >= first - timedelta(days=370)
    # variable spending only in complete months, recurring payments up to today
    assert all(max(by_category[c]) < first for c in ("Groceries", "Eating out"))
    assert all(len(by_category[c]) == 12 and max(by_category[c]) <= TODAY for c in ("Media", "Rent"))


@pytest.mark.asyncio
async def test_writes_reuse_cached_bookings_and_update_them(app_client, ff) -> None:
    assert (await app_client.get("/api/firefly/planning")).status_code == 200
    body = {"name": "Streamflix", "account_id": 11, "amount_min": "12.99", "amount_max": "12.99",
            "frequency": "monthly", "anchor": "2026-01-03", "link_from": "2020-01-01"}
    assert (await app_client.post("/api/firefly/planning/subscriptions", json=body)).status_code == 200
    d = (await app_client.get("/api/firefly/planning")).json()
    assert [c for c in FakeFirefly.calls if c[0] == "list_transactions"] == [("list_transactions",)]  # loaded once
    assert [s["counterparty"] for s in d["subscriptions"]["covered"]] == ["Streamflix"]
    assert [s["counterparty"] for s in d["subscriptions"]["suggestions"]] == ["Landlord Example"]
    existing = d["subscriptions"]["existing"]
    assert existing[0]["name"] == "Streamflix" and existing[0]["payments"] == 12
