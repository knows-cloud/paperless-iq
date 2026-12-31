"""/api/contracts/proposals/{id}/accept and /reject. Invented data only."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from sqlalchemy import select

from backend.app_state import get_app_state
from backend.contracts.router import make_router
from backend.database import AsyncSessionLocal
from backend.orm_models import AuditLogORM, ContractFieldWriteORM, UserPermissionsORM
from backend.paperless_client import PaperlessNGXClient
from backend.permissions import require_perm
from tests.test_route_contract_backfill import (  # noqa: F401  # fixtures
    _database,
    _Module,
    module,
)
from tests.test_route_contract_proposals import (
    DEFINITIONS,
    END,
    NOTICE,
    NUMBER,
    STATUS,
    URL,
    _proposals,
    _run,
)
from tests.test_route_contract_proposals import _Paperless as _ReadOnlyPaperless

OTHER = 99  # a custom field the module does not manage
ARCHIVE_TAG, REVIEW_TAG = 1, 7


class _Paperless(_ReadOnlyPaperless):
    """Also takes writes."""

    def __init__(self) -> None:
        super().__init__()
        self.tags = [{"id": ARCHIVE_TAG, "name": "Archiv"}, {"id": REVIEW_TAG, "name": "Fristen prüfen"}]
        self.definitions = list(DEFINITIONS)
        self.patches: list[tuple[int, dict[str, Any]]] = []
        self.patch_status = 200
        self.patch_applies = True  # False with a 200 status is not a case Paperless has
        self.field_lists: int | None = None  # how often the field list still answers

    def handle(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")[1:]
        if parts == ["tags"]:
            return httpx.Response(200, json={"results": self.tags, "next": None})
        if parts == ["custom_fields"]:
            if self.field_lists == 0:
                return httpx.Response(503)
            if self.field_lists:
                self.field_lists -= 1
            return httpx.Response(200, json={"results": self.definitions, "next": None})
        if request.method == "PATCH":
            document_id, patch = int(parts[1]), json.loads(request.content)
            self.patches.append((document_id, patch))
            if self.patch_applies:
                self.documents[document_id] |= patch
            return httpx.Response(self.patch_status, json=self.documents[document_id])
        return super().handle(request)

    def held(self, document_id: int) -> dict[int, Any]:
        return {f["field"]: f["value"] for f in self.documents[document_id]["custom_fields"]}


@pytest.fixture
def paperless(module: _Module) -> _Paperless:  # noqa: F811
    fake = _Paperless()

    async def complete(prompt: str, *_: Any, **__: Any) -> str:
        return fake.replies[prompt.rsplit("Document:\n", 1)[1]]

    module.provider.complete = complete  # pyright: ignore[reportAttributeAccessIssue]
    get_app_state(module.app).paperless_client = PaperlessNGXClient(
        "http://paperless.test", "tok", transport=httpx.MockTransport(fake.handle)
    )
    return fake


async def _accept(module: _Module, proposal: dict[str, Any], **edits: str | None) -> httpx.Response:  # noqa: F811
    body = {"updated_at": proposal["updated_at"], "edits": edits}
    return await module.client.post(f"{URL}/{proposal['id']}/accept", json=body)


async def _reject(module: _Module, proposal: dict[str, Any]) -> httpx.Response:  # noqa: F811
    body = {"updated_at": proposal["updated_at"]}
    return await module.client.post(f"{URL}/{proposal['id']}/reject", json=body)


async def _reload(module: _Module) -> dict[str, Any]:  # noqa: F811
    return (await _proposals(module))[0]


async def _records() -> dict[str, str]:
    async with AsyncSessionLocal() as db:
        return {r.field_name: r.value for r in await db.scalars(select(ContractFieldWriteORM))}


async def _audit() -> dict[str, tuple[str | None, str | None]]:
    async with AsyncSessionLocal() as db:
        query = select(AuditLogORM).where(AuditLogORM.action_type == "field_change")
        return {r.field_name: (r.previous_value, r.new_value) for r in await db.scalars(query)}


async def _status(module: _Module) -> str:  # noqa: F811
    return (await _proposals(module))[0]["status"]


def _contract(paperless: _Paperless, *, end: str = "31.12.2999") -> None:
    paperless.add(1, 2029, number="AB-1", end="31.12.2997", notice="3 Monate")
    paperless.add(2, 2030, number="AB-1", end=end)


@pytest.mark.asyncio
async def test_accept_unchanged(module: _Module, paperless: _Paperless) -> None:  # noqa: F811
    _contract(paperless)
    paperless.documents[2]["custom_fields"] = [{"field": OTHER, "value": "bleibt"}]
    paperless.documents[2]["tags"] = [ARCHIVE_TAG]
    proposal = (await _run(module))[2]

    response = await _accept(module, proposal)
    assert response.json() == {"id": proposal["id"], "status": "accepted"}
    assert [document_id for document_id, _ in paperless.patches] == [2]  # not the older one
    assert paperless.held(2) == {
        OTHER: "bleibt", END: "2999-12-31", NOTICE: "12-0", NUMBER: "AB-1", STATUS: "15-0",
    }
    assert "tags" not in paperless.patches[0][1]  # nothing uncertain
    assert await _records() == {
        "Vertragsende": "2999-12-31", "Kündigungsfrist": "3 Monate",
        "Vertragsnummer": "AB-1", "Vertragsstatus": "aktiv",
    }
    assert (await _audit())["Kündigungsfrist"] == (None, "3 Monate")
    assert len(await _audit()) == 4

    assert (await _run(module))[2]["status"] == "accepted"
    assert (await _accept(module, proposal)).status_code == 409
    assert len(paperless.patches) == 1


@pytest.mark.asyncio
async def test_accept_with_edits(module: _Module, paperless: _Paperless) -> None:  # noqa: F811
    _contract(paperless)
    paperless.hold(2, end="2998-06-30")  # a human's, and on the proposal
    async with AsyncSessionLocal() as db:  # an edit ends PIQ's claim on the field
        db.add(ContractFieldWriteORM(document_id=2, field_name="Kündigungsfrist", value="3 Monate", source="x"))
        await db.commit()
    proposal = (await _run(module))[2]
    assert proposal["fields"]["Vertragsende"]["state"] == "owned"

    response = await _accept(
        module, proposal, **{"Vertragsende": "2998-07-31", "Kündigungsfrist": "1 Monat"}
    )
    assert response.status_code == 200
    assert paperless.held(2)[END] == "2998-07-31"
    assert paperless.held(2)[NOTICE] == "12-1"
    assert set(await _records()) == {"Vertragsnummer", "Vertragsstatus"}
    assert (await _audit())["Vertragsende"] == ("2998-06-30", "2998-07-31")
    # What the reviewer changed does not ask again.
    assert (await _run(module))[2]["status"] == "accepted"


@pytest.mark.asyncio
async def test_an_edit_does_not_reopen_while_a_field_stays_empty(module: _Module, paperless: _Paperless) -> None:  # noqa: F811
    paperless.add(1, 2029, number="AB-1", end="31.12.2001", notice="3 Monate")
    proposal = (await _run(module))[1]
    assert (await _accept(module, proposal, Kündigungsfrist="1 Monat")).status_code == 200
    # The end date is still empty, and the edited value is no longer proposed.
    assert (await _run(module))[1]["status"] == "accepted"


@pytest.mark.asyncio
async def test_emptying_a_field_keeps_its_record(module: _Module, paperless: _Paperless) -> None:  # noqa: F811
    _contract(paperless)
    paperless.hold(2, notice="12-1")
    async with AsyncSessionLocal() as db:
        db.add(ContractFieldWriteORM(document_id=2, field_name="Kündigungsfrist", value="1 Monat", source="x"))
        await db.commit()
    proposal = (await _run(module))[2]

    assert (await _accept(module, proposal, **{"Kündigungsfrist": None, "Vertragsnummer": ""})).status_code == 200
    assert paperless.held(2)[NOTICE] is None
    assert NUMBER not in paperless.held(2)  # it was empty: nothing to write
    assert (await _records())["Kündigungsfrist"] == "1 Monat"  # reads as cleared by a human
    assert (await _run(module))[2]["status"] == "accepted"


@pytest.mark.asyncio
async def test_uncertain_field_stays_empty_and_is_tagged(module: _Module, paperless: _Paperless) -> None:  # noqa: F811
    paperless.add(1, 2029, number="AB-1", end="31.12.2001", notice="3 Monate")
    paperless.documents[1]["tags"] = [ARCHIVE_TAG]
    proposal = (await _run(module))[1]

    paperless.tags.pop()
    response = await _accept(module, proposal)
    assert response.status_code == 409
    assert "setup" in response.json()["detail"]
    assert paperless.patches == []

    paperless.tags.append({"id": REVIEW_TAG, "name": "Fristen prüfen"})
    assert (await _accept(module, proposal)).status_code == 200
    (_, patch), = paperless.patches  # fields and tag in one PATCH
    assert patch["tags"] == [ARCHIVE_TAG, REVIEW_TAG]
    assert set(paperless.held(1)) == {NOTICE, NUMBER}
    assert (await _audit())["tags"] == ("Archiv", "Archiv, Fristen prüfen")
    assert (await _run(module))[1]["status"] == "accepted"  # the empty fields were seen


@pytest.mark.asyncio
async def test_an_uncertain_field_filled_in_review_needs_no_tag(module: _Module, paperless: _Paperless) -> None:  # noqa: F811
    paperless.add(1, 2029, number="AB-1", end="31.12.2001")
    proposal = (await _run(module))[1]
    edits = {"Vertragsende": "2999-01-31", "Vertragsstatus": "aktiv"}
    assert (await _accept(module, proposal, **edits)).status_code == 200
    assert "tags" not in paperless.patches[0][1]


@pytest.mark.asyncio
async def test_an_uncertain_field_filled_by_hand_since_needs_no_tag(module: _Module, paperless: _Paperless) -> None:  # noqa: F811
    paperless.add(1, 2029, number="AB-1", end="31.12.2001", notice="3 Monate")
    proposal = (await _run(module))[1]
    paperless.hold(1, end="2999-01-31", status="15-0")

    assert (await _accept(module, proposal)).status_code == 200
    assert "tags" not in paperless.patches[0][1]


@pytest.mark.asyncio
async def test_an_unresolved_value_is_not_dropped(module: _Module, paperless: _Paperless) -> None:  # noqa: F811
    _contract(paperless)
    proposal = (await _run(module))[2]
    paperless.field_lists = 1  # the list is gone when the values are merged

    assert (await _accept(module, proposal)).status_code == 502
    assert paperless.patches == []
    paperless.field_lists = None
    assert await _status(module) == "failed"


def _scan_during_the_write(
    module: _Module,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> list[asyncio.Task[dict[str, Any]]]:
    """Start a scan right after the PATCH of an accept and give it time to finish."""
    client = get_app_state(module.app).paperless_client
    assert client is not None
    write = client.patch_document
    scans: list[asyncio.Task[dict[str, Any]]] = []

    async def patch_document(document_id: int, patch: dict[str, Any]) -> dict[str, Any]:
        written = await write(document_id, patch)
        scans.append(asyncio.create_task(module.run()))
        await asyncio.wait(scans, timeout=0.5)  # never ``await``: the scan may wait for accept
        return written

    monkeypatch.setattr(client, "patch_document", patch_document)
    return scans


@pytest.mark.asyncio
async def test_a_scan_during_accept_does_not_swallow_a_newer_draft(
    module: _Module, paperless: _Paperless, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    _contract(paperless)
    proposal = (await _run(module))[2]
    paperless.add(3, 2031, number="AB-1", end="30.06.3000")  # arrived, not yet scanned
    scans = _scan_during_the_write(module, monkeypatch)

    assert (await _accept(module, proposal)).status_code == 200
    assert (await scans[0])["state"] == "done"
    (current,) = await _proposals(module)
    assert (current["status"], current["document_id"]) == ("pending", 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("retyped", [False, True])
async def test_a_scan_during_accept_does_not_remove_the_proposal(
    module: _Module, paperless: _Paperless, monkeypatch: pytest.MonkeyPatch, retyped: bool  # noqa: F811
) -> None:
    """``retyped``: no contract document is left, so the scan has no contract to look at."""
    _contract(paperless)
    proposal = (await _run(module))[2]
    if retyped:
        for document in paperless.documents.values():
            document["document_type"] = None
    scans = _scan_during_the_write(module, monkeypatch)

    assert (await _accept(module, proposal)).status_code == 200
    assert (await scans[0])["state"] == "done"
    assert await _status(module) == "accepted"
    assert len(await _records()) == len(await _audit()) == 4


@pytest.mark.asyncio
async def test_a_value_set_by_hand_since_is_not_overwritten(module: _Module, paperless: _Paperless) -> None:  # noqa: F811
    _contract(paperless)
    proposal = (await _run(module))[2]
    paperless.hold(2, end="2998-06-30")

    response = await _accept(module, proposal)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "changed_by_hand"  # what the page keys on
    assert response.json()["detail"]["fields"] == ["Vertragsende"]
    assert paperless.patches == []
    refreshed = (await _proposals(module))[0]
    assert (refreshed["status"], refreshed["current"]) == ("pending", {"Vertragsende": "2998-06-30"})

    # Now the reviewer has seen it and may replace it.
    paperless.hold(2, end="2998-07-31")
    again = await _accept(module, refreshed, Vertragsende="2999-12-31")
    assert again.json()["detail"]["code"] == "changed_by_hand"  # changed again
    assert (await _accept(module, await _reload(module), Vertragsende="2999-12-31")).status_code == 200
    assert paperless.held(2)[END] == "2999-12-31"
    assert "Vertragsende" not in await _records()


@pytest.mark.asyncio
async def test_the_same_value_set_by_hand_is_no_conflict(module: _Module, paperless: _Paperless) -> None:  # noqa: F811
    _contract(paperless)
    proposal = (await _run(module))[2]
    paperless.hold(2, end="2999-12-31")
    assert (await _accept(module, proposal)).status_code == 200
    assert "Vertragsende" not in await _records()  # still the human's
    assert "Vertragsende" not in await _audit()


@pytest.mark.asyncio
async def test_a_deleted_document(module: _Module, paperless: _Paperless) -> None:  # noqa: F811
    _contract(paperless)
    proposal = (await _run(module))[2]
    del paperless.documents[2]
    assert (await _accept(module, proposal)).status_code == 409
    assert paperless.patches == []


@pytest.mark.asyncio
async def test_a_missing_option_is_an_error(module: _Module, paperless: _Paperless) -> None:  # noqa: F811
    _contract(paperless)
    proposal = (await _run(module))[2]
    response = await _accept(module, proposal, **{"Kündigungsfrist": "6 Monate"})  # no such option here
    assert response.status_code == 409
    assert response.json()["detail"]["fields"] == ["Kündigungsfrist"]

    paperless.definitions = [d for d in DEFINITIONS if d["id"] != END]
    assert (await _accept(module, proposal)).json()["detail"]["fields"] == ["Vertragsende"]
    assert paperless.patches == []


@pytest.mark.asyncio
@pytest.mark.parametrize("applied", [False, True])
async def test_a_failed_write_can_be_retried(module: _Module, paperless: _Paperless, applied: bool) -> None:  # noqa: F811
    """``applied``: Paperless wrote and then failed, like after a timeout."""
    _contract(paperless)
    proposal = (await _run(module))[2]
    paperless.patch_status, paperless.patch_applies = 500, applied

    response = await _accept(module, proposal)
    assert response.status_code == 502
    failed = (await _proposals(module))[0]
    assert (failed["status"], failed["error"]) == ("failed", "The change could not be written to Paperless NGX.")
    assert await _records() == {}
    assert await _audit() == {}

    paperless.patch_status, paperless.patch_applies = 200, True
    assert (await _accept(module, failed)).status_code == 200
    assert paperless.held(2)[END] == "2999-12-31"
    accepted = (await _proposals(module))[0]
    assert (accepted["status"], accepted["error"]) == ("accepted", None)


@pytest.mark.asyncio
async def test_an_accepted_proposal_returns_with_a_new_value(module: _Module, paperless: _Paperless) -> None:  # noqa: F811
    _contract(paperless)
    assert (await _accept(module, (await _run(module))[2])).status_code == 200
    paperless.add(3, 2031, number="AB-1", end="30.06.3000")
    assert (await _run(module))[3]["status"] == "pending"


@pytest.mark.asyncio
async def test_an_accepted_proposal_returns_for_another_document(module: _Module, paperless: _Paperless) -> None:  # noqa: F811
    _contract(paperless)
    assert (await _accept(module, (await _run(module))[2])).status_code == 200
    paperless.add(3, 2031, number="AB-1", end="31.12.2999")  # the same values
    assert (await _run(module))[3]["status"] == "pending"


@pytest.mark.asyncio
async def test_a_rejected_proposal_returns_with_fewer_values(module: _Module, paperless: _Paperless) -> None:  # noqa: F811
    _contract(paperless)
    proposal = (await _run(module))[2]
    assert (await _reject(module, proposal)).status_code == 200
    paperless.hold(2, notice="12-1")  # one value less to propose
    assert (await _run(module))[2]["status"] == "pending"


@pytest.mark.asyncio
async def test_reject(module: _Module, paperless: _Paperless) -> None:  # noqa: F811
    _contract(paperless)
    proposal = (await _run(module))[2]
    response = await _reject(module, proposal)
    assert response.json() == {"id": proposal["id"], "status": "rejected"}
    assert await _status(module) == "rejected"
    assert paperless.patches == []
    rejected = await _reload(module)
    assert "already rejected" in (await _accept(module, rejected)).json()["detail"]
    assert (await _reject(module, rejected)).status_code == 409
    assert (await _accept(module, {**rejected, "id": 999})).status_code == 404


@pytest.mark.asyncio
async def test_a_newer_target_document_is_not_written(module: _Module, paperless: _Paperless) -> None:  # noqa: F811
    _contract(paperless)
    seen = (await _run(module))[2]
    paperless.add(3, 2031, number="AB-1", end="30.06.3000")
    await _run(module)  # the proposal now targets document 3

    for response in (await _accept(module, seen), await _reject(module, seen)):
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "proposal_changed"  # what the page shows
    assert paperless.patches == []
    assert await _status(module) == "pending"


@pytest.mark.asyncio
async def test_a_hand_set_value_is_not_emptied_from_an_old_page(module: _Module, paperless: _Paperless) -> None:  # noqa: F811
    _contract(paperless)
    seen = (await _run(module))[2]
    paperless.hold(2, end="2998-06-30")
    assert (await _accept(module, seen)).status_code == 409  # stores what Paperless holds now

    # The page could not reload: it still shows the field as empty.
    response = await _accept(module, seen, Vertragsende=None)
    assert response.json()["detail"]["code"] == "proposal_changed"
    assert paperless.patches == []


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    {"edits": {"Betrag": "1"}},
    {"edits": {"Vertragsende": "31.12.2999"}},
    {"edits": {"Vertragsende": "2999-02-30"}},
    {"edits": {"Kündigungsfrist": "2 Monate"}},
    {"edits": {"Verlängerung": "jährlich"}},
    {"edits": {"Vertragsstatus": "Aktiv "}},
    {"edit": {}},
])
async def test_invalid_edits(module: _Module, paperless: _Paperless, body: dict[str, Any]) -> None:  # noqa: F811
    _contract(paperless)
    proposal = (await _run(module))[2]
    body = {"updated_at": proposal["updated_at"], **body}
    assert (await module.client.post(f"{URL}/{proposal['id']}/accept", json=body)).status_code == 422
    assert paperless.patches == []


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["accept", "reject"])
async def test_a_decision_needs_the_version(module: _Module, paperless: _Paperless, action: str) -> None:  # noqa: F811
    _contract(paperless)
    url = f"{URL}/{(await _run(module))[2]['id']}/{action}"
    assert (await module.client.post(url)).status_code == 422
    assert (await module.client.post(url, json={})).status_code == 422
    assert paperless.patches == []
    assert await _status(module) == "pending"


@pytest.mark.asyncio
async def test_permission_actor_and_module_switch(
    module: _Module, paperless: _Paperless, monkeypatch  # noqa: F811
) -> None:
    _contract(paperless)
    proposal = (await _run(module))[2]
    monkeypatch.setattr("backend.permissions._is_auth_required", lambda: True)
    async with AsyncSessionLocal() as db:
        db.add(UserPermissionsORM(username="viewer", can_access=True, can_view_queue=True))
        db.add(UserPermissionsORM(username="approver", can_access=True, can_approve=True))
        await db.commit()

    # The fixture's app has already served requests and takes no middleware any more.
    app = FastAPI()

    @app.middleware("http")
    async def _login(request: Request, call_next):
        request.state.user = request.headers["x-user"]
        return await call_next(request)

    app.include_router(make_router(lambda: module.config, require_perm))
    get_app_state(app).paperless_client = get_app_state(module.app).paperless_client
    url = f"{URL}/{proposal['id']}/accept"
    body = {"updated_at": proposal["updated_at"]}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for action in ("accept", "reject"):
            path = f"{URL}/{proposal['id']}/{action}"
            response = await client.post(path, headers={"x-user": "viewer"}, json=body)
            assert response.status_code == 403
        assert paperless.patches == []

        approver = {"x-user": "approver"}
        module.config.contracts_enabled = False
        assert (await client.post(url, headers=approver, json=body)).status_code == 404
        module.config.contracts_enabled = True
        assert (await client.post(url, headers=approver, json=body)).status_code == 200
    async with AsyncSessionLocal() as db:
        sources = {r.change_source for r in await db.scalars(select(AuditLogORM))}
        written_by = {r.source for r in await db.scalars(select(ContractFieldWriteORM))}
    assert sources == written_by == {"user:approver"}


@pytest.mark.asyncio
async def test_accept_reembeds(module: _Module, paperless: _Paperless, monkeypatch) -> None:  # noqa: F811
    calls: list[tuple[int, dict[str, Any]]] = []

    async def reembed(doc_id: int, _content: str, meta: dict[str, Any], _vs: Any, source: str) -> None:
        calls.append((doc_id, meta["custom_fields"]))

    spawned: list[Any] = []
    monkeypatch.setattr("backend.contracts.apply.schedule_reembed", reembed)
    monkeypatch.setattr("backend.contracts.apply.spawn", spawned.append)
    get_app_state(module.app).vector_store = object()  # pyright: ignore[reportAttributeAccessIssue]
    _contract(paperless)
    assert (await _accept(module, (await _run(module))[2])).status_code == 200
    await spawned[0]
    (doc_id, custom_fields), = calls
    assert (doc_id, custom_fields["Vertragsende"]) == (2, "2999-12-31")
