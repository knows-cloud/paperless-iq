"""``GET /api/firefly/contract-gaps`` against fake Firefly and Paperless. All data is invented."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import timedelta
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException

from backend.app_state import get_app_state
from backend.firefly.client import FireflyError
from backend.firefly.router import make_router
from backend.models import PaperlessIQConfig
from backend.paperless_client import PaperlessNGXClient
from tests.test_route_firefly_planning import TODAY, FakeFirefly, _tx

URL = "/api/firefly/contract-gaps"
CONTRACT_TYPE, OTHER_TYPE = 7, 8


@dataclass
class _Paperless:
    correspondents: dict[int, str] = field(default_factory=dict)
    documents: list[tuple[int, int]] = field(default_factory=list)  # (correspondent, document type)
    down: bool = False
    counted: int = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("INTERNAL-DETAIL", request=request)
        if request.url.path == "/api/correspondents/":
            rows = [{"id": i, "name": n, "document_count": 1} for i, n in self.correspondents.items()]
            return httpx.Response(200, json={"results": rows, "next": None})
        assert request.url.path == "/api/documents/", request.url.path
        ids = {int(i) for i in request.url.params["correspondent__id__in"].split(",")}
        types = {int(i) for i in request.url.params["document_type__id__in"].split(",")}
        self.counted += 1
        count = sum(c in ids and t in types for c, t in self.documents)
        return httpx.Response(200, json={"count": count, "results": []})


@dataclass
class _Module:
    client: httpx.AsyncClient
    paperless: _Paperless
    config: PaperlessIQConfig
    denied: set[str]
    app: FastAPI


def _pay(account: int, name: str, *days_ago: int, amounts: tuple[str, ...] = ()) -> None:
    """Payments to one counterparty, ``days_ago`` newest first."""
    for i, ago in enumerate(days_ago):
        jid = len(FakeFirefly.tx) + 1
        amount = amounts[i] if amounts else "10.00"
        tx = _tx(jid, TODAY - timedelta(days=ago), amount, account, name, "Sample")
        FakeFirefly.tx[str(jid)] = {"id": str(jid), "attributes": {"transactions": [tx]}}


@pytest_asyncio.fixture
async def module() -> AsyncIterator[_Module]:
    FakeFirefly.reset()
    FakeFirefly.tx = {}
    config = PaperlessIQConfig(
        llm_provider="ollama", llm_model="m", firefly_enabled=True, firefly_timezone="UTC",
        contracts_enabled=True, contract_document_type_ids=[CONTRACT_TYPE],
    )
    denied: set[str] = set()

    def require_perm(*perms: str):
        def check() -> None:
            if denied.intersection(perms):
                raise HTTPException(status_code=403, detail="Forbidden")

        return check

    app = FastAPI()
    app.include_router(make_router(lambda: config, require_perm))
    paperless = _Paperless()
    get_app_state(app).paperless_client = PaperlessNGXClient(
        "http://paperless.test", "tok", transport=httpx.MockTransport(paperless.handle)
    )
    with patch("backend.firefly.routes.context.client_from_config", lambda _c: FakeFirefly()):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield _Module(client, paperless, config, denied, app)


@pytest.mark.asyncio
async def test_lists_only_active_payments_without_a_contract_document(module: _Module) -> None:
    _pay(21, "Example Energy", 5, 35, 65, 95)
    _pay(22, "Sample Gym", 45, 75, 105, amounts=("12.00", "10.00", "10.00"))  # still inside 1.5 months
    _pay(23, "Unknown Landlord", 3, 10, 17, 24)
    _pay(24, "Ended Club", 46, 76, 106)
    module.paperless.correspondents = {1: "Example Energy Ltd", 2: "Sample Gym", 3: "Ended Club"}
    module.paperless.documents = [(1, CONTRACT_TYPE), (2, OTHER_TYPE)]

    resp = await module.client.get(URL)

    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "currency": "EUR",
        "no_document": [{
            "name": "Sample Gym", "frequency": "monthly", "amount": "10.00",
            "last": (TODAY - timedelta(days=45)).isoformat(),
        }],
        "no_correspondent": [{
            "name": "Unknown Landlord", "frequency": "weekly", "amount": "10.00",
            "last": (TODAY - timedelta(days=3)).isoformat(),
        }],
    }


@pytest.mark.asyncio
async def test_counts_every_correspondent_of_that_name_once(module: _Module) -> None:
    _pay(21, "Sample Gym", 5, 35, 65)
    _pay(21, "Sample Gym", 6, 36, 66, amounts=("90.00", "90.00", "90.00"))  # second stream
    module.paperless.correspondents = {1: "Sample Gym", 2: "Sample Gym"}  # two Paperless owners
    module.paperless.documents = [(2, CONTRACT_TYPE)]

    resp = await module.client.get(URL)

    assert resp.json()["no_document"] == resp.json()["no_correspondent"] == []
    assert module.paperless.counted == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("switch", ["firefly_enabled", "contracts_enabled"])
async def test_is_gone_while_a_module_is_off(module: _Module, switch: str) -> None:
    setattr(module.config, switch, False)
    assert (await module.client.get(URL)).status_code == 404


@pytest.mark.asyncio
async def test_needs_the_firefly_permission(module: _Module) -> None:
    module.denied.add("can_firefly")
    assert (await module.client.get(URL)).status_code == 403


@pytest.mark.asyncio
async def test_needs_selected_contract_types(module: _Module) -> None:
    module.config.contract_document_type_ids = []
    resp = await module.client.get(URL)
    assert (resp.status_code, resp.json()["detail"]) == (400, "No contract document types selected.")


@pytest.mark.asyncio
async def test_firefly_down_answers_with_the_generic_message(module: _Module) -> None:
    async def fail(*_: object) -> list[object]:
        raise FireflyError("Firefly III is not reachable", remote="INTERNAL-DETAIL")

    with patch.object(FakeFirefly, "list_transactions", fail):
        resp = await module.client.get(URL)

    assert (resp.status_code, resp.json()["detail"]) == (502, "Firefly III is not reachable")


@pytest.mark.asyncio
async def test_paperless_down_or_missing(module: _Module) -> None:
    module.paperless.down = True
    resp = await module.client.get(URL)
    assert (resp.status_code, resp.json()["detail"]) == (502, "Paperless NGX request failed (not reachable).")

    get_app_state(module.app).paperless_client = None
    assert (await module.client.get(URL)).status_code == 503
