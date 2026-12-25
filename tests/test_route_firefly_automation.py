"""Post-import automation: description rules, split rules, rule-group re-run, undo."""

from __future__ import annotations

import asyncio
import copy
from decimal import Decimal
from typing import ClassVar
from unittest.mock import patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from backend.firefly import automation as am

TODAY = "2026-03-10T10:00:00+01:00"


def _tx(jid, desc, amount, dest=50, dest_name="Example Bank", notes=None, kind="withdrawal"):
    return {"transaction_journal_id": str(jid), "type": kind, "date": TODAY, "amount": amount, "description": desc,
            "notes": notes, "source_id": "1", "source_name": "Checking", "destination_id": str(dest),
            "destination_name": dest_name, "currency_code": "EUR", "tags": ["bank"], "category_name": None}


class FakeFirefly:
    tx: ClassVar[dict[str, dict]] = {}
    calls: ClassVar[list[tuple]] = []
    groups: ClassVar[list[dict]] = []

    @classmethod
    def reset(cls):
        cls.tx = {
            "1": {"id": "1", "attributes": {"group_title": None, "transactions": [
                _tx(10, "mandateref:X1,creditor:Y,purpose:Rent March", "900.00", dest=60, dest_name="Landlord")]}},
            "2": {"id": "2", "attributes": {"group_title": None, "transactions": [
                _tx(20, "Instalment 03/2026", "1250.75", notes="Principal 250,25 Interest 1.000,50")]}},
            "3": {"id": "3", "attributes": {"group_title": None, "transactions": [
                _tx(30, "Instalment 02/2026 Principal 960,00 Interest 1.300,00", "1250.75")]}},  # sum mismatch
            "4": {"id": "4", "attributes": {"group_title": None, "transactions": [
                _tx(40, "Coffee", "3.20", dest=70, dest_name="Cafe")]}},
        }
        cls.calls = []
        cls.groups = [{"id": "7", "attributes": {"title": "Default rules"}},
                      {"id": "8", "attributes": {"title": "Notes rules"}},
                      {"id": "9", "attributes": {"title": "Old rules", "active": False}}]
        cls.rules = {"7": [{"id": "1", "attributes": {"title": "Savings plan", "actions": [{"type": "set_category"}]}}],
                     "8": [{"id": "2", "attributes": {"title": "Add marker", "actions": [{"type": "append_notes"}]}}],
                     "9": []}

    async def list_transactions(self, start, end, kind="all"):
        return [copy.deepcopy(g) for g in self.tx.values() if g["attributes"]["transactions"][0]["type"] == kind]

    async def list_categories(self):
        return [{"attributes": {"name": n}} for n in ("Housing", "Loan interest")]

    async def list_rule_groups(self):
        return copy.deepcopy(self.groups)

    async def list_group_rules(self, gid):
        return copy.deepcopy(self.rules[str(gid)])

    async def trigger_rule_group(self, gid, start, end):
        FakeFirefly.calls.append(("trigger", str(gid)))

    async def put_group(self, gid, body):
        FakeFirefly.calls.append(("put_group", str(gid), copy.deepcopy(body)))
        g = self.tx[str(gid)]
        old = {t["transaction_journal_id"]: t for t in g["attributes"]["transactions"]}
        new = []
        for i, t in enumerate(body["transactions"]):
            jid = t.get("transaction_journal_id") or f"{gid}9{i}"
            new.append({**old.get(str(jid), {}), **{k: v for k, v in t.items()}, "transaction_journal_id": str(jid)})
        g["attributes"]["transactions"] = new
        return copy.deepcopy(g)

    async def aclose(self):
        pass


@pytest.fixture
def ff(db_engine):
    from backend.main import _firefly_router, _settings_svc
    saved = _settings_svc._config
    _settings_svc._config = saved.model_copy(update={"firefly_enabled": True, "firefly_rerun_mode": "selected", "firefly_rerun_groups": ["Default rules", "Gone"]})
    factory = async_sessionmaker(bind=db_engine, expire_on_commit=False)
    FakeFirefly.reset()
    _firefly_router.reset_caches()
    with patch("backend.firefly.routes.context.client_from_config", lambda _c: FakeFirefly()), \
         patch("backend.database.AsyncSessionLocal", factory):
        yield factory
    _settings_svc._config = saved


