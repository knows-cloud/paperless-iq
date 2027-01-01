"""Smoke test of the retrieval evaluation harness on synthetic fixtures. No quality claim."""

from __future__ import annotations

import json
import subprocess
import sys
import zlib
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker

import backend.eval.__main__ as cli
from backend.eval.cases import load_cases
from backend.eval.retrieval import CaseResult, _cites_expected, summarize
from backend.orm_models import ConversationSessionORM
from backend.settings_service import _settings_svc
from backend.vectors import ChromaVectorStore, SearchTrace

FIXTURES = Path(__file__).parent / "fixtures" / "eval"


class _FakeProvider:
    """Deterministic bag-of-words embeddings; every answer cites the first source."""

    async def embed(self, text: str, *, is_query: bool = False) -> list[float]:
        vector = [0.0] * 256
        for word in text.lower().replace("?", " ").replace(".", " ").split():
            vector[zlib.crc32(word.encode()) % len(vector)] += 1.0
        return vector

    async def chat(self, messages: list[dict[str, str]], max_tokens: int) -> str:
        return "It says so in [1]."

    async def complete(self, prompt: str, max_tokens: int, output_schema: dict | None = None) -> str:
        return ""


@pytest.fixture
def session_factory(db_engine, monkeypatch):
    """The route stores sessions through ``AsyncSessionLocal``; point it at the test database."""
    factory = async_sessionmaker(bind=db_engine, expire_on_commit=False)
    monkeypatch.setattr("backend.discovery.router.AsyncSessionLocal", factory)
    monkeypatch.setattr("backend.discovery.sessions.AsyncSessionLocal", factory)
    return factory


def _use_stack(monkeypatch, vector_store, provider) -> None:
    async def _build_stack():
        return vector_store, provider, provider

    monkeypatch.setattr(cli, "build_stack", _build_stack)


async def _use_fixture_stack(monkeypatch, tmp_path) -> None:
    provider = _FakeProvider()
    store = ChromaVectorStore(provider, persist_directory=str(tmp_path / "chroma"))
    for doc in json.loads((FIXTURES / "documents.json").read_text(encoding="utf-8")):
        await store.upsert(doc["id"], doc["text"], {"title": doc["title"]})
    _use_stack(monkeypatch, store, provider)


def _report(out_dir: Path):
    return json.loads(next(out_dir.glob("retrieval-*.json")).read_text(encoding="utf-8"))


async def test_fixture_run_is_reproducible(tmp_path, monkeypatch, capsys, session_factory):
    await _use_fixture_stack(monkeypatch, tmp_path)

    tables = []
    for run in ("first", "second"):
        out_dir = tmp_path / run
        assert await cli.run_retrieval(FIXTURES / "discovery_cases.jsonl", out_dir, top_n=5) == 0
        tables.append(capsys.readouterr().out.split("\nwritten:")[0])

    assert tables[0] == tables[1]
    assert "boat" not in tables[0]  # no question text in the shareable table

    report = _report(tmp_path / "second")
    assert report["metrics"] == {
        "recall@1": 0.75,
        "recall@3": 0.75,
        "recall@5": 0.75,
        "recall@10": 0.75,
        "mrr": 0.75,
        "passage_in_context": pytest.approx(2 / 3),
        "correct_citation": 0.75,
    }
    assert [case["phrase_in_context"] for case in report["cases"]] == [True, True, False, None]
    async with session_factory() as db:
        assert await db.scalar(select(func.count()).select_from(ConversationSessionORM)) == 0


async def test_only_the_question_line_is_ignored_in_the_context(tmp_path, monkeypatch, session_factory):
    """The question may also occur in a passage; only its copy at the end of the message must not count."""
    await _use_fixture_stack(monkeypatch, tmp_path)
    cases = tmp_path / "cases.jsonl"
    cases.write_text(
        '{"question": "notice period", "expected_doc_ids": [101], "expected_phrase": "notice period is three"}\n'
        '{"question": "moon landing", "expected_doc_ids": [101], "expected_phrase": "moon landing"}\n'
    )

    assert await cli.run_retrieval(cases, tmp_path, top_n=5) == 0
    assert [case["phrase_in_context"] for case in _report(tmp_path)["cases"]] == [True, False]


