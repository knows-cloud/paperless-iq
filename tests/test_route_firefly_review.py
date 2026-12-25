"""Review → approve (incl. sample) → apply → revert against an in-memory Firefly."""

from __future__ import annotations

import asyncio
import copy
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from backend.orm_models import AuditLogORM, FireflyCategoryRuleORM, FireflyProposalORM

FIXTURE = (Path(__file__).parent / "fixtures" / "azad_items_synthetic.csv").read_text(encoding="utf-8")


def _tx(jid, desc, amount, tx_type="withdrawal", date="2026-03-03T23:00:00+00:00"):
    return {
        "transaction_journal_id": str(jid), "type": tx_type, "date": date, "amount": amount,
        "description": desc, "notes": "bank note", "currency_code": "EUR",
        "source_id": "1", "source_name": "Giro", "destination_id": "2", "destination_name": "Example Shop",
        "tags": ["feed:bank"], "category_name": "Shopping",
    }


class FakeFirefly:
    """Keeps groups in memory and applies PUTs like Firefly does:
    listed journals are updated, journals without id are created, the rest deleted."""

    groups: dict[str, dict] = {}
    puts: list[tuple[str, dict]] = []
    next_jid = 100
    fail_put: bool = False

    @classmethod
    def reset(cls):
        cls.groups = {
            "1": {"id": "1", "attributes": {"group_title": None, "transactions": [_tx(10, "Shop 111.0000001.0000001", "19.79")]}},
            "2": {"id": "2", "attributes": {"group_title": None, "transactions": [
                _tx(20, "Shop D01-0000003-0000003", "1111.05", date="2026-04-12T10:00:00+02:00")]}},
        }
        cls.puts, cls.next_jid, cls.fail_put = [], 100, False

    async def list_transactions(self, start, end, tx_type="all"):
        return [copy.deepcopy(g) for g in self.groups.values()
                if g["attributes"]["transactions"][0]["type"] == tx_type]

    async def list_categories(self):
        return [{"attributes": {"name": n}} for n in ("Books", "Tech", "Household", "Media")]

    async def list_rule_groups(self):
        return []

    async def get_group(self, gid):
        return copy.deepcopy(self.groups[str(gid)])

    async def put_group(self, gid, body):
        from backend.firefly.client import FireflyError
        if FakeFirefly.fail_put:
            raise FireflyError("Firefly III returned HTTP 422", 422, "boom")
        FakeFirefly.puts.append((str(gid), copy.deepcopy(body)))
        g = self.groups[str(gid)]
        old = {t["transaction_journal_id"]: t for t in g["attributes"]["transactions"]}
        new = []
        for t in body["transactions"]:
            if t.get("transaction_journal_id"):
                cur = {**old[t["transaction_journal_id"]], **t}
            else:
                FakeFirefly.next_jid += 1
                cur = {**_tx(FakeFirefly.next_jid, "", "0"), **t, "transaction_journal_id": str(FakeFirefly.next_jid)}
            new.append(cur)
        g["attributes"]["transactions"] = new
        if "group_title" in body:
            g["attributes"]["group_title"] = body["group_title"]
        return copy.deepcopy(g)

    async def aclose(self):
        pass


@pytest.fixture
def ff(db_engine):
    from backend.main import _settings_svc
    saved = _settings_svc._config
    _settings_svc._config = saved.model_copy(update={"firefly_enabled": True, "firefly_timezone": "Europe/Berlin"})
    factory = async_sessionmaker(bind=db_engine, expire_on_commit=False)
    FakeFirefly.reset()
    from backend.main import _firefly_router
    _firefly_router.reset_caches()
    with patch("backend.firefly.routes.context.client_from_config", lambda _c: FakeFirefly()), \
         patch("backend.database.AsyncSessionLocal", factory):
        yield factory
    _settings_svc._config = saved


async def _job(client, path, json=None) -> dict:
    r = await client.post(path, json=json if json is not None else {})
    assert r.status_code == 200, r.text
    for _ in range(300):
        state = (await client.get("/api/firefly/job")).json()
        if not state["running"]:
            assert state["error"] is None, state
            return state["stats"]
        await asyncio.sleep(0.01)
    raise AssertionError("job did not finish")


