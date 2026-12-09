"""Spellings, patterns, rename and merge of counterparties against an in-memory Firefly."""

from __future__ import annotations

import asyncio
import copy
from typing import ClassVar
from unittest.mock import patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from backend.firefly import aliases as al
from backend.firefly.client import FireflyError


def _acc(aid, name, kind="expense", notes=None):
    return {"id": str(aid), "attributes": {"name": name, "type": kind, "active": True,
                                           "last_activity": "2026-12-01T10:00:00+01:00", "notes": notes}}


def _tx(jid, kind, cp_id):
    side = "destination" if kind == "withdrawal" else "source"
    other = "source" if side == "destination" else "destination"
    return {"transaction_journal_id": str(jid), "type": kind, f"{side}_id": str(cp_id), f"{other}_id": "1",
            "description": f"tx {jid}", "category_name": None}


class FakeFirefly:
    accounts: ClassVar[dict[str, dict]] = {}
    tx: ClassVar[dict[str, dict]] = {}
    calls: ClassVar[list[tuple]] = []
    next_id = 900

    @classmethod
    def reset(cls):
        cls.accounts = {a["id"]: a for a in [
            _acc(10, "Deliverio", notes="Stammkunde\npiq:pattern *Deliverio*"),
            _acc(11, "VISA DELIVERIO.EXAMPLE 8F3K2"),
            _acc(12, "Northgas", notes="piq:pattern *Northgas*\npiq:exclude *Northgas Tools*"),
            _acc(13, "Northgas Tools GmbH"),
            _acc(14, "Greenmart Markt GmbH"),
            _acc(15, "VISA GREENMART MARKT 4711"),
            _acc(16, "Deliverio", "revenue"),
        ]}
        cls.tx = {
            "1": {"id": "1", "attributes": {"group_title": None, "transactions": [_tx(100, "withdrawal", 11)]}},
            "2": {"id": "2", "attributes": {"group_title": "Split", "transactions": [
                _tx(200, "withdrawal", 11), _tx(201, "withdrawal", 14)]}},
            "3": {"id": "3", "attributes": {"group_title": None, "transactions": [_tx(300, "withdrawal", 14)]}},
        }
        cls.calls, cls.next_id = [], 900
        cls.prefs = {}

    async def list_accounts(self, kind="all"):
        return [copy.deepcopy(a) for a in self.accounts.values() if a["attributes"]["type"] == kind]

    async def get_account(self, aid):
        if str(aid) not in self.accounts:
            raise FireflyError("Firefly III returned HTTP 404", 404)
        return copy.deepcopy(self.accounts[str(aid)])

    async def create_account(self, name, kind, notes=""):
        FakeFirefly.next_id += 1
        a = _acc(FakeFirefly.next_id, name, kind, notes or None)
        self.accounts[a["id"]] = a
        FakeFirefly.calls.append(("create_account", name, kind))
        return copy.deepcopy(a)

    async def update_account(self, aid, body):
        FakeFirefly.calls.append(("update_account", int(aid), copy.deepcopy(body)))
        self.accounts[str(aid)]["attributes"].update(body)
        return copy.deepcopy(self.accounts[str(aid)])

    async def delete_account(self, aid):
        FakeFirefly.calls.append(("delete_account", int(aid)))
        del self.accounts[str(aid)]

    def _groups_of(self, aid):
        return [g for g in self.tx.values() if any(
            t.get("source_id") == str(aid) or t.get("destination_id") == str(aid) for t in g["attributes"]["transactions"])]

    async def list_account_transactions(self, aid):
        return [copy.deepcopy(g) for g in self._groups_of(aid)]

    async def count_account_transactions(self, aid):
        return len(self._groups_of(aid))

    async def put_group(self, gid, body):
        FakeFirefly.calls.append(("put_group", str(gid), copy.deepcopy(body)))
        g = self.tx[str(gid)]
        old = {t["transaction_journal_id"]: t for t in g["attributes"]["transactions"]}
        g["attributes"]["transactions"] = [
            {**old[str(t["transaction_journal_id"])], **{k: str(v) for k, v in t.items() if k.endswith("_id")}}
            for t in body["transactions"]]
        return copy.deepcopy(g)

    async def list_rule_groups(self):
        return []

    async def list_categories(self):
        return [{"attributes": {"name": "x"}}]

    async def create_rule_group(self, title, description):
        return {"id": "1"}

    async def list_group_rules(self, gid):
        return []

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
    with patch("backend.firefly.router.client_from_config", lambda _c: FakeFirefly()), \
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


