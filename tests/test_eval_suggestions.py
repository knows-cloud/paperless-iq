"""Smoke test of the suggestion evaluation harness on synthetic fixtures. No quality claim."""

from __future__ import annotations

import json
import zlib
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

import backend.eval.__main__ as cli
from backend import past_corrections
from backend.eval.suggestions import EvalPaperlessClient, _WithoutOwnDocument
from backend.models import PaperlessIQConfig
from backend.orm_models import SuggestionFeedbackORM
from backend.vectors import ChromaVectorStore

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "eval" / "paperless.json").read_text(encoding="utf-8"))
DOCUMENTS = {doc["id"]: doc for doc in FIXTURE["documents"]}

# What the fake LLM proposes, by a word of the document's text.
ANSWERS: dict[str, dict[str, Any]] = {
    "Household": {
        "title": "t",
        "tags": ["insurance", "inbox"],
        "correspondent": "example insurance",
        "document_type": "Contract",
        "storage_path": "Home",
        "custom_fields": {"Interval": "yearly"},
    },
    "Membership": {
        "title": "t",
        "tags": ["Club", "Household"],
        "correspondent": "Example Insurance",
        "document_type": "Contract",
        "custom_fields": {"Amount": "100"},
    },
    "washing": {"title": "t", "tags": [], "document_type": "Contract", "custom_fields": {"Amount": "50,00"}},
}


class _Paperless:
    """Serves the fixture and records every request."""

    def __init__(self) -> None:
        self.methods: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.methods.append(request.method)
        parts = request.url.path.strip("/").split("/")[1:]
        if len(parts) == 2:
            return httpx.Response(200, json=DOCUMENTS[int(parts[1])])
        return httpx.Response(200, json={"results": FIXTURE[parts[0]], "next": None})


class _FakeProvider:
    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def embed(self, text: str, *, is_query: bool = False) -> list[float]:
        vector = [0.0] * 64
        for word in text.lower().split():
            vector[zlib.crc32(word.encode()) % len(vector)] += 1.0
        return vector

    async def complete(self, prompt: str, max_tokens: int, **_: Any) -> str:
        self.prompts.append(prompt)
        return next(json.dumps(answer) for word, answer in ANSWERS.items() if word in prompt)


@pytest.fixture
async def harness(tmp_path, monkeypatch):
    """The CLI with a fake Paperless, a fake LLM and a temporary index of the fixture documents."""
    paperless, provider = _Paperless(), _FakeProvider()
    store = ChromaVectorStore(provider, persist_directory=str(tmp_path / "chroma"))
    names = {item["id"]: item["name"] for item in FIXTURE["correspondents"]}
    for doc in DOCUMENTS.values():
        meta = {"correspondent": names.get(doc["correspondent"]), "tag_ids": doc["tags"]}
        await store.upsert(doc["id"], doc["content"], meta)

    async def _build_stack():
        return store, provider, provider

    config = PaperlessIQConfig(
        llm_provider="ollama", llm_model="m", inbox_tag_id=1, frequency_fallback_count=0, context_window_chars=10_000
    )
    monkeypatch.setattr(cli._settings_svc, "_config", config)
    monkeypatch.setattr(cli, "build_stack", _build_stack)
    monkeypatch.setattr(
        cli,
        "paperless_client",
        lambda: EvalPaperlessClient("http://paperless.example.com", "x", transport=httpx.MockTransport(paperless)),
    )
    return paperless, provider, store


def _report(out_dir: Path) -> dict[str, Any]:
    return json.loads(next(out_dir.glob("suggestions-*.json")).read_text(encoding="utf-8"))


async def test_fixture_run_scores_curated_documents_and_never_writes(tmp_path, capsys, harness):
    paperless, _, _ = harness

    tables = []
    for run in ("first", "second"):
        assert await cli.run_suggestions(50, tmp_path / run) == 0
        tables.append(capsys.readouterr().out.split("\nwritten:")[0])

    assert tables[0] == tables[1]
    assert "Example" not in tables[0]  # no names in the shareable table
    assert set(paperless.methods) == {"GET"}

    report = _report(tmp_path / "second")
    assert sorted(case["document_id"] for case in report["cases"]) == [101, 102, 103]  # 104 is in the inbox
    scores = {name: (metric["hits"], metric["total"]) for name, metric in report["metrics"].items()}
    assert scores == {
        "correspondent": (1, 3),
        "document_type": (2, 3),
        "storage_path": (1, 1),
        "tags_precision": (2, 3),  # the inbox tag is not counted
        "tags_recall": (2, 4),
        "tags_f1": (4, 7),
        "field: Amount": (1, 2),
        "field: Interval": (1, 1),
    }