async def _prepare(client, factory) -> dict[int, dict]:
    pid = (await client.post("/api/firefly/profiles", json={"name": "Amazon A"})).json()["id"]
    await client.post("/api/firefly/uploads", json={"profile_id": pid, "content": FIXTURE})
    async with factory() as s:
        s.add_all([
            FireflyCategoryRuleORM(kind="shop_category_prefix", pattern="Electronics", firefly_category="Tech"),
            FireflyCategoryRuleORM(kind="shop_category_prefix", pattern="Household", firefly_category="Household"),
        ])
        await s.commit()
    await _job(client, "/api/firefly/match")
    items = (await client.get("/api/firefly/proposals")).json()["items"]
    return {p["tx_group_id"]: p for p in items}


@pytest.mark.asyncio
async def test_edit_approve_apply_revert(app_client, ff) -> None:
    props = await _prepare(app_client, ff)
    exact, ebook = props[1], props[2]

    # unmapped split blocks approval
    r = (await app_client.post("/api/firefly/proposals/status", json={"ids": [ebook["id"]], "action": "approve"})).json()
    assert r["changed"] == 0 and r["skipped"][0]["reason"] == "category missing"

    # edit → approve → learned ASIN rule
    e = (await app_client.put(f"/api/firefly/proposals/{ebook['id']}/splits/0", json={"category": "Books"})).json()
    assert e["splits"][0]["category_source"] == "edited" and e["splits"][0]["suggested"] is None
    r = (await app_client.post("/api/firefly/proposals/status", json={"ids": [exact["id"], ebook["id"]], "action": "approve"})).json()
    assert r["changed"] == 2 and r["learned_rules"] == 1
    rules = {x["pattern"]: x for x in (await app_client.get("/api/firefly/rules")).json()}
    assert rules["B000000004"]["source"] == "learned" and rules["B000000004"]["category"] == "Books"
    # approved proposals can no longer be edited
    assert (await app_client.put(f"/api/firefly/proposals/{exact['id']}/splits/0", json={"category": "X"})).status_code == 400

    st = await _job(app_client, "/api/firefly/apply")
    assert st == {"applied": 2, "failed": 0, "errors": [], "dates": ["2026-03-04", "2026-04-12"],
                  "budgets": {"status": "no_group"}}
    gid, body = FakeFirefly.puts[0]
    assert gid == "1" and body["group_title"] == "Amazon 111-0000001-0000001"
    assert body["apply_rules"] is False and body["fire_webhooks"] is False
    txs = body["transactions"]
    assert [t["amount"] for t in txs] == ["9.99", "4.90", "4.90"]
    assert txs[0]["transaction_journal_id"] == "10" and "transaction_journal_id" not in txs[1]
    assert txs[1]["source_id"] == "1" and txs[1]["destination_id"] == "2" and txs[1]["date"] == "2026-03-03T23:00:00+00:00"
    assert txs[0]["tags"] == ["feed:bank", "piq:split", "piq:amazon"]
    assert "ASIN: B000000001" in txs[0]["notes"] and txs[0]["notes"].endswith("bank note")
    assert len(FakeFirefly.groups["1"]["attributes"]["transactions"]) == 3

    applied = (await app_client.get("/api/firefly/proposals", params={"status": "applied"})).json()
    assert applied["total"] == 2 and all(p["revertible"] for p in applied["items"])

    # a rerun of matching leaves applied bookings alone
    st = await _job(app_client, "/api/firefly/match")
    assert st["skipped_already_split"] == 2 and st["proposals_created"] == 0

    st = await _job(app_client, "/api/firefly/revert", {"ids": [exact["id"]]})
    assert st == {"reverted": 1, "failed": 0, "errors": []}
    g1 = FakeFirefly.groups["1"]["attributes"]["transactions"]
    assert len(g1) == 1 and g1[0]["amount"] == "19.79" and g1[0]["category_name"] == "Shopping"
    assert g1[0]["tags"] == ["feed:bank"] and g1[0]["notes"] == "bank note"

    async with ff() as s:
        actions = [a for (a,) in (await s.execute(select(AuditLogORM.action_type))).all()]
    assert actions.count("firefly_apply") == 2 and actions.count("firefly_revert") == 1

    # reverted → reset → pending again
    r = (await app_client.post("/api/firefly/proposals/status", json={"ids": [exact["id"]], "action": "reset"})).json()
    assert r["changed"] == 1