# ── pure helpers ─────────────────────────────────────────────────────────────

def test_notes_round_trip_keeps_user_text() -> None:
    sp, rest = al.parse_notes("Kundennummer 123\n\npiq:alias  VISA  GREENMART \npiq:pattern *Greenmart*\npiq:alias VISA GREENMART")
    assert rest == ["Kundennummer 123"] and sp.alias == ["VISA GREENMART"] and sp.pattern == ["*Greenmart*"]
    assert al.render_notes(rest, sp) == "Kundennummer 123\n\npiq:alias VISA GREENMART\npiq:pattern *Greenmart*"
    assert al.render_notes([], al.Spellings()) == ""


def test_notes_size_limit() -> None:
    with pytest.raises(al.AliasError):
        al.render_notes([], al.Spellings(alias=[f"spelling number {i:05d} " + "x" * 200 for i in range(200)]))


@pytest.mark.parametrize(("name", "key"), [
    ("VISA GREENMART Markt GmbH 4711", "greenmartmarkt"),
    ("Greenmart Markt", "greenmartmarkt"),
    ("VISA ZETTLE  *RIVERSIDE SPORTS CLUB", "riversidesportsclub"),
    ("Riverside Sports Club e.V.", "riversidesportsclub"),
    ("Drogerie Müller", "drogeriemueller"),
    ("3Pillars Solutions Gmbh", "3pillarssolutions"),
])
def test_normkey(name, key) -> None:
    assert al.normkey(name) == key


def test_glob_patterns_and_breadth() -> None:
    assert al.glob_match("*Deliverio*", "VISA DELIVERIO.EXAMPLE 8F3K2")
    assert al.glob_match("*Marketplace R[*]*", "Visa Marketplace R*12-345") and not al.glob_match("*Marketplace O[*]*", "Marketplace Classifieds")
    for bad in ("*", "*a*", "??*"):
        with pytest.raises(al.AliasError):
            al.validate_spellings(al.Spellings(pattern=[bad]))


# ── routes ───────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_list_shows_spellings_and_duplicates(app_client, ff) -> None:
    accounts = {a["id"]: a for a in (await app_client.get("/api/firefly/counterparties")).json()["accounts"]}
    assert accounts[10]["patterns"] == ["*Deliverio*"] and accounts[12]["excludes"] == ["*Northgas Tools*"]
    d = (await app_client.get("/api/firefly/counterparties/duplicates")).json()
    # Deliverio + its card spelling, the two Greenmart names; Northgas Tools is an explicit exception
    assert sorted(sorted(a["id"] for a in g) for g in d["groups"]) == [[10, 11], [14, 15]]
    assert [(m["owner"]["id"], m["account"]["id"]) for m in d["pattern_matches"]] == [(10, 11)]  # exception honoured


@pytest.mark.asyncio
async def test_spellings_update_keeps_notes_and_refuses_conflicts(app_client, ff) -> None:
    r = await app_client.put("/api/firefly/counterparties/10/spellings",
                             json={"aliases": ["VISA DELIVERIO.EXAMPLE", "Deliverio"], "patterns": ["*Deliverio*"]})
    assert r.status_code == 200, r.text
    assert r.json()["aliases"] == ["VISA DELIVERIO.EXAMPLE"]  # own name is not an alias
    notes = FakeFirefly.accounts["10"]["attributes"]["notes"]
    assert notes.startswith("Stammkunde\n\n") and "piq:alias VISA DELIVERIO.EXAMPLE" in notes

    clash = await app_client.put("/api/firefly/counterparties/14/spellings", json={"aliases": ["visa deliverio.example"]})
    assert clash.status_code == 409 and "Deliverio" in clash.json()["detail"]
    # the same spelling on the revenue twin is fine — mapping is per account type
    ok = await app_client.put("/api/firefly/counterparties/16/spellings", json={"aliases": ["VISA DELIVERIO.EXAMPLE"]})
    assert ok.status_code == 200
    bad = await app_client.put("/api/firefly/counterparties/14/spellings", json={"patterns": ["*"]})
    assert bad.status_code == 400