async def _job(client) -> dict:
    for _ in range(300):
        state = (await client.get("/api/firefly/job")).json()
        if not state["running"]:
            assert state["error"] is None, state
            return state["stats"]
        await asyncio.sleep(0.01)
    raise AssertionError("job did not finish")


DESC_RULE = {"kind": "description", "name": "Bank purpose", "config": {"contains": "purpose:", "after": "purpose:"}}
SPLIT_RULE = {"kind": "split", "name": "Loan", "config": {
    "account_id": 50, "template": "Principal {principal} Interest {interest}",
    "parts": [{"amount": "principal", "destination_id": 80, "category": "Housing", "tags": ["principal"]},
              {"amount": "interest", "category": "Loan interest"}]}}


# ── pure helpers ─────────────────────────────────────────────────────────────

def test_validate_config_rejects_bad_split_rules() -> None:
    with pytest.raises(am.AutomationError):
        am.validate_config("split", {"account_id": 1, "template": "Only {one}", "parts": [{"amount": "one"}]})
    with pytest.raises(am.AutomationError):
        am.validate_config("split", {"account_id": 1, "template": "{a}{b}", "parts": [{"amount": "a"}, {"amount": "b"}]})
    with pytest.raises(am.AutomationError):
        am.validate_config("split", {"account_id": 1, "template": "A {a} B {b}", "parts": [{"amount": "a"}]})
    with pytest.raises(am.AutomationError):
        am.validate_config("description", {"contains": ""})
    cfg = am.validate_config("split", SPLIT_RULE["config"])
    assert cfg["parts"][1]["destination_id"] == 50  # default: the counterparty itself


def test_template_regex_reads_both_number_styles() -> None:
    rx = am.template_regex("Principal {p} Interest {i}")
    m = rx.search("x  principal 250,25   INTEREST 1.000,50 y")
    assert m and (m.group("p"), m.group("i")) == ("250,25", "1.000,50")
    assert rx.search("Principal 1,234.50 Interest 12").group("i") == "12"


def test_template_regex_is_fast_on_hostile_input() -> None:
    import time
    rx = am.template_regex("Principal {p} Interest {i}")
    t0 = time.monotonic()
    rx.search("Principal " + "1" * 3000 + "x")
    rx.search("Principal " + "1." * 1500)
    assert time.monotonic() - t0 < 1


def test_describe() -> None:
    cfg = am.validate_config("description", {"contains": "purpose:", "after": "purpose:", "until": ",ref"})
    assert am.describe(cfg, _tx(1, "a:1,purpose: Rent March ,ref:9", "1")) == "Rent March"
    assert am.describe(cfg, _tx(1, "Rent March", "1")) is None
    only = am.validate_config("description", {"contains": "purpose:", "after": "purpose:", "account_id": 99})
    assert am.describe(only, _tx(1, "purpose:x", "1")) is None


# ── routes ───────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_rules_crud_and_preview(app_client, ff) -> None:
    r = (await app_client.post("/api/firefly/automation/rules", json=SPLIT_RULE)).json()
    bad_cat = await app_client.post("/api/firefly/automation/rules", json={**SPLIT_RULE, "config": {
        **SPLIT_RULE["config"], "parts": [{"amount": "principal", "category": "Typo"}, {"amount": "interest"}]}})
    assert bad_cat.status_code == 400
    preview = (await app_client.post(f"/api/firefly/automation/rules/{r['id']}/test")).json()
    assert [c["group_id"] for c in preview["changes"]] == [2]
    assert preview["changes"][0]["parts"][0]["amount"] == "250.25"
    assert preview["skipped"][0]["group_id"] == 3 and "add up" in preview["skipped"][0]["reason"]
    assert FakeFirefly.calls == []  # preview never writes
    upd = await app_client.put(f"/api/firefly/automation/rules/{r['id']}", json={**SPLIT_RULE, "active": False})
    assert upd.json()["active"] is False
    assert (await app_client.get("/api/firefly/automation/rules")).json()[0]["name"] == "Loan"