async def test_failed_session_delete_keeps_the_results(tmp_path, monkeypatch, caplog, session_factory):
    def _locked(_table):
        raise OperationalError("DELETE", {}, Exception("database is locked"))

    await _use_fixture_stack(monkeypatch, tmp_path)
    monkeypatch.setattr("backend.discovery.router.sa_delete", _locked)

    assert await cli.run_retrieval(FIXTURES / "discovery_cases.jsonl", tmp_path, top_n=5) == 0
    assert len(_report(tmp_path)["cases"]) == 4
    assert caplog.text.count("could not delete session") == 4


async def test_failed_search_is_reported_per_case(tmp_path, monkeypatch, capsys, session_factory):
    class _BrokenStore:
        async def query_chunks(
            self,
            text: str,
            top_n_chunks: int,
            entity_filter: dict | None = None,
            top_n_documents: int = 0,
            trace: SearchTrace | None = None,
        ):
            raise RuntimeError("index unavailable")

    _use_stack(monkeypatch, _BrokenStore(), _FakeProvider())

    assert await cli.run_retrieval(FIXTURES / "discovery_cases.jsonl", tmp_path, top_n=5) == 1
    assert "errors              4" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("argv", "expected"),
    [([], None), (["--question-analysis", "on"], True), (["--question-analysis", "off"], False)],
)
def test_question_analysis_flag_reaches_the_run(monkeypatch, argv, expected):
    seen: list[bool | None] = []

    async def _run(cases_path: Path, out_dir: Path, top_n: int | None, question_analysis: bool | None) -> int:
        seen.append(question_analysis)
        return 0

    monkeypatch.setattr(cli, "run_retrieval", _run)

    assert cli.main(["retrieval", *argv]) == 0
    assert seen == [expected]


@pytest.mark.parametrize("override", [True, False])
async def test_question_analysis_override_applies_to_the_run(tmp_path, monkeypatch, session_factory, override):
    await _use_fixture_stack(monkeypatch, tmp_path)
    monkeypatch.setattr(_settings_svc.config, "discovery_question_analysis", not override)

    assert await cli.run_retrieval(FIXTURES / "discovery_cases.jsonl", tmp_path, 5, override) == 0

    assert _report(tmp_path)["settings"]["discovery_question_analysis"] is override


def test_metrics_use_rank_and_share_of_expected_documents():
    results = [
        CaseResult(case=1, question="q", expected_doc_ids=[1, 2], retrieved_doc_ids=[9, 2, 8, 1]),
        CaseResult(case=2, question="q", expected_doc_ids=[3], error="500: boom"),
    ]
    metrics = summarize(results, top_n=2)
    assert metrics["recall@1"] == 0.0
    assert metrics["recall@3"] == 0.25  # case 1 finds one of two, case 2 nothing
    assert metrics["recall@4"] == 0.5
    assert metrics["mrr"] == 0.25
    assert metrics["passage_in_context"] is None


def test_a_passage_label_counts_as_a_citation_of_its_document():
    assert _cites_expected("See [2b].", [7, 8], [8])
    assert not _cites_expected("See [1a].", [7, 8], [8])


def test_invalid_case_names_the_line(tmp_path):
    cases = tmp_path / "cases.jsonl"
    cases.write_text('{"question": "q", "expected_doc_ids": [1]}\n\n{"question": "q", "expected_ids": [1]}\n')
    with pytest.raises(ValueError, match=r"cases\.jsonl:3"):
        load_cases(cases)


def test_missing_cases_file_is_a_usage_error_and_main_is_not_imported(tmp_path):
    code = (
        "import sys; from backend.eval.__main__ import main; "
        "status = main(['retrieval', '--cases', sys.argv[1]]); "
        "sys.exit(status if 'backend.main' not in sys.modules else 99)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path / "missing.jsonl")], capture_output=True, text=True, check=False
    )
    assert proc.returncode == 2, proc.stderr
    assert "missing.jsonl" in proc.stderr