@pytest.mark.asyncio
async def test_rename_keeps_old_name_as_alias(app_client, ff) -> None:
    r = (await app_client.put("/api/firefly/counterparties/14/name", json={"name": "Greenmart"})).json()
    assert r["name"] == "Greenmart" and r["aliases"] == ["Greenmart Markt GmbH"]
    assert FakeFirefly.accounts["14"]["attributes"]["name"] == "Greenmart"
    clash = await app_client.put("/api/firefly/counterparties/15/name", json={"name": "greenmart markt gmbh"})
    assert clash.status_code == 409


@pytest.mark.asyncio
async def test_create_counterparty(app_client, ff) -> None:
    r = await app_client.post("/api/firefly/counterparties", json={"name": "Riverside Sports Club e.V.", "type": "revenue"})
    assert r.status_code == 200 and FakeFirefly.calls[-1] == ("create_account", "Riverside Sports Club e.V.", "revenue")
    dup = await app_client.post("/api/firefly/counterparties", json={"name": "deliverio", "type": "expense"})
    assert dup.status_code == 409


@pytest.mark.asyncio
async def test_merge_moves_bookings_folds_spellings_and_deletes(app_client, ff) -> None:
    await app_client.put("/api/firefly/counterparties/15/spellings", json={"aliases": ["GREENMART 4711 MAIN ST"]})
    r = await app_client.post("/api/firefly/counterparties/merge", json={"pairs": [[15, 14]]})
    assert r.status_code == 200
    st = await _job(app_client)
    assert st["merged"] == 1 and st["results"][0]["deleted"] is True
    # no bookings on 15 in the fixture → nothing to move; spellings folded into 14
    sp, _ = al.parse_notes(FakeFirefly.accounts["14"]["attributes"]["notes"])
    assert sp.alias == ["GREENMART 4711 MAIN ST", "VISA GREENMART MARKT 4711"]
    assert "15" not in FakeFirefly.accounts


@pytest.mark.asyncio
async def test_merge_retargets_only_the_source_split(app_client, ff) -> None:
    await app_client.post("/api/firefly/counterparties/merge", json={"pairs": [[11, 10]]})
    st = await _job(app_client)
    assert st["results"][0]["moved"] == 2 and st["results"][0]["deleted"] is True
    puts = {c[1]: c[2] for c in FakeFirefly.calls if c[0] == "put_group"}
    assert puts["2"]["transactions"] == [
        {"transaction_journal_id": 200, "destination_id": 10}, {"transaction_journal_id": 201},
    ] and puts["2"]["group_title"] == "Split" and puts["2"]["apply_rules"] is False
    assert FakeFirefly.tx["3"]["attributes"]["transactions"][0]["destination_id"] == "14"


@pytest.mark.asyncio
async def test_merge_does_not_delete_when_bookings_remain(app_client, ff) -> None:
    orig = FakeFirefly.count_account_transactions

    async def stubborn(self, aid):
        return 1
    with patch.object(FakeFirefly, "count_account_transactions", stubborn):
        await app_client.post("/api/firefly/counterparties/merge", json={"pairs": [[11, 10]]})
        st = await _job(app_client)
    assert st["results"][0]["deleted"] is False and "11" in FakeFirefly.accounts
    assert orig is not None


@pytest.mark.asyncio
async def test_merge_rejects_mixed_types_and_chains(app_client, ff) -> None:
    await app_client.post("/api/firefly/counterparties/merge", json={"pairs": [[16, 10]]})
    st = await _job(app_client)
    assert st["merged"] == 0 and "expense" in st["errors"][0]["error"]
    bad = await app_client.post("/api/firefly/counterparties/merge", json={"pairs": [[11, 10], [10, 14]]})
    assert bad.status_code == 400


@pytest.mark.asyncio
async def test_auto_merge_uses_patterns(app_client, ff) -> None:
    await app_client.post("/api/firefly/counterparties/auto-merge")
    st = await _job(app_client)
    assert [(r["source"], r["target"]) for r in st["results"]] == [("VISA DELIVERIO.EXAMPLE 8F3K2", "Deliverio")]
    assert "13" in FakeFirefly.accounts  # exception honoured