@pytest.mark.asyncio
async def test_pipeline_dry_run_then_apply_and_undo(app_client, ff) -> None:
    await app_client.post("/api/firefly/automation/rules", json=DESC_RULE)
    await app_client.post("/api/firefly/automation/rules", json=SPLIT_RULE)

    await app_client.post("/api/firefly/automation/run", json={"dry_run": True})
    dry = await _job(app_client)
    assert len(dry["description"]["changes"]) == 1 and len(dry["split"]["changes"]) == 1
    assert dry["rerun"] == [{"group": "Gone", "status": "missing"}, {"group": "Default rules", "status": "would_run"}]
    assert FakeFirefly.calls == []

    await app_client.post("/api/firefly/automation/run", json={"dry_run": False})
    st = await _job(app_client)
    assert st["rerun"][1]["status"] == "ran" and ("trigger", "7") in FakeFirefly.calls
    t1 = FakeFirefly.tx["1"]["attributes"]["transactions"][0]
    assert t1["description"] == "Rent March" and t1["notes"] == "mandateref:X1,creditor:Y,purpose:Rent March"
    parts = FakeFirefly.tx["2"]["attributes"]["transactions"]
    assert [(p["amount"], p["destination_id"], p.get("category_name")) for p in parts] == [
        ("250.25", "80", "Housing"), ("1000.50", "50", "Loan interest")]
    assert parts[0]["transaction_journal_id"] == "20" and "piq:split-rule" in parts[0]["tags"]
    body = next(c[2] for c in FakeFirefly.calls if c[0] == "put_group" and c[1] == "2")
    assert body["apply_rules"] is False and body["transactions"][1]["type"] == "withdrawal"

    log = (await app_client.get("/api/firefly/automation/log")).json()
    split_entry = next(e for e in log if e["kind"] == "split")
    r = await app_client.post(f"/api/firefly/automation/log/{split_entry['id']}/revert")
    assert r.status_code == 200 and r.json()["status"] == "reverted"
    [restored] = FakeFirefly.tx["2"]["attributes"]["transactions"]
    assert restored["amount"] == "1250.75" and restored["destination_id"] == "50"
    again = await app_client.post(f"/api/firefly/automation/log/{split_entry['id']}/revert")
    assert again.status_code == 400

    # second run: description already clean, group 2 no longer… it is single again → would split again
    await app_client.post("/api/firefly/automation/run", json={"dry_run": True})
    st2 = await _job(app_client)
    assert st2["description"]["changes"] == []


@pytest.mark.asyncio
async def test_split_amounts_are_exact(app_client, ff) -> None:
    cfg = am.validate_config("split", SPLIT_RULE["config"])
    plan = am.plan_split(cfg, FakeFirefly.tx["2"], am.template_regex(cfg["template"]))
    assert isinstance(plan, am.SplitPlan)
    assert sum(v for _p, v in plan.parts) == Decimal("1250.75")
    assert am.plan_split(cfg, FakeFirefly.tx["4"], am.template_regex(cfg["template"])) is None


@pytest.mark.parametrize("template", ["P {a}.{b}", "P {a} , {b}", "P {a} 1 {b}", "P {a}{b}"])
def test_placeholders_need_a_word_between_them(template) -> None:
    with pytest.raises(am.AutomationError):
        am.validate_config("split", {"account_id": 1, "template": template, "parts": [{"amount": "a"}, {"amount": "b"}]})


def test_placeholder_count_is_capped() -> None:
    names = [f"p{i}" for i in range(7)]
    template = " ".join(f"word{chr(97 + i)} {{{n}}}" for i, n in enumerate(names))
    with pytest.raises(am.AutomationError):
        am.validate_config("split", {"account_id": 1, "template": template, "parts": [{"amount": n} for n in names]})


