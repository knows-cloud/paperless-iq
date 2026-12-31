"""/api/contracts/backfill: the scan over the existing contract documents. Invented data only."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import date
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.app_state import get_app_state
from backend.contracts import store
from backend.contracts.router import make_router
from backend.database import AsyncSessionLocal, get_session
from backend.models import PaperlessIQConfig
from backend.ollama_queue import OllamaQueue, Priority
from backend.orm_models import Base, ContractDocumentORM, UserPermissionsORM
from backend.paperless_client import PaperlessNGXClient
from backend.permissions import require_perm

URL = "/api/contracts/backfill"
CONTRACT_TYPE, OTHER_TYPE = 5, 6

_NOTHING = {"value": "", "confidence": "high", "quote": ""}
REPLY = json.dumps(
    dict.fromkeys(
        ("vertragsende", "kuendigungsfrist", "verlaengerung", "vertragsnummer", "vertragsstatus"), _NOTHING
    )
    | {"cancellation_confirmation": False}
)


class _Provider:
    """Records which documents it was asked about; fails on text containing ``kaputt``."""

    def __init__(self) -> None:
        self.read: list[str] = []
        self.release = asyncio.Event()
        self.release.set()

    async def complete(self, prompt: str, *_: Any, **__: Any) -> str:
        text = prompt.rsplit("Document:\n", 1)[1]
        self.read.append(text)
        await self.release.wait()
        if "kaputt" in text:
            raise ConnectionError("provider down")
        return REPLY


class _Paperless:
    def __init__(self, *texts: str) -> None:
        self.documents = {
            i: {
                "id": i, "content": text, "document_type": CONTRACT_TYPE, "correspondent": 3,
                "created": "2029-01-01", "custom_fields": [],
            }
            for i, text in enumerate(texts, 1)
        }
        self.methods: set[str] = set()
        self.broken: set[int] = set()  # these answer 500
        self.on_get: Callable[[], None] = lambda: None  # runs on every request for one document

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.methods.add(request.method)
        parts = request.url.path.strip("/").split("/")[1:]
        if parts == ["custom_fields"]:
            return httpx.Response(200, json={"results": [], "next": None})
        if parts == ["documents"]:  # ignores the filter, like a Paperless that does not know it
            return httpx.Response(200, json={"results": list(self.documents.values()), "next": None})
        self.on_get()
        if int(parts[1]) in self.broken:
            return httpx.Response(500)
        document = self.documents.get(int(parts[1]))
        return httpx.Response(200, json=document) if document else httpx.Response(404)


@dataclass
class _Module:
    app: FastAPI
    client: httpx.AsyncClient
    config: PaperlessIQConfig
    provider: _Provider

    def use(self, paperless: _Paperless) -> None:
        get_app_state(self.app).paperless_client = PaperlessNGXClient(
            "http://paperless.test", "tok", transport=httpx.MockTransport(paperless.handle)
        )

    async def start(self) -> None:
        assert (await self.client.post(URL)).status_code == 200

    async def status(self) -> dict[str, Any]:
        return (await self.client.get(URL)).json()

    async def finished(self) -> dict[str, Any]:
        async with asyncio.timeout(10):
            while (status := await self.status())["state"] == "running":
                await asyncio.sleep(0.01)
        return status

    async def run(self) -> dict[str, Any]:
        await self.start()
        return await self.finished()

    async def reading(self, calls: int) -> None:
        async with asyncio.timeout(10):
            while len(self.provider.read) < calls:
                await asyncio.sleep(0.01)


@pytest_asyncio.fixture(autouse=True)
async def _database(tmp_path, _no_real_database):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'piq.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    AsyncSessionLocal.configure(bind=engine)
    yield
    await engine.dispose()


@pytest_asyncio.fixture
async def module() -> AsyncIterator[_Module]:
    config = PaperlessIQConfig(
        llm_provider="ollama", llm_model="m",
        contracts_enabled=True, contract_document_type_ids=[CONTRACT_TYPE],
    )
    app = FastAPI()
    app.include_router(make_router(lambda: config, require_perm))
    provider = _Provider()
    get_app_state(app).providers = {"ollama": provider}  # pyright: ignore[reportAttributeAccessIssue]  # name-keyed, like a registry
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield _Module(app, client, config, provider)


async def _rows() -> dict[int, ContractDocumentORM]:
    async with AsyncSessionLocal() as db:
        return {row.document_id: row for row in await db.scalars(select(ContractDocumentORM))}


async def _scan_ended() -> None:
    async with asyncio.timeout(10):
        await asyncio.gather(*(t for t in asyncio.all_tasks() if t.get_name() == "Backfill._run"))


def _counts(status: dict[str, Any]) -> tuple[str, int, int, int, int]:
    return status["state"], status["done"], status["total"], status["failed"], status["pending"]


@pytest.mark.asyncio
async def test_a_second_run_makes_no_llm_call_and_refreshes_metadata(module: _Module) -> None:
    paperless = _Paperless("Vertrag A", "Vertrag B", "Ein Brief")
    paperless.documents[3]["document_type"] = OTHER_TYPE
    module.use(paperless)
    assert _counts(await module.status()) == ("idle", 0, 0, 0, 2)

    assert _counts(await module.run()) == ("done", 2, 2, 0, 0)
    assert module.provider.read == ["Vertrag A", "Vertrag B"]

    paperless.documents[1] |= {"correspondent": 4, "created": "2030-02-03"}
    assert _counts(await module.run()) == ("done", 2, 2, 0, 0)
    assert len(module.provider.read) == 2
    row = (await _rows())[1]
    assert (row.correspondent_id, row.document_date) == (4, date(2030, 2, 3))
    assert paperless.methods == {"GET"}


@pytest.mark.asyncio
async def test_changed_text_or_extraction_version_is_read_again(module: _Module, monkeypatch) -> None:
    paperless = _Paperless("Vertrag A", "Vertrag B")
    module.use(paperless)
    await module.run()

    paperless.documents[2]["content"] = "Vertrag B, Nachtrag"
    assert (await module.status())["pending"] == 1
    await module.run()
    assert module.provider.read[2:] == ["Vertrag B, Nachtrag"]

    monkeypatch.setattr(store, "EXTRACTION_VERSION", store.EXTRACTION_VERSION + 1)
    assert (await module.status())["pending"] == 2


@pytest.mark.asyncio
async def test_rows_of_deleted_and_retyped_documents_are_removed(module: _Module) -> None:
    paperless = _Paperless("Vertrag A", "Vertrag B", "Vertrag C")
    module.use(paperless)
    await module.run()

    del paperless.documents[1]
    paperless.documents[2]["document_type"] = OTHER_TYPE
    await module.run()
    assert set(await _rows()) == {3}


@pytest.mark.asyncio
async def test_one_failing_document_does_not_stop_the_run(module: _Module) -> None:
    module.use(_Paperless("Vertrag A", "Vertrag kaputt", "Vertrag C"))
    status = await module.run()
    assert (status["state"], status["done"], status["failed"]) == ("done", 2, 1)
    assert status["pending"] == 1  # the failed one, on the next run
    assert set(await _rows()) == {1, 3}


@pytest.mark.asyncio
async def test_five_failures_in_a_row_stop_the_run(module: _Module) -> None:
    paperless = _Paperless("Vertrag A")
    module.use(paperless)
    await module.run()

    for document_id in range(2, 8):
        paperless.documents[document_id] = paperless.documents[1] | {
            "id": document_id, "content": f"kaputt {document_id}",
        }
    status = await module.run()
    assert (status["state"], status["done"], status["failed"]) == ("failed", 1, 5)
    assert module.provider.read[1:] == [f"kaputt {i}" for i in range(2, 7)]


@pytest.mark.asyncio
async def test_scattered_failures_do_not_add_up_across_skipped_documents(module: _Module) -> None:
    paperless = _Paperless(*(f"Vertrag {'kaputt ' if i % 2 else ''}{i}" for i in range(1, 11)))
    module.use(paperless)
    assert _counts(await module.run()) == ("done", 5, 10, 5, 5)

    paperless.documents[11] = paperless.documents[2] | {"id": 11, "content": "Vertrag 11"}
    assert _counts(await module.run()) == ("done", 6, 11, 5, 5)
    assert 11 in await _rows()


@pytest.mark.asyncio
async def test_clearing_the_types_during_a_run_keeps_the_stored_results(module: _Module) -> None:
    paperless = _Paperless("Vertrag A", "Vertrag B", "Vertrag C")
    module.use(paperless)
    await module.run()

    paperless.documents[1]["content"] = "Vertrag A, Nachtrag"
    module.provider.release.clear()
    await module.start()
    await module.reading(4)
    module.config.contract_document_type_ids = []
    module.provider.release.set()

    assert (await module.finished())["state"] == "done"
    assert set(await _rows()) == {1, 2, 3}


@pytest.mark.asyncio
async def test_a_failing_check_of_an_old_row_does_not_stop_the_run(module: _Module) -> None:
    paperless = _Paperless("Vertrag A", "Vertrag B")
    module.use(paperless)
    await module.run()

    paperless.documents[1]["document_type"] = OTHER_TYPE
    paperless.broken = {1}
    paperless.documents[3] = paperless.documents[2] | {"id": 3, "content": "Vertrag C"}
    assert _counts(await module.run()) == ("done", 2, 3, 1, 0)
    assert set(await _rows()) == {1, 2, 3}  # not known to be gone, so kept


@pytest.mark.asyncio
async def test_the_removal_of_old_rows_stops_like_the_rest(module: _Module) -> None:
    paperless = _Paperless(*(f"Vertrag {i}" for i in range(1, 8)))
    module.use(paperless)
    await module.run()
    for document in paperless.documents.values():
        document["document_type"] = OTHER_TYPE

    paperless.broken = set(paperless.documents)
    assert _counts(await module.run()) == ("failed", 0, 5, 5, 0)

    paperless.broken = set()
    paperless.on_get = lambda: setattr(module.config, "contracts_enabled", False)
    await module.start()
    await _scan_ended()
    module.config.contracts_enabled = True
    assert (await module.status())["state"] == "cancelled"
    assert len(await _rows()) == 6  # only the document being checked was removed


@pytest.mark.asyncio
async def test_no_second_start_and_cancel_after_the_current_document(module: _Module) -> None:
    module.use(_Paperless("Vertrag A", "Vertrag B"))
    module.provider.release.clear()
    await module.start()
    await module.reading(1)

    assert (await module.client.post(URL)).status_code == 409
    assert _counts(await module.status()) == ("running", 0, 2, 0, 2)
    assert (await module.client.post(f"{URL}/cancel")).json()["state"] == "running"
    module.provider.release.set()

    assert _counts(await module.finished()) == ("cancelled", 1, 2, 0, 1)
    assert set(await _rows()) == {1}
    assert _counts(await module.run()) == ("done", 2, 2, 0, 0)  # resumes
    assert module.provider.read == ["Vertrag A", "Vertrag B"]


@pytest.mark.asyncio
async def test_switching_the_module_off_ends_the_run(module: _Module) -> None:
    module.use(_Paperless("Vertrag A", "Vertrag B"))
    module.provider.release.clear()
    await module.start()
    await module.reading(1)

    module.config.contracts_enabled = False
    module.provider.release.set()
    await _scan_ended()  # the routes answer 404 now, so they cannot tell
    module.config.contracts_enabled = True
    assert (await module.status())["state"] == "cancelled"
    assert module.provider.read == ["Vertrag A"]


@pytest.mark.asyncio
async def test_each_llm_call_is_its_own_queue_entry(module: _Module) -> None:
    module.use(_Paperless("Vertrag A", "Vertrag B"))
    queue = OllamaQueue()
    queue.start()
    get_app_state(module.app).ollama_queue = queue
    module.provider.release.clear()
    order: list[str] = []
    try:
        await module.start()
        await module.reading(1)

        async def _analysis() -> None:
            order.append(f"analysis after {len(module.provider.read)}")

        analysis = asyncio.create_task(queue.submit(Priority.ANALYSIS, _analysis))
        await asyncio.sleep(0)
        module.provider.release.set()
        await analysis
        await module.finished()
    finally:
        queue.stop()
    assert order == ["analysis after 1"]  # ran between the two documents


@pytest.mark.asyncio
async def test_no_start_without_document_types(module: _Module) -> None:
    paperless = _Paperless("Vertrag A")
    module.use(paperless)
    await module.run()

    module.config.contract_document_type_ids = []
    assert (await module.client.post(URL)).status_code == 400
    assert (await module.status())["pending"] == 0
    assert set(await _rows()) == {1}


@pytest.mark.asyncio
async def test_404_while_the_module_is_off(module: _Module) -> None:
    module.config.contracts_enabled = False
    proposals = "/api/contracts/proposals"
    for method, url in (("GET", URL), ("POST", URL), ("POST", f"{URL}/cancel"), ("GET", proposals)):
        assert (await module.client.request(method, url)).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("permission", "may_read", "may_start"),
    [("can_view_queue", 200, 403), ("can_approve", 200, 200), ("can_analyze", 403, 403)],
)
async def test_permissions(
    db_engine, monkeypatch, module: _Module, permission: str, may_read: int, may_start: int
) -> None:
    monkeypatch.setattr("backend.permissions._is_auth_required", lambda: True)
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        session.add(UserPermissionsORM(username="user", can_access=True, **{permission: True}))
        await session.commit()

    async def _session() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    app = FastAPI()

    @app.middleware("http")
    async def _login(request: Request, call_next):
        request.state.user = "user"
        return await call_next(request)

    app.include_router(make_router(lambda: module.config, require_perm))
    app.dependency_overrides[get_session] = _session
    get_app_state(app).providers = {"ollama": module.provider}  # pyright: ignore[reportAttributeAccessIssue]
    module.app = app
    module.use(_Paperless())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(URL)).status_code == may_read
        assert (await client.get("/api/contracts/proposals")).status_code == may_read
        assert (await client.post(URL)).status_code == may_start
        assert (await client.post(f"{URL}/cancel")).status_code == may_start
    await _scan_ended()