@pytest.mark.asyncio
async def test_apply_refuses_changed_booking_and_reports_errors(app_client, ff) -> None:
    props = await _prepare(app_client, ff)
    exact = props[1]
    await app_client.post("/api/firefly/proposals/status", json={"ids": [exact["id"]], "action": "approve"})
    FakeFirefly.groups["1"]["attributes"]["transactions"][0]["amount"] = "20.00"
    st = await _job(app_client, "/api/firefly/apply")
    assert st["failed"] == 1 and "amount changed" in st["errors"][0]["error"]
    assert FakeFirefly.puts == []

    # Firefly rejects the PUT → failed, snapshot kept, retry possible after reset
    FakeFirefly.groups["1"]["attributes"]["transactions"][0]["amount"] = "19.79"
    await app_client.post("/api/firefly/proposals/status", json={"ids": [exact["id"]], "action": "reset"})
    await app_client.post("/api/firefly/proposals/status", json={"ids": [exact["id"]], "action": "approve"})
    FakeFirefly.fail_put = True
    st = await _job(app_client, "/api/firefly/apply")
    assert st["failed"] == 1 and "422" in st["errors"][0]["error"]
    p = (await app_client.get("/api/firefly/proposals", params={"status": "failed"})).json()["items"][0]
    assert p["revertible"] is True


@pytest.mark.asyncio
async def test_sample_bulk_approval(app_client, ff) -> None:
    await _prepare(app_client, ff)
    # build a population of 12 high-confidence proposals
    async with ff() as s:
        base = (await s.execute(select(FireflyProposalORM).where(FireflyProposalORM.tx_group_id == 1))).scalar_one()
        for i in range(11):
            s.add(FireflyProposalORM(
                tx_group_id=1000 + i, journal_id=5000 + i, tx_type="withdrawal", tx_date=base.tx_date,
                amount=base.amount, description="x", status="pending", confidence="high",
                reasons="[]", order_ids=base.order_ids, splits_json=base.splits_json,
            ))
        await s.commit()

    d = (await app_client.post("/api/firefly/proposals/sample", json={"confidence": "high"})).json()
    assert d["population"] == 12 and len(d["sample"]) == 10

    # two corrected sample proposals → stop, show the rule
    for p in d["sample"][:2]:
        await app_client.put(f"/api/firefly/proposals/{p['id']}/splits/0", json={"category": "Media"})
    r = (await app_client.post(f"/api/firefly/proposals/sample/{d['token']}/commit")).json()
    assert r["approved"] is False and r["corrected"] == 2
    [c] = r["corrections"]
    assert c["suggested"] == "Tech" and c["corrected_to"] == ["Media"] and c["rule"]["pattern"] == "Electronics"

    # undo one correction → one left → whole population approved
    await app_client.put(f"/api/firefly/proposals/{d['sample'][1]['id']}/splits/0", json={"category": "Tech"})
    r = (await app_client.post(f"/api/firefly/proposals/sample/{d['token']}/commit")).json()
    assert r["approved"] is True and r["changed"] == 12
    assert (await app_client.post(f"/api/firefly/proposals/sample/{d['token']}/commit")).status_code == 404


def test_sample_size_bounds() -> None:
    from backend.firefly.review import sample_size
    assert [sample_size(n) for n in (0, 3, 10, 100, 300, 2000)] == [0, 3, 10, 10, 15, 30]


@pytest.mark.asyncio
async def test_unknown_categories_are_refused(app_client, ff) -> None:
    props = await _prepare(app_client, ff)
    exact, ebook = props[1], props[2]
    r = await app_client.put(f"/api/firefly/proposals/{ebook['id']}/splits/0", json={"category": "Bokos"})
    assert r.status_code == 400 and "does not exist in Firefly" in r.json()["detail"]

    # a rule category that no longer exists in Firefly blocks approval …
    async with ff() as s:
        p = await s.get(FireflyProposalORM, exact["id"])
        p.splits_json = p.splits_json.replace('"Tech"', '"Gone"')
        await s.commit()
    r = (await app_client.post("/api/firefly/proposals/status", json={"ids": [exact["id"]], "action": "approve"})).json()
    assert r["changed"] == 0 and r["skipped"][0]["reason"] == "unknown category: Gone"

    # … and apply re-checks (category deleted after approval)
    async with ff() as s:
        p = await s.get(FireflyProposalORM, exact["id"])
        p.status = "approved"
        await s.commit()
    st = await _job(app_client, "/api/firefly/apply")
    assert st["failed"] == 1 and "does not exist in Firefly: Gone" in st["errors"][0]["error"]
    assert FakeFirefly.puts == []