@pytest.mark.asyncio
async def test_try_rule_on_sample_text(app_client, ff) -> None:
    url = "/api/firefly/automation/try"
    ok = (await app_client.post(url, json={**SPLIT_RULE, "text": "Loan 123 Principal 1.000,50 Interest 99,50", "amount": "1100"})).json()
    assert ok["matched"] and [p["amount"] for p in ok["parts"]] == ["1000.50", "99.50"]
    assert [p["destination_id"] for p in ok["parts"]] == [80, 50]
    off = (await app_client.post(url, json={**SPLIT_RULE, "text": "Principal 1.000,50 Interest 99,50", "amount": "1000"})).json()
    assert off["matched"] and "add up" in off["reason"]
    miss = (await app_client.post(url, json={**SPLIT_RULE, "text": "Coffee", "amount": "3"})).json()
    assert miss == {"matched": False, "reason": None}
    desc = (await app_client.post(url, json={**DESC_RULE, "text": "SEPA purpose: Rent March"})).json()
    assert desc == {"matched": True, "description": "Rent March"}
    bad = await app_client.post(url, json={**SPLIT_RULE, "config": {"template": "{a}{b}"}, "text": "x"})
    assert bad.status_code == 400
    assert FakeFirefly.calls == []


def test_amounts_without_thousands_separator() -> None:
    rx = am.template_regex("Principal {p} Interest {i}")
    for text, want in [("Principal 250,25 Interest 1000,50", ("250,25", "1000,50")),
                       ("Principal 250.25 Interest 1000.50 EUR", ("250.25", "1000.50")),
                       ("Principal 250 Interest 12345,67", ("250", "12345,67")),
                       ("Principal 1 000,50 Interest 1,000.50", ("1 000,50", "1,000.50"))]:
        m = rx.search(text)
        assert m and (m.group("p"), m.group("i")) == want, text
    cfg = am.validate_config("split", SPLIT_RULE["config"])
    plan = am.split_text(cfg, am.template_regex(cfg["template"]),
                         "purpose:SERVICES, IN EUR: Principal 250,25 Interest 1000,50", Decimal("-1250.75"))
    assert isinstance(plan, am.SplitPlan)


@pytest.mark.asyncio
async def test_auto_rerun_skips_unsafe_and_inactive_groups(app_client, ff) -> None:
    from backend.main import _settings_svc
    await app_client.post("/api/firefly/automation/rules", json=DESC_RULE)
    _settings_svc._config = _settings_svc._config.model_copy(update={"firefly_rerun_mode": "auto"})
    await app_client.post("/api/firefly/automation/run", json={"dry_run": False})
    st = await _job(app_client)
    by = {r["group"]: r for r in st["rerun"]}
    assert by["Default rules"]["status"] == "ran" and by["Notes rules"]["status"] == "not_repeatable"
    assert by["Notes rules"]["rules"] == ["Add marker"] and "Old rules" not in by
    assert ("trigger", "7") in FakeFirefly.calls and ("trigger", "8") not in FakeFirefly.calls


@pytest.mark.asyncio
async def test_no_rerun_without_description_changes(app_client, ff) -> None:
    await app_client.post("/api/firefly/automation/run", json={"dry_run": False})
    st = await _job(app_client)
    assert st["rerun"] == [] and not any(c[0] == "trigger" for c in FakeFirefly.calls)


@pytest.mark.asyncio
async def test_budget_rules_run_at_the_end_of_every_automation(app_client, ff) -> None:
    await app_client.post("/api/firefly/automation/run", json={"dry_run": False})
    assert (await _job(app_client))["budgets"] == {"status": "no_group"}
    FakeFirefly.groups.append({"id": "12", "attributes": {"title": "PIQ – budgets"}})
    FakeFirefly.rules["12"] = []
    await app_client.post("/api/firefly/automation/run", json={"dry_run": True})
    assert (await _job(app_client))["budgets"]["status"] == "would_run"
    assert ("trigger", "12") not in FakeFirefly.calls
    await app_client.post("/api/firefly/automation/run", json={"dry_run": False, "days": 10})
    st = await _job(app_client)
    assert st["budgets"]["status"] == "ran" and ("trigger", "12") in FakeFirefly.calls  # even without text changes
    from datetime import date, timedelta
    assert date.fromisoformat(st["budgets"]["end"]) - date.fromisoformat(st["budgets"]["start"]) == timedelta(days=10)