@pytest.mark.asyncio
async def test_spellings_csv_import(app_client, ff) -> None:
    csv_text = "kind;value;account_id\nalias;VISA GREENMART MAIN ST;14\nalias;Greenmart Markt GmbH;14\npattern;*Fuelstop*;12\n"
    r = (await app_client.post("/api/firefly/counterparties/spellings/import", json={"content": csv_text})).json()
    assert r == {"rows": 3, "accounts": 2, "errors": [], "error_count": 0, "aliases": 1, "patterns": 1,
                 "merge_first": [], "applied": False}
    bad = (await app_client.post("/api/firefly/counterparties/spellings/import", json={
        "content": "kind;value;account_id\nalias;Deliverio;14\nalias;x;999\n", "dry_run": False})).json()
    assert bad["applied"] is False and bad["error_count"] == 2
    r = (await app_client.post("/api/firefly/counterparties/spellings/import",
                               json={"content": csv_text, "dry_run": False})).json()
    assert r["applied"] is True
    sp, _ = al.parse_notes(FakeFirefly.accounts["12"]["attributes"]["notes"])
    assert sp.pattern == ["*Fuelstop*", "*Northgas*"] and sp.exclude == ["*Northgas Tools*"]


def test_duplicate_groups_join_suffixed_names() -> None:
    def a(i, name, kind="revenue"):
        return {"id": i, "name": name, "type": kind, "aliases": [], "patterns": [], "excludes": []}
    groups = al.duplicate_groups([
        a(1, "Example Foundation"), a(2, "Example Foundation_rev"), a(3, "Example Foundation", "expense"),
        a(4, "Shop"), a(5, "Shopify Payments"),  # short key: no prefix grouping
    ])
    assert [sorted(x["id"] for x in g) for g in groups] == [[1, 2]]


@pytest.mark.asyncio
async def test_merge_sets_the_canonical_name(app_client, ff) -> None:
    r = await app_client.post("/api/firefly/counterparties/merge",
                              json={"pairs": [[14, 15]], "names": {"15": "Greenmart"}})
    assert r.status_code == 200, r.text
    st = await _job(app_client)
    assert st["renamed"] == [{"id": 15, "name": "Greenmart"}]
    attrs = FakeFirefly.accounts["15"]["attributes"]
    sp, _ = al.parse_notes(attrs["notes"])
    assert attrs["name"] == "Greenmart" and set(sp.alias) == {"Greenmart Markt GmbH", "VISA GREENMART MARKT 4711"}
    # a name that belongs to another (not merged) account is refused up front
    clash = await app_client.post("/api/firefly/counterparties/merge",
                                  json={"pairs": [[11, 10]], "names": {"10": "Northgas"}})
    assert clash.status_code == 409 and "merge into that account" in clash.json()["detail"]
    bad = await app_client.post("/api/firefly/counterparties/merge", json={"pairs": [[11, 10]], "names": {"13": "x"}})
    assert bad.status_code == 400


@pytest.mark.asyncio
async def test_spellings_export_round_trips(app_client, ff) -> None:
    r = await app_client.get("/api/firefly/counterparties/spellings/export")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    text = r.content.decode("utf-8-sig")
    assert text.splitlines()[0] == "kind;value;account_id;account_name"
    assert "pattern;*Deliverio*;10;Deliverio" in text and "exclude;*Northgas Tools*;12;Northgas" in text
    again = (await app_client.post("/api/firefly/counterparties/spellings/import", json={"content": text})).json()
    assert again["error_count"] == 0 and again["accounts"] == 0  # nothing new


@pytest.mark.asyncio
async def test_failed_merge_does_not_rename(app_client, ff) -> None:
    FakeFirefly.accounts["20"] = _acc(20, "Own Savings", "asset")
    r = await app_client.post("/api/firefly/counterparties/merge", json={"pairs": [[11, 20]], "names": {"20": "x"}})
    assert r.status_code == 400  # asset account is not a counterparty
    await app_client.post("/api/firefly/counterparties/merge", json={"pairs": [[16, 10]], "names": {"10": "Renamed"}})
    st = await _job(app_client)  # revenue → expense fails
    assert st["merged"] == 0 and st["renamed"] == [] and FakeFirefly.accounts["10"]["attributes"]["name"] == "Deliverio"


