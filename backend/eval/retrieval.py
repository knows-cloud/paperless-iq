"""Discovery retrieval evaluation: send cases through ``POST /api/discover`` and score them (D-43).

The route is used as a black box, so the numbers stay comparable when its internals change.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Literal, cast

import httpx
from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, ValidationError

from backend.app_state import get_app_state
from backend.discovery.router import make_router
from backend.paperless_client import PaperlessNGXClient
from backend.protocols import LLMProvider, VectorStore
from backend.provider_registry import ProviderRegistry

logger = logging.getLogger(__name__)


class HistoryTurn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["user", "assistant"]
    content: str


class EvalCase(BaseModel):
    """One line of the cases file."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: str = Field(min_length=1)
    expected_doc_ids: list[PositiveInt] = Field(min_length=1)
    expected_phrase: str | None = Field(default=None, min_length=1)
    history: list[HistoryTurn] = []


class CaseResult(BaseModel):
    case: int
    question: str
    expected_doc_ids: list[int]
    retrieved_doc_ids: list[int] = []  # in citation order, best first
    phrase_in_context: bool | None = None  # None: the case expects no phrase
    correct_citation: bool = False
    answer: str = ""
    error: str | None = None


def load_cases(path: Path) -> list[EvalCase]:
    cases: list[EvalCase] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            cases.append(EvalCase.model_validate_json(line))
        except ValidationError as exc:
            raise ValueError(f"{path}:{number}: {exc}") from exc
    if not cases:
        raise ValueError(f"{path}: no cases")
    return cases


class _RecordingProvider:
    """Passes the route's LLM calls through and keeps the context of the answer call."""

    def __init__(self, inner: LLMProvider) -> None:
        self._inner = inner
        self.context = ""

    async def chat(self, messages: list[dict[str, str]], max_tokens: int) -> str:
        self.context = messages[-1]["content"]
        return await self._inner.chat(messages, max_tokens)  # pyright: ignore[reportUnknownMemberType]  # protocol

    async def complete(self, prompt: str, max_tokens: int) -> str:
        return await self._inner.complete(prompt, max_tokens)


def _normalise(text: str) -> str:
    return " ".join(text.split()).casefold()


def _cites_expected(answer: str, retrieved: list[int], expected: list[int]) -> bool:
    """True if any ``[N]`` or ``[Na]`` in the answer points at an expected document (N = position in ``retrieved``)."""
    cited = (int(n) for n in re.findall(r"\[(\d+)[a-z]?\]", answer))
    return any(0 < n <= len(retrieved) and retrieved[n - 1] in expected for n in cited)


def _allow_all(_permission: str) -> Callable[[], None]:
    """Stands in for ``require_perm``: there is no user on the command line."""
    return lambda: None


class _Roles:
    """The roles the route asks the provider registry for."""

    def __init__(self, llm: _RecordingProvider, utility: LLMProvider) -> None:
        self._llm, self._utility = llm, utility

    def for_llm(self) -> _RecordingProvider:
        return self._llm

    def for_utility(self) -> LLMProvider:
        return self._utility


async def run_cases(  # noqa: PLR0913 - the parts of the app under test, injected one by one
    cases: Sequence[EvalCase],
    vector_store: VectorStore,
    provider: LLMProvider,
    utility: LLMProvider,
    top_n: int,
    *,
    paperless: PaperlessNGXClient | None = None,
) -> list[CaseResult]:
    """Run the cases one after another. Long-term memory is off so that runs are comparable."""
    recorder = _RecordingProvider(provider)
    app = FastAPI()
    app.include_router(make_router(_allow_all))
    state = get_app_state(app)
    state.vector_store = vector_store
    state.providers = cast("ProviderRegistry", _Roles(recorder, utility))
    state.memory_store = None
    state.paperless_client = paperless

    transport = httpx.ASGITransport(app=app)
    # In-process calls to our own route, not to Paperless.
    async with httpx.AsyncClient(transport=transport, base_url="http://eval") as client:  # noqa: TID251
        return [await _run_case(client, recorder, number, case, top_n) for number, case in enumerate(cases, start=1)]


