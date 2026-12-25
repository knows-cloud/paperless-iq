"""End-to-end matching run against a fake Firefly: upload → match → proposals."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from backend.orm_models import FireflyCategoryRuleORM

FIXTURE = (Path(__file__).parent / "fixtures" / "azad_items_synthetic.csv").read_text(encoding="utf-8")


def _group(gid, desc, amount, tx_type="withdrawal", splits=1, date="2026-03-03T23:00:00+00:00"):
    tx = {
        "transaction_journal_id": gid * 10, "type": tx_type, "date": date, "amount": amount,
        "description": desc, "notes": None, "currency_code": "EUR",
        "destination_name": "Example Shop", "source_name": "Example Shop", "tags": [],
    }
    return {"id": str(gid), "attributes": {"group_title": None, "transactions": [tx] * splits}}


GROUPS = {
    "withdrawal": [
        _group(1, "Shop 111.0000001.0000001 payment", "19.790000"),                       # exact, 3 lines
        _group(2, "Shop D01-0000003-0000003", "1111.05", date="2026-04-12T10:00:00+02:00"),  # 0.9 × → discount
        _group(3, "Grocery store", "12.00"),                                               # no order number
        _group(4, "Shop 111-0000001-0000001 already split", "5.00", splits=2),             # skipped
    ],
    "deposit": [
        _group(5, "Refund 111-0000001-0000001", "9.99", tx_type="deposit"),                # refund of the cable
    ],
}


class _FakeFirefly:
    calls: list[tuple[str, str, str]] = []  # noqa: RUF012 — test double

    async def list_transactions(self, start, end, tx_type="all"):
        _FakeFirefly.calls.append((start, end, tx_type))
        return GROUPS.get(tx_type, [])

    async def list_categories(self):
        return [{"attributes": {"name": n}} for n in ("Books", "Tech", "Household", "Media")]

    async def aclose(self):
        pass


class _FakeLLM:
    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def chat(self, messages, max_tokens, output_schema=None, images=None):
        self.prompts.append(messages[-1]["content"])
        return '{"results": [{"id": 0, "category": "Books"}]}'


class _Registry:
    def __init__(self, llm) -> None:
        self._llm = llm

    def for_llm(self):
        return self._llm


@pytest.fixture
def firefly(db_engine):
    from backend.main import _settings_svc
    saved = _settings_svc._config
    _settings_svc._config = saved.model_copy(update={"firefly_enabled": True, "firefly_timezone": "Europe/Berlin"})
    factory = async_sessionmaker(bind=db_engine, expire_on_commit=False)
    _FakeFirefly.calls = []
    with patch("backend.firefly.routes.context.client_from_config", lambda _c: _FakeFirefly()), \
         patch("backend.database.AsyncSessionLocal", factory):
        yield _settings_svc, factory
    _settings_svc._config = saved


async def _run(client) -> dict:
    assert (await client.post("/api/firefly/match")).status_code == 200
    for _ in range(200):
        state = (await client.get("/api/firefly/match")).json()
        if not state["running"]:
            return state
        await asyncio.sleep(0.01)
    raise AssertionError("matching did not finish")


async def _setup(client, factory) -> None:
    pid = (await client.post("/api/firefly/profiles", json={"name": "Amazon A"})).json()["id"]
    assert (await client.post("/api/firefly/uploads", json={"profile_id": pid, "content": FIXTURE})).status_code == 200
    async with factory() as s:
        s.add(FireflyCategoryRuleORM(kind="shop_category_prefix", pattern="Electronics", firefly_category="Tech"))
        s.add(FireflyCategoryRuleORM(kind="shop_category_prefix", pattern="Household", firefly_category="Household"))
        await s.commit()


@pytest.mark.asyncio
async def test_matching_builds_proposals(app_client, firefly) -> None:
    _svc, factory = firefly
    await _setup(app_client, factory)

    state = await _run(app_client)
    assert state["error"] is None, state
    st = state["stats"]
    assert st["orders_total"] == 3 and st["orders_matched"] == 2
    assert st["skipped_already_split"] == 1 and st["refunds_unmatched"] == 0
    assert [o["order_id"] for o in st["unmatched_orders"]] == ["222-0000002-0000002"]
    assert st["proposals_created"] == 3 and st["llm_queries"] == 0
    # fetch window: earliest order − 7 days, and only withdrawals + deposits
    assert _FakeFirefly.calls[0][0] == "2026-02-23" and {c[2] for c in _FakeFirefly.calls} == {"withdrawal", "deposit"}

    body = (await app_client.get("/api/firefly/proposals")).json()
    by_group = {p["tx_group_id"]: p for p in body["items"]}

    exact = by_group[1]
    assert exact["confidence"] == "high" and exact["reasons"] == [] and exact["tx_date"] == "2026-03-04"
    assert [(s["amount"], s["category"]) for s in exact["splits"]] == [
        ("9.99", "Tech"), ("4.90", "Household"), ("4.90", "Household"),
    ]

    # no rule and LLM fallback off → unmapped → low confidence
    discount = by_group[2]
    assert discount["confidence"] == "low"
    assert set(discount["reasons"]) == {"discount", "unmapped_category"}
    assert discount["splits"][0]["amount"] == "1111.05" and discount["splits"][0]["category"] is None

    refund = by_group[5]
    assert refund["tx_type"] == "deposit" and refund["confidence"] == "high"
    assert refund["splits"][0]["category"] == "Tech" and refund["reasons"] == ["refund"]

    assert body["counts"] == {"pending:high": 2, "pending:low": 1}


@pytest.mark.asyncio
async def test_llm_fallback_creates_rules_and_rerun_is_idempotent(app_client, firefly) -> None:
    from backend.main import app
    svc, factory = firefly
    await _setup(app_client, factory)
    svc._config = svc._config.model_copy(update={"firefly_llm_fallback": True})
    llm = _FakeLLM()
    app.state.providers = _Registry(llm)

    st = (await _run(app_client))["stats"]
    assert st["llm_queries"] == 1 and st["llm_rules_created"] == 1
    # only titles and shop categories go to the LLM — no bank data
    assert "Test e-book" in llm.prompts[0] and "Kindle Store › eBooks" in llm.prompts[0]
    assert "1111.05" not in llm.prompts[0] and "Example Shop" not in llm.prompts[0]

    body = (await app_client.get("/api/firefly/proposals", params={"confidence": "medium"})).json()
    [p] = body["items"]
    assert p["splits"][0]["category"] == "Books" and p["splits"][0]["category_source"] == "llm"
    assert set(p["reasons"]) == {"discount", "llm_category"}

    # second run: the stored LLM rule is used, nothing is created twice
    st2 = (await _run(app_client))["stats"]
    assert st2["proposals_created"] == 0 and st2["proposals_updated"] == 3
    assert st2["llm_queries"] == 0 and len(llm.prompts) == 1


@pytest.mark.asyncio
async def test_deleting_upload_removes_pending_proposals(app_client, firefly) -> None:
    _svc, factory = firefly
    await _setup(app_client, factory)
    await _run(app_client)
    [upload] = (await app_client.get("/api/firefly/uploads")).json()
    await app_client.delete(f"/api/firefly/uploads/{upload['id']}")
    st = (await _run(app_client))["stats"]
    assert st["orders_total"] == 0
    assert (await app_client.get("/api/firefly/proposals")).json()["total"] == 0


@pytest.mark.asyncio
async def test_rules_crud_and_counts(app_client, firefly) -> None:
    _svc, factory = firefly
    await _setup(app_client, factory)
    rules = (await app_client.get("/api/firefly/rules")).json()
    counts = {r["pattern"]: r["items"] for r in rules}
    assert counts == {"Electronics": 1, "Household": 2}

    r = await app_client.post("/api/firefly/rules", json={"kind": "shop_category_prefix", "pattern": "Kindle Store›eBooks", "category": "Books"})
    assert r.status_code == 200 and r.json()["pattern"] == "Kindle Store › eBooks" and r.json()["source"] == "manual"
    dup = await app_client.post("/api/firefly/rules", json={"kind": "shop_category_prefix", "pattern": "Kindle Store › eBooks", "category": "Media"})
    assert dup.status_code == 400 and "already exists" in dup.json()["detail"]
    typo = await app_client.post("/api/firefly/rules", json={"kind": "keyword", "pattern": "cable", "category": "Tehc"})
    assert typo.status_code == 400 and "does not exist in Firefly" in typo.json()["detail"]
    bad = await app_client.post("/api/firefly/rules", json={"kind": "regex", "pattern": "x", "category": "X"})
    assert bad.status_code == 422

    rid = r.json()["id"]
    upd = (await app_client.put(f"/api/firefly/rules/{rid}", json={"category": "Media"})).json()
    assert upd["category"] == "Media"
    await app_client.delete(f"/api/firefly/rules/{rid}")
    assert len((await app_client.get("/api/firefly/rules")).json()) == 2


@pytest.mark.asyncio
async def test_categories_route(app_client, firefly) -> None:
    assert (await app_client.get("/api/firefly/categories")).json() == ["Books", "Household", "Media", "Tech"]


@pytest.mark.asyncio
async def test_bulk_confirm_only_touches_llm_rules(app_client, firefly) -> None:
    _svc, factory = firefly
    async with factory() as s:
        s.add_all([
            FireflyCategoryRuleORM(kind="asin", pattern="A1", firefly_category="Tech", source="llm"),
            FireflyCategoryRuleORM(kind="asin", pattern="A2", firefly_category="Tech", source="llm"),
            FireflyCategoryRuleORM(kind="asin", pattern="A3", firefly_category="Tech", source="learned"),
        ])
        await s.commit()
    rules = (await app_client.get("/api/firefly/rules")).json()
    ids = [r["id"] for r in rules if r["pattern"] in ("A1", "A3")]
    assert (await app_client.post("/api/firefly/rules/confirm", json={"ids": ids})).json() == {"confirmed": 1}
    src = {r["pattern"]: r["source"] for r in (await app_client.get("/api/firefly/rules")).json()}
    assert src == {"A1": "manual", "A2": "llm", "A3": "learned"}
