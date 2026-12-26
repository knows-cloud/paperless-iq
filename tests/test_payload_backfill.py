"""storage_path / created in the chunk payload, and their backfill without re-embedding."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from backend.payload_backfill import backfill_payload
from backend.vectors import ChromaVectorStore, QdrantVectorStore
from backend.vectors.base import location_date_meta

_JAN_31 = 1706659200  # 2024-01-31T00:00:00Z


class _LLM:
    def __init__(self) -> None:
        self.embeds = 0

    async def embed(self, text: str, *, is_query: bool = False) -> list[float]:
        self.embeds += 1
        return [1.0, 0.5, 0.25, 0.125]


class _Paperless:
    def __init__(self, docs: list[dict[str, Any]], storage_paths: dict[int, str]) -> None:
        self._docs = docs
        self._storage_paths = storage_paths

    async def entity_maps(self, *, refresh: bool = False) -> dict[str, dict[int, str]]:
        return {
            "tags": {},
            "correspondents": {},
            "document_types": {},
            "custom_fields": {},
            "storage_paths": self._storage_paths,
        }

    async def document_pages(
        self, params: dict[str, Any], *, timeout: float = 30
    ) -> AsyncIterator[list[dict[str, Any]]]:
        for doc in self._docs:
            yield [doc]


def _chroma(llm: _LLM, tmp_path: Path) -> ChromaVectorStore:
    return ChromaVectorStore(llm, persist_directory=str(tmp_path))  # type: ignore[arg-type]


def _qdrant(llm: _LLM, tmp_path: Path) -> QdrantVectorStore:
    return QdrantVectorStore(llm, url=":memory:", collection_name="backfill")  # type: ignore[arg-type]


async def _payloads(store: Any) -> dict[str, dict[str, Any]]:
    return {p["id"]: p["metadata"] for p in await store.dump_points()}


@pytest.mark.parametrize(
    ("created", "iso"),
    [("2024-01-31", "2024-01-31"), ("2024-01-31T23:30:00+01:00", "2024-01-31")],
)
def test_location_date_meta_reads_date_and_datetime(created: str, iso: str) -> None:
    assert location_date_meta({"storage_path": "Archive", "created": created}) == {
        "storage_path": "Archive",
        "created": iso,
        "created_ts": _JAN_31,
    }


@pytest.mark.parametrize("created", [None, "", "not a date"])
def test_location_date_meta_without_a_date_has_no_timestamp(created: str | None) -> None:
    assert location_date_meta({"created": created}) == {"storage_path": "", "created": ""}


@pytest.mark.asyncio
@pytest.mark.parametrize("make_store", [_chroma, _qdrant])
async def test_backfill_fills_old_payloads_without_embedding(make_store, tmp_path: Path) -> None:
    llm = _LLM()
    store = make_store(llm, tmp_path)
    # Indexed before the fields existed; document 2 is gone from Paperless since.
    await store.upsert(1, "word " * 600, {"title": "One"})
    await store.upsert(2, "other", {"title": "Two"})
    before = await _payloads(store)
    assert len(before) > 2  # document 1 has several chunks
    embeds = llm.embeds
    paperless = _Paperless(
        [
            {"id": 1, "storage_path": 7, "created": "2024-01-31"},
            {"id": 3, "storage_path": 7, "created": "2024-01-31"},  # not indexed
        ],
        {7: "Archive"},
    )

    await backfill_payload(paperless, store)  # type: ignore[arg-type]
    after = await _payloads(store)
    await backfill_payload(paperless, store)  # type: ignore[arg-type]

    assert await _payloads(store) == after  # idempotent
    assert llm.embeds == embeds
    assert after.keys() == before.keys()
    for chunk_id, meta in after.items():
        added = {"storage_path": "Archive", "created": "2024-01-31", "created_ts": _JAN_31}
        expected = before[chunk_id] | (added if meta["document_id"] == 1 else {})
        assert meta == expected


@pytest.mark.asyncio
async def test_backfill_warns_and_skips_paperless_when_nothing_is_indexed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # An unreachable Qdrant reports no documents, like an empty one.
    store = _qdrant(_LLM(), tmp_path)

    # Reading from this client would raise AttributeError.
    await backfill_payload(object(), store)  # type: ignore[arg-type]

    assert [r.levelname for r in caplog.records if r.name == "backend.payload_backfill"] == ["WARNING"]


@pytest.mark.asyncio
async def test_backfill_keeps_storage_path_whose_name_is_unknown(tmp_path: Path) -> None:
    store = _chroma(_LLM(), tmp_path)
    await store.upsert(1, "text", {"storage_path": "Archive"})
    # e.g. Paperless refused the storage-path list
    await backfill_payload(_Paperless([{"id": 1, "storage_path": 7}], {}), store)  # type: ignore[arg-type]
    assert (await _payloads(store))["1_0"]["storage_path"] == "Archive"