async def _run_case(
    client: httpx.AsyncClient,  # noqa: TID251
    recorder: _RecordingProvider,
    number: int,
    case: EvalCase,
    top_n: int,
) -> CaseResult:
    result = CaseResult(
        case=number,
        question=case.question,
        expected_doc_ids=case.expected_doc_ids,
        phrase_in_context=None if case.expected_phrase is None else False,
    )
    recorder.context = ""
    body: dict[str, Any] = {
        "question": case.question,
        "top_n": top_n,
        "history": [turn.model_dump() for turn in case.history],
    }
    try:
        response = await client.post("/api/discover", json=body)
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        result.error = f"{exc.response.status_code}: {exc.response.json().get('detail')}"
        return result
    except Exception as exc:
        result.error = f"{type(exc).__name__}: {exc}"
        return result

    data = response.json()
    result.answer = data["answer"]
    result.retrieved_doc_ids = [source["document_id"] for source in data["sources"]]
    result.correct_citation = _cites_expected(result.answer, result.retrieved_doc_ids, case.expected_doc_ids)
    if case.expected_phrase is not None:
        # The message ends with the question, which must not count as a hit.
        context = recorder.context.removesuffix(case.question)
        result.phrase_in_context = _normalise(case.expected_phrase) in _normalise(context)

    # The route stored a session; remove it, or it would later be turned into long-term memories.
    if session_id := data["session_id"]:
        try:
            (await client.delete(f"/api/discover/sessions/{session_id}")).raise_for_status()
        except Exception:  # ASGITransport re-raises the route's errors; they must not cost the run
            logger.warning("Case %d: could not delete session %s", number, session_id, exc_info=True)
    return result


def cutoffs(top_n: int) -> list[int]:
    """The k values of Recall@k. The route lists up to ``4 * top_n`` sources; ranks past ``2 * top_n`` are cut off."""
    return sorted({1, 3, top_n, 2 * top_n})


def _recall(result: CaseResult, k: int) -> float:
    expected = set(result.expected_doc_ids)
    return len(expected & set(result.retrieved_doc_ids[:k])) / len(expected)


def _first_rank(result: CaseResult) -> int | None:
    return next(
        (rank for rank, doc in enumerate(result.retrieved_doc_ids, start=1) if doc in result.expected_doc_ids), None
    )


def _mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def summarize(results: Sequence[CaseResult], top_n: int) -> dict[str, float | None]:
    """Means over all cases; a failed case counts as a miss."""
    metrics = {f"recall@{k}": _mean([_recall(r, k) for r in results]) for k in cutoffs(top_n)}
    metrics["mrr"] = _mean([1 / rank if (rank := _first_rank(r)) else 0.0 for r in results])
    metrics["passage_in_context"] = _mean(
        [float(r.phrase_in_context) for r in results if r.phrase_in_context is not None]
    )
    metrics["correct_citation"] = _mean([float(r.correct_citation) for r in results])
    return metrics


def format_table(results: Sequence[CaseResult], top_n: int) -> str:
    """Numbers only, no questions or titles, so the output can be shared."""
    yes_no = {True: "yes", False: "no", None: "-"}
    lines = [f"{'case':>4}  {'rank':>4}  {f'recall@{top_n}':>9}  {'passage':>7}  {'cited':>5}"]
    for r in results:
        lines.append(
            f"{r.case:>4}  {_first_rank(r) or '-':>4}  {_recall(r, top_n):>9.2f}  "
            f"{yes_no[r.phrase_in_context]:>7}  {yes_no[r.correct_citation]:>5}" + ("  ERROR" if r.error else "")
        )
    lines.append("")
    for name, value in summarize(results, top_n).items():
        lines.append(f"{name:<20}{'-' if value is None else f'{value:.3f}'}")
    lines.append(f"{'cases':<20}{len(results)}")
    lines.append(f"{'errors':<20}{sum(r.error is not None for r in results)}")
    return "\n".join(lines)
