"""Proposals at the end of a backfill and /api/contracts/proposals. Invented data only."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import httpx
import pytest
from sqlalchemy import update

from backend.app_state import get_app_state
from backend.database import AsyncSessionLocal
from backend.orm_models import ContractFieldWriteORM, ContractProposalORM
from backend.paperless_client import PaperlessNGXClient
from tests.test_route_contract_backfill import (  # noqa: F401  # fixtures
    CONTRACT_TYPE,
    _database,
    _Module,
    module,
)

URL = "/api/contracts/proposals"
END, NOTICE, RENEWAL, NUMBER, STATUS = 11, 12, 13, 14, 15


def _select(field_id: int, name: str, labels: tuple[str, ...]) -> dict[str, Any]:
    options = [{"id": f"{field_id}-{i}", "label": label} for i, label in enumerate(labels)]
    return {
        "id": field_id, "name": name, "data_type": "select",
        "extra_data": {"select_options": options},
    }


DEFINITIONS = [
    {"id": END, "name": "Vertragsende", "data_type": "date", "extra_data": None},
    _select(NOTICE, "Kündigungsfrist", ("3 Monate", "1 Monat")),
    {"id": RENEWAL, "name": "Verlängerung", "data_type": "string", "extra_data": None},
    {"id": NUMBER, "name": "Vertragsnummer", "data_type": "string", "extra_data": None},
    _select(STATUS, "Vertragsstatus", ("aktiv", "inaktiv")),
]


class _Paperless:
    def __init__(self) -> None:
        self.documents: dict[int, dict[str, Any]] = {}
        self.replies: dict[str, str] = {}
        self.methods: set[str] = set()
        self.broken: set[int] = set()

    def add(  # noqa: PLR0913 -- one keyword per thing a document can state
        self,
        document_id: int,
        year: int,
        *,
        number: str = "",
        end: str = "",
        notice: str = "",
        cancellation: bool = False,
    ) -> None:
        nothing = {"value": "", "confidence": "high", "quote": ""}
        reply: dict[str, Any] = dict.fromkeys(
            (
                "vertragsende", "kuendigungsfrist", "verlaengerung",
                "vertragsnummer", "vertragsstatus",
            ),
            nothing,
        )
        sentences = [f"Dokument {document_id}."]

        def state(key: str, value: str, sentence: str) -> None:
            if value:
                sentences.append(sentence)
                reply[key] = {"value": value, "confidence": "high", "quote": sentence}

        state("vertragsnummer", number, f"Vertragsnummer {number}.")
        state("vertragsende", end, f"Der Vertrag endet am {end}.")
        state("kuendigungsfrist", notice, f"Die Kündigungsfrist beträgt {notice}.")
        if cancellation:
            state("vertragsstatus", "inaktiv", "Wir bestätigen die Kündigung Ihres Vertrags.")
        text = " ".join(sentences)
        self.documents[document_id] = {
            "id": document_id, "title": f"Titel {document_id}", "content": text,
            "document_type": CONTRACT_TYPE, "correspondent": 3,
            "created": f"{year}-01-01", "custom_fields": [],
        }
        self.replies[text] = json.dumps(reply | {"cancellation_confirmation": cancellation})

    def hold(self, document_id: int, **values: str) -> None:
        ids = {"end": END, "notice": NOTICE, "number": NUMBER, "status": STATUS}
        self.documents[document_id]["custom_fields"] = [
            {"field": ids[name], "value": value} for name, value in values.items()
        ]

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.methods.add(request.method)
        parts = request.url.path.strip("/").split("/")[1:]
        lists: dict[str, list[dict[str, Any]]] = {
            "custom_fields": DEFINITIONS,
            "correspondents": [{"id": 3, "name": "Beispiel AG", "document_count": 1}],
            "documents": list(self.documents.values()),
        }
        if len(parts) == 1:
            return httpx.Response(200, json={"results": lists.get(parts[0], []), "next": None})
        if int(parts[1]) in self.broken:
            return httpx.Response(500)
        document = self.documents.get(int(parts[1]))
        return httpx.Response(200, json=document) if document else httpx.Response(404)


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


async def _proposals(module: _Module, **params: Any) -> list[dict[str, Any]]:  # noqa: F811
    response = await module.client.get(URL, params=params)
    assert response.status_code == 200
    return response.json()["items"]


async def _run(module: _Module) -> dict[int, dict[str, Any]]:  # noqa: F811
    """Scan, then the proposals by target document."""
    assert (await module.run())["state"] == "done"
    return {p["document_id"]: p for p in await _proposals(module)}


def _values(proposal: dict[str, Any]) -> dict[str, tuple[str, int]]:
    return {
        name: (field["value"], field["source_document_id"])
        for name, field in proposal["fields"].items()
        if field["state"] == "value"
    }


async def _decide(status: str) -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(update(ContractProposalORM).values(status=status, decided_by="someone"))
        await db.commit()


@pytest.mark.asyncio
async def test_two_contracts_of_one_correspondent(module: _Module, paperless: _Paperless) -> None:  # noqa: F811
    paperless.add(1, 2029, number="AB-1", end="31.12.2997", notice="3 Monate")  # policy
    paperless.add(2, 2030, number="ab 1", end="31.12.2999")  # newest invoice
    paperless.add(3, 2029, number="CD-2", end="31.12.2998", notice="1 Monat")

    proposals = await _run(module)
    assert set(proposals) == {2, 3}
    first = proposals[2]
    assert _values(first) == {
        "Vertragsende": ("2999-12-31", 2),
        "Kündigungsfrist": ("3 Monate", 1),
        "Vertragsnummer": ("ab 1", 2),
        "Vertragsstatus": ("aktiv", 2),
    }
    assert first["fields"]["Kündigungsfrist"]["quote"] == "Die Kündigungsfrist beträgt 3 Monate."
    assert first["contract_key"] == "3:ab1"
    assert first["correspondent_name"] == "Beispiel AG"
    assert first["document_titles"] == {"1": "Titel 1", "2": "Titel 2"}
    assert (first["status"], first["source"], first["flags"]) == ("pending", "backfill", [])
    assert _values(proposals[3])["Kündigungsfrist"] == ("1 Monat", 3)
    assert paperless.methods == {"GET"}

    assert len(await _proposals(module, page_size=1, page=2)) == 1
    assert await _proposals(module, status="rejected") == []
    assert (await module.client.get(URL, params={"status": "other"})).status_code == 422


@pytest.mark.asyncio
async def test_cancelled_and_restarted_contract(module: _Module, paperless: _Paperless) -> None:  # noqa: F811
    paperless.add(1, 2029, number="AB-1", end="31.12.2998")
    paperless.add(2, 2030, number="AB-1", cancellation=True)
    status = (await _run(module))[1]["fields"]["Vertragsstatus"]
    assert (status["value"], status["source_document_id"]) == ("inaktiv", 2)
    assert status["quote"] == "Wir bestätigen die Kündigung Ihres Vertrags."

    paperless.add(3, 2031, number="AB-1", end="31.12.2999")
    proposals = await _run(module)
    assert set(proposals) == {3}  # the same contract: updated, not a second one
    assert _values(proposals[3])["Vertragsstatus"] == ("aktiv", 3)


@pytest.mark.asyncio
async def test_documents_without_a_number_stay_apart(module: _Module, paperless: _Paperless) -> None:  # noqa: F811
    paperless.add(1, 2029, end="31.12.2998")
    paperless.add(2, 2030, end="31.12.2999")
    proposals = await _run(module)
    assert {i: p["flags"] for i, p in proposals.items()} == {1: ["no_number"], 2: ["no_number"]}
    assert _values(proposals[1])["Vertragsende"] == ("2998-12-31", 1)


@pytest.mark.asyncio
async def test_past_end_is_shown_not_proposed(module: _Module, paperless: _Paperless) -> None:  # noqa: F811
    paperless.add(1, 2029, number="AB-1", end="31.12.2001", notice="3 Monate")
    fields = (await _run(module))[1]["fields"]
    for name in ("Vertragsende", "Vertragsstatus"):
        assert fields[name]["state"] == "uncertain"
        assert fields[name]["value"] is None
        assert (fields[name]["reason"], fields[name]["stated"]) == ("past_end_date", "2001-12-31")
        assert fields[name]["quote"] == "Der Vertrag endet am 31.12.2001."
    assert fields["Kündigungsfrist"]["value"] == "3 Monate"


@pytest.mark.asyncio
async def test_an_end_that_passed_since_it_was_read(
    module: _Module, paperless: _Paperless, monkeypatch  # noqa: F811
) -> None:
    paperless.add(1, 2029, number="AB-1", end="31.12.2998")
    assert _values((await _run(module))[1])["Vertragsende"] == ("2998-12-31", 1)

    class _Later(date):
        @classmethod
        def today(cls) -> date:
            return date(2999, 1, 1)

    monkeypatch.setattr("backend.contracts.backfill.date", _Later)
    end = (await _run(module))[1]["fields"]["Vertragsende"]
    assert (end["state"], end["reason"], end["stated"]) == (
        "uncertain", "past_end_date", "2998-12-31"
    )


@pytest.mark.asyncio
async def test_a_humans_field_is_shown_and_not_proposed(
    module: _Module, paperless: _Paperless  # noqa: F811
) -> None:
    paperless.add(1, 2029, number="AB-1", end="31.12.2999", notice="3 Monate")
    paperless.hold(1, end="2997-06-30", notice="12-1")
    proposal = (await _run(module))[1]
    assert proposal["fields"]["Vertragsende"] == {
        "state": "owned", "value": None, "quote": "", "source_document_id": None,
        "reason": None, "stated": None,
    }
    assert proposal["fields"]["Kündigungsfrist"]["state"] == "owned"
    assert proposal["current"] == {"Vertragsende": "2997-06-30", "Kündigungsfrist": "1 Monat"}
    assert set(_values(proposal)) == {"Vertragsnummer", "Vertragsstatus"}


@pytest.mark.asyncio
async def test_nothing_to_change_gives_no_proposal(
    module: _Module, paperless: _Paperless  # noqa: F811
) -> None:
    paperless.add(1, 2029, number="AB-1", end="31.12.2999")
    assert set(await _run(module)) == {1}

    # Filled in since: the pending proposal goes. PIQ wrote the end date, a human the rest.
    paperless.hold(1, end="2999-12-31", number="AB-1", status="15-0")
    async with AsyncSessionLocal() as db:
        db.add(ContractFieldWriteORM(
            document_id=1, field_name="Vertragsende", value="2999-12-31", source="user"
        ))
        await db.commit()
    assert await _run(module) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["rejected", "accepted"])
async def test_a_decided_proposal_returns_only_with_something_new(
    module: _Module, paperless: _Paperless, decision: str  # noqa: F811
) -> None:
    paperless.add(1, 2029, number="AB-1", end="31.12.2998")
    before = (await _run(module))[1]
    await _decide(decision)

    again = (await _run(module))[1]
    assert (again["status"], again["decided_by"]) == (decision, "someone")
    assert again["updated_at"] == before["updated_at"]

    paperless.add(2, 2030, number="AB-1", end="31.12.2999")
    new = (await _run(module))[2]
    assert (new["id"], new["status"], new["decided_by"]) == (before["id"], "pending", None)


@pytest.mark.asyncio
async def test_contracts_without_a_term_are_counted(
    module: _Module, paperless: _Paperless  # noqa: F811
) -> None:
    paperless.add(1, 2029, number="AB-1", notice="3 Monate")
    paperless.add(2, 2030, number="AB-1")
    paperless.add(3, 2029, number="CD-2", end="31.12.2999")
    assert (await module.run())["without_term"] == 1
    assert [p["document_id"] for p in await _proposals(module)] == [3]


@pytest.mark.asyncio
async def test_a_failing_contract_keeps_its_proposal(
    module: _Module, paperless: _Paperless  # noqa: F811
) -> None:
    paperless.add(1, 2029, number="AB-1", end="31.12.2999")
    paperless.add(2, 2029, number="CD-2", end="31.12.2999")
    await _run(module)
    paperless.broken = {1}
    assert (await module.run())["state"] == "failed"
    assert {p["document_id"] for p in await _proposals(module)} == {1, 2}
