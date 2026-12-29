"""Answer feedback: ``POST /api/discover/feedback`` appends retrieval eval cases (D-64)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, HTTPException

import backend.discovery.router as discovery_router
from backend.app_state import get_app_state
from backend.eval import cases as eval_cases
from backend.eval.cases import load_cases


class _Paperless:
    async def get_document(self, document_id: int) -> dict[str, Any]:
        if document_id == 404:
            request = httpx.Request("GET", "http://paperless.example.com")
            raise httpx.HTTPStatusError("missing", request=request, response=httpx.Response(404, request=request))
        return {"id": document_id}


def _allow(_permission: str) -> Callable[[], None]:
    return lambda: None


def _deny(permission: str) -> Callable[[], None]:
    def _dep() -> None:
        raise HTTPException(status_code=403, detail=permission)

    return _dep


@pytest.fixture
def cases_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "eval" / "discovery_cases.jsonl"
    monkeypatch.setattr(discovery_router, "CASES_FILE", path)
    return path


async def _post(body: dict[str, Any], require_perm: Callable[..., Any] = _allow) -> httpx.Response:
    app = FastAPI()
    app.include_router(discovery_router.make_router(require_perm))
    get_app_state(app).paperless_client = _Paperless()  # type: ignore[assignment]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:  # noqa: TID251
        return await client.post("/api/discover/feedback", json=body)


async def test_feedback_appends_a_case_the_eval_reads(cases_file: Path) -> None:
    history = [{"role": "user", "content": "Which contract?"}, {"role": "assistant", "content": "This one [1]."}]
    body = {"question": " When does it\u2028end? ", "expected_doc_ids": [7, 7, 9], "history": history}

    assert (await _post(body)).json() == {"saved": True}
    assert (await _post(body)).status_code == 200  # a repeat is not stored twice
    assert (await _post({"question": "Second", "expected_doc_ids": [1]})).status_code == 200

    first, second = load_cases(cases_file)
    assert first.question == "When does it\u2028end?"
    assert first.expected_doc_ids == [7, 9]
    assert [turn.model_dump() for turn in first.history] == history
    assert second.history == []


async def test_a_file_without_final_newline_stays_readable(cases_file: Path) -> None:
    cases_file.parent.mkdir()
    cases_file.write_text('{"question": "Hand written", "expected_doc_ids": [1]}')

    assert (await _post({"question": "New", "expected_doc_ids": [2]})).status_code == 200

    assert [case.question for case in load_cases(cases_file)] == ["Hand written", "New"]


@pytest.mark.parametrize(
    "body",
    [
        {"question": "  ", "expected_doc_ids": [1]},
        {"question": "q", "expected_doc_ids": []},
        {"question": "q", "expected_doc_ids": [0]},
        {"question": "q", "expected_doc_ids": [404]},
        {"question": "q" * 4001, "expected_doc_ids": [1]},
        {"question": "q", "expected_doc_ids": [1], "history": [{"role": "system", "content": "x"}]},
        {"question": "q", "expected_doc_ids": [1], "history": [{"role": "user", "content": "x"}] * 9},
        {"question": "q", "expected_doc_ids": [1], "history": [{"role": "user", "content": "x" * 20_001}]},
    ],
)
async def test_invalid_feedback_writes_nothing(cases_file: Path, body: dict[str, Any]) -> None:
    assert (await _post(body)).status_code == 422
    assert not cases_file.exists()


async def test_feedback_needs_the_discover_permission(cases_file: Path) -> None:
    response = await _post({"question": "q", "expected_doc_ids": [1]}, _deny)

    assert (response.status_code, response.json()["detail"]) == (403, "can_discover")
    assert not cases_file.exists()


async def test_a_full_cases_file_takes_no_more(cases_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(eval_cases, "_MAX_CASES_BYTES", 10)

    assert (await _post({"question": "q", "expected_doc_ids": [1]})).status_code == 507
    assert not cases_file.exists()