@pytest.mark.asyncio
async def test_spellings_export_neutralises_formulas(app_client, ff) -> None:
    await app_client.put("/api/firefly/counterparties/14/spellings", json={"aliases": ['=HYPERLINK("http://x")', "+49 SHOP"]})
    text = (await app_client.get("/api/firefly/counterparties/spellings/export")).content.decode("utf-8-sig")
    assert "'=HYPERLINK" in text and ";'+49 SHOP;" in text
    assert not any(cell.startswith(("=", "+")) for line in text.splitlines() for cell in line.split(";"))
    again = (await app_client.post("/api/firefly/counterparties/spellings/import", json={"content": text})).json()
    assert again["error_count"] == 0 and again["accounts"] == 0  # unescaped on import → nothing new



@pytest.mark.asyncio
async def test_spellings_import_offers_to_merge_duplicate_accounts(app_client, ff) -> None:
    # 15 "VISA GREENMART MARKT 4711" is an uncurated account → importing its name as a
    # spelling of 14 is a duplicate to merge, not a conflict
    text = "kind;value;account_id\nalias;VISA GREENMART MARKT 4711;14\nalias;Northgas;14\n"
    r = (await app_client.post("/api/firefly/counterparties/spellings/import", json={"content": text, "dry_run": False})).json()
    assert r["applied"] is False
    assert r["merge_first"] == [{"source_id": 15, "source_name": "VISA GREENMART MARKT 4711",
                                 "target_id": 14, "target_name": "Greenmart Markt GmbH"}]
    assert r["errors"] == ["'Northgas' already belongs to account 12 (Northgas)."]  # 12 has a pattern: curated



def test_prefix_variants() -> None:
    assert al.normalise_prefixes(["VISA", " visa ", "", "x" * 40, "PAYCO *"]) == ["VISA ", "visa ", "PAYCO *"]
    assert al.prefix_variants("Corner Bakery", ["VISA "]) == ["VISA Corner Bakery", "VISA CORNER BAKERY", "Visa Corner Bakery"]
    assert al.prefix_variants("VISA CORNER BAKERY", ["VISA "]) == []


@pytest.mark.asyncio
async def test_card_prefixes_are_a_firefly_preference(app_client, ff) -> None:
    r = (await app_client.put("/api/firefly/counterparty-prefixes", json={"prefixes": ["VISA", "VISA "]})).json()
    assert r == {"prefixes": ["VISA "]} and FakeFirefly.prefs[al.PREFIX_PREFERENCE] == ["VISA "]
    assert (await app_client.get("/api/firefly/counterparties")).json()["prefixes"] == ["VISA "]


@pytest.mark.asyncio
async def test_own_accounts_take_unique_aliases_only(app_client, ff) -> None:
    FakeFirefly.accounts["30"] = _acc(30, "Savings", "asset")
    rows = {a["id"]: a for a in (await app_client.get("/api/firefly/counterparties")).json()["accounts"]}
    assert rows[30]["own"] is True and rows[14]["own"] is False
    ok = await app_client.put("/api/firefly/counterparties/30/spellings", json={"aliases": ["JANE DOE SAVINGS"]})
    assert ok.status_code == 200
    assert (await app_client.put("/api/firefly/counterparties/30/spellings", json={"patterns": ["*Savings*"]})).status_code == 400
    # an own-account spelling may not appear on any counterparty — and vice versa
    clash = await app_client.put("/api/firefly/counterparties/14/spellings", json={"aliases": ["jane doe savings"]})
    assert clash.status_code == 409
    clash2 = await app_client.put("/api/firefly/counterparties/30/spellings", json={"aliases": ["Greenmart Markt GmbH"]})
    assert clash2.status_code == 409
    # no category rules, duplicates or new-counterparty entries for own accounts
    assert (await app_client.put("/api/firefly/counterparties/30", json={"category": "x"})).status_code == 404
    d = (await app_client.get("/api/firefly/counterparties/duplicates")).json()
    assert all(a["id"] != 30 for g in d["groups"] for a in g)