async def test_analyzer_sees_neither_the_metadata_nor_the_own_index_entry(tmp_path, harness):
    _, provider, _ = harness

    assert await cli.run_suggestions(50, tmp_path) == 0

    for case, prompt in zip(_report(tmp_path)["cases"], provider.prompts, strict=True):
        assert case["similar_search"] == "used"
        neighbours = prompt.split("Most similar curated documents")[1].split("\n\n")[0]
        assert case["current"]["correspondent"] not in neighbours
        assert "Correspondent: none" in prompt


async def test_corrections_reach_the_prompt_but_never_those_of_the_document_under_test(
    tmp_path, monkeypatch, db_engine, harness
):
    factory = async_sessionmaker(bind=db_engine, expire_on_commit=False)
    monkeypatch.setattr(past_corrections, "AsyncSessionLocal", factory)
    async with factory() as session:
        session.add_all(
            SuggestionFeedbackORM(
                suggestion_id=str(number), document_id=number, field="title", outcome="approved",
                suggested=f"wrong {number}", applied=f"right {number}", changed=True,
            )
            for number in (101, 102, 103)
        )
        await session.commit()

    assert await cli.run_suggestions(50, tmp_path) == 0

    report = _report(tmp_path)
    assert all(case["corrections_used"] for case in report["cases"])
    for case, prompt in zip(report["cases"], harness[1].prompts, strict=True):
        assert f"right {case['document_id']}" not in prompt
        block = prompt.split(past_corrections.HEADING)[1]
        assert block.index("- title:") < block.index("Current metadata already on this document")


async def test_failed_similarity_search_fails_the_run(tmp_path, monkeypatch, capsys, harness):
    async def _broken(*_args: Any, **_kwargs: Any):
        raise RuntimeError("index unavailable")

    monkeypatch.setattr(harness[2], "query_similar_metadata", _broken)

    assert await cli.run_suggestions(2, tmp_path) == 1
    assert [case["similar_search"] for case in _report(tmp_path)["cases"]] == ["failed", "failed"]


async def test_own_document_stays_excluded_when_the_caller_names_another(harness):
    real = harness[2]
    store = _WithoutOwnDocument(real)
    store.document_id = 101
    without_own = await real.query_similar_metadata("insurance", 10, exclude_doc_id=101)
    assert without_own != await real.query_similar_metadata("insurance", 10)

    assert await store.query_similar_metadata("insurance", 10, exclude_doc_id=999) == without_own
    assert store.outcome == "used"


async def test_failed_analysis_is_reported_per_document(tmp_path, monkeypatch, capsys, harness):
    async def _broken(*_args: Any, **_kwargs: Any):
        raise RuntimeError("no model")

    monkeypatch.setattr(harness[1], "complete", _broken)

    assert await cli.run_suggestions(50, tmp_path) == 1
    assert f"{'errors':<30}{3:>6}" in capsys.readouterr().out


def _rated(answer: dict[str, Any], level: str | None, **levels: str | None) -> dict[str, Any]:
    """The answer with a note per value: ``level``, or as named in ``levels`` (None: no note)."""
    fields = [name for name in answer if name != "custom_fields"]
    fields += [f"cf:{name}" for name in answer.get("custom_fields", {})]
    notes = [
        {"field": name, "confidence": rating, "evidence": ""}
        for name in fields
        if (rating := levels.get(name.removeprefix("cf:"), level))
    ]
    return answer | {"field_notes": notes}


def _tallies(report: dict[str, Any], level: str) -> dict[str, tuple[int, int, int]]:
    return {n: (t["hits"], t["total"], t["no_reference"]) for n, t in report["confidence"][level].items()}


async def test_confidence_levels_and_the_confident_gate(tmp_path, monkeypatch, capsys, harness):
    link = {"id": 3, "name": "Related", "data_type": "documentlink", "extra_data": None}
    monkeypatch.setitem(FIXTURE, "custom_fields", [*FIXTURE["custom_fields"], link])
    # Passes the gate although the correspondent is wrong.
    household = {
        "title": "t",
        "tags": ["Insurance", "Household", "inbox"],
        "correspondent": "Example Sports Club",
        "document_type": "Contract",
        "storage_path": "Home",
        "custom_fields": {"Interval": "yearly", "Related": "101"},
    }
    monkeypatch.setitem(ANSWERS, "Household", _rated(household, "high"))
    # Passes the gate and nothing scored is wrong; the document has no storage path.
    membership = {"title": "t", "tags": ["club"], "correspondent": "Example Sports Club", "storage_path": "Home"}
    monkeypatch.setitem(ANSWERS, "Membership", _rated(membership, "high"))
    # One tag too many, so the whole list is wrong.
    washing = {
        "title": "t",
        "tags": ["Household", "Club"],
        "document_type": "Invoice",
        "storage_path": "Home",
        "custom_fields": {"Amount": "500,00"},
    }
    monkeypatch.setitem(ANSWERS, "washing", _rated(washing, "medium", document_type="low", Amount=None))

    assert await cli.run_suggestions(50, tmp_path) == 0

    report = _report(tmp_path)
    assert _tallies(report, "high") == {
        "all values": (6, 7, 1),
        "correspondent": (1, 2, 0),
        "document_type": (1, 1, 0),
        "storage_path": (1, 1, 1),
        "tags": (2, 2, 0),
        "field: Interval": (1, 1, 0),
    }
    assert _tallies(report, "medium") == {"all values": (0, 1, 1), "storage_path": (0, 0, 1), "tags": (0, 1, 0)}
    assert _tallies(report, "low") == {"all values": (1, 1, 0), "document_type": (1, 1, 0)}
    assert _tallies(report, "unrated") == {"all values": (1, 1, 0), "field: Amount": (1, 1, 0)}
    assert report["confident_gate"] == {"analysed": 3, "passed": 2, "all_correct": 1}
    cases = {case["document_id"]: case for case in report["cases"]}
    assert cases[103]["ratings"] == {"title": "medium", "tags": "medium", "document_type": "low",
                                     "storage_path": "medium"}
    assert [cases[i]["passes_gate"] for i in (101, 102, 103)] == [True, True, False]
    table = capsys.readouterr().out
    assert "Example" not in table
    assert f"{'all values':<30}{'6/7 +1':>12}{'0/1 +1':>12}{'1/1 +0':>12}{'1/1 +0':>12}" in table
    assert f"{'  no scored value wrong':<30}{1:>6}" in table


@pytest.mark.parametrize("level", ["high", "medium", "low", None])
async def test_each_level_counts_right_and_wrong_and_a_failed_analysis_counts_nowhere(
    tmp_path, monkeypatch, harness, level
):
    monkeypatch.setitem(ANSWERS, "Household", {})  # not a usable reply
    monkeypatch.setitem(ANSWERS, "Membership", {})
    # The inbox tag alone would replace the tags of the document.
    answer = {"tags": ["inbox"], "correspondent": "Example Electronics", "document_type": "Contract"}
    monkeypatch.setitem(ANSWERS, "washing", _rated(answer, level))

    assert await cli.run_suggestions(50, tmp_path) == 1

    report = _report(tmp_path)
    for name in ("high", "medium", "low", "unrated"):
        expected = (1, 3, 0) if name == (level or "unrated") else (0, 0, 0)
        assert _tallies(report, name)["all values"] == expected
    assert report["confident_gate"] == {"analysed": 1, "passed": int(level == "high"), "all_correct": 0}


async def test_client_refuses_to_write():
    paperless = _Paperless()
    client = EvalPaperlessClient("http://paperless.example.com", "x", transport=httpx.MockTransport(paperless))

    with pytest.raises(RuntimeError, match="read-only"):
        await client.patch_document(101, {"title": "t"})
    assert paperless.methods == []
    await client.aclose()
