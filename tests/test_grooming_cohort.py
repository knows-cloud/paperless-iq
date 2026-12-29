"""Which assigned documents the grooming scan flags (D-64).

All scores are synthetic: the entity vector is ``[1, 0]`` and each chunk vector
is built so that its ``(cos + 1) / 2`` score is exactly the wanted number.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from backend.grooming_cohort import cohort_mismatches, cohort_outliers, compute_cohort_percentiles
from backend.name_matching import is_whole_word_of
from backend.vectors import ChromaVectorStore, QdrantVectorStore, base
from tests.test_grooming import _config, _entity_row, _make_scan_service
from tests.test_unit_qdrant_hybrid import _FakeSparseEncoder

# Local (:memory:) Qdrant logs a benign "payload indexes have no effect" warning.
pytestmark = pytest.mark.filterwarnings("ignore::UserWarning")


class _NoEmbed:
    """The scan is zero-embed; any embed call is a failure."""

    async def embed(self, text: str, *, is_query: bool = False) -> list[float]:
        raise AssertionError("the scan must not embed")

    async def health_check(self) -> bool:
        return True


def _points(doc_id: int, *scores: float) -> list[dict[str, Any]]:
    points = []
    for i, score in enumerate(scores):
        cos = 2 * score - 1
        points.append({
            "id": f"{doc_id}_{i}",
            "vector": [cos, (1 - cos * cos) ** 0.5],
            "document": f"doc {doc_id} chunk {i} score {score}",
            "metadata": {"document_id": doc_id, "title": f"Doc {doc_id}", "chunk_index": i},
        })
    return points


def _store(backend: str, tmp_path) -> QdrantVectorStore | ChromaVectorStore:
    if backend in ("qdrant", "hybrid"):  # hybrid: named vectors
        store = QdrantVectorStore(
            _NoEmbed(), url=":memory:", collection_name="cohort", hybrid_search=backend == "hybrid"
        )
        store._sparse_encoder = _FakeSparseEncoder()  # avoid the lazy fastembed load
        return store
    return ChromaVectorStore(_NoEmbed(), persist_directory=str(tmp_path), collection_name="cohort")


async def _scan(
    db_engine,
    store,
    assigned: list[int],
    *,
    entity_type: str = "tag",
    name: str = "Topic",
    correspondents: dict[int, str] | None = None,
    **config: Any,
) -> list[dict]:
    """Run a scan of one entity (id 1) over ``assigned``; ``correspondents`` maps document → name."""
    correspondents = correspondents or {}
    names = sorted(set(correspondents.values()))
    row = _entity_row(entity_type, 1, name)
    row.embedding_json = json.dumps([1.0, 0.0])
    async with async_sessionmaker(bind=db_engine, expire_on_commit=False)() as session:
        session.add(row)
        await session.commit()
        service = _make_scan_service(session, store, _config(**config))

        async def fake_docs(filter_param, entity_id, limit):
            return [
                {
                    "id": d,
                    "title": f"Doc {d}",
                    "correspondent": names.index(correspondents[d]) + 1 if d in correspondents else None,
                }
                for d in assigned
            ]

        async def fake_entities(etype):
            return [{"id": i + 1, "name": n, "document_count": 1} for i, n in enumerate(names)]

        service._fetch_entity_docs = fake_docs
        service._fetch_paperless_entities = fake_entities
        candidates, _stats = await service.collect_scan_candidates([entity_type])
    return candidates


# Twelve documents that all fit about equally well.
_TIGHT = {d: 0.66 + 0.004 * d for d in range(1, 13)}


@pytest.mark.asyncio
async def test_long_documents_do_not_hide_the_others(db_engine, tmp_path) -> None:
    store = _store("qdrant", tmp_path)
    for doc_id, score in _TIGHT.items():
        chunks = 40 if doc_id > 10 else 1  # two long documents fill a chunk limit of 60
        await store.load_points(_points(doc_id, *[score] * chunks))

    assert await _scan(db_engine, store, list(_TIGHT), grooming_scan_top_k=10) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["qdrant", "chroma"])
async def test_one_clear_outlier_is_flagged_with_its_real_score(db_engine, tmp_path, backend) -> None:
    store = _store(backend, tmp_path)
    scores = {**_TIGHT, 13: 0.45}
    for doc_id, score in scores.items():
        await store.load_points(_points(doc_id, score))

    entity_type = "tag" if backend == "qdrant" else "correspondent"
    # Chroma filters this cohort by document id, not by the stored name.
    candidates = await _scan(db_engine, store, list(scores), entity_type=entity_type)

    assert [(c["document_id"], c["reason"]) for c in candidates] == [(13, "cohort_bottom")]
    assert candidates[0]["score"] == pytest.approx(0.45, abs=1e-3)
    assert candidates[0]["best_passage"] == "doc 13 chunk 0 score 0.45"


# ── Cohort rules ──

_RULES: dict[str, Any] = {"rank_cohort": True, "remove_threshold": 0.35, "remove_percentile": 10}


def _flagged(scores: dict[int, float], **overrides: Any) -> list[int]:
    assigned = set(overrides.pop("assigned", scores))
    return [m[0] for m in cohort_mismatches(scores, assigned, **{**_RULES, **overrides})]


def test_tight_cohort_flags_nothing_and_one_outlier_exactly_itself() -> None:
    assert _flagged(_TIGHT) == []
    assert _flagged({**_TIGHT, 13: 0.45}) == [13]


def test_identical_scores_need_the_minimum_gap() -> None:
    same = {d: 0.7 for d in range(1, 12)}  # MAD 0
    assert cohort_outliers({**same, 12: 0.66}) == set()
    assert cohort_outliers({**same, 12: 0.60}) == {12}


def test_equal_scores_share_a_percentile() -> None:
    percentiles = compute_cohort_percentiles({**{d: 0.7 for d in range(1, 11)}, 11: 0.5, 12: 0.5})
    assert percentiles[11] == percentiles[12] == 0.0
    assert percentiles[1] == percentiles[10] > 0


def test_percentile_zero_switches_the_cohort_rule_off() -> None:
    scores = {**_TIGHT, 13: 0.45, 14: 0.1}
    assert _flagged(scores, remove_percentile=0) == [14]  # below the absolute threshold only


def test_unscored_document_does_not_shift_the_cohort() -> None:
    scores = {**_TIGHT, 13: 0.45}
    assert cohort_mismatches(scores, {*scores, 99}, **_RULES) == cohort_mismatches(scores, set(scores), **_RULES)
    # nine scored documents are too few, however many are assigned
    nine = {d: s for d, s in scores.items() if d >= 5}
    assert _flagged(nine, assigned={*nine, 90, 91}) == []


# ── Tag name in the correspondent name ──


@pytest.mark.parametrize(
    ("tag", "correspondent", "expected"),
    [
        ("Office", "Office for Social Affairs", True),
        ("office", "OFFICE FOR SOCIAL AFFAIRS", True),
        ("Social Affairs", "Office for Social Affairs", True),
        ("Büro", "Buero Example", True),
        ("Office", "Example-Office Ltd", True),
        ("Office", "Officers Club", False),
        ("Office", "Backoffice GmbH", False),
        ("Office Affairs", "Office for Social Affairs", False),
        ("", "Office", False),
    ],
)
def test_whole_word_of(tag: str, correspondent: str, expected: bool) -> None:
    assert is_whole_word_of(tag, correspondent) is expected


@pytest.mark.asyncio
async def test_tag_in_correspondent_name_is_not_removed(db_engine, tmp_path) -> None:
    store = _store("qdrant", tmp_path)
    scores = {**_TIGHT, 13: 0.1, 14: 0.1}
    for doc_id, score in scores.items():
        await store.load_points(_points(doc_id, score))

    candidates = await _scan(
        db_engine, store, list(scores), name="office",
        correspondents={13: "Office for Social Affairs", 14: "Example Bank"},
    )

    assert [c["document_id"] for c in candidates] == [14]


# ── Backends ──


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["qdrant", "hybrid", "chroma"])
async def test_best_chunks_cover_every_document_with_chunks(monkeypatch, tmp_path, backend) -> None:
    monkeypatch.setattr(base, "_SCORE_BATCH_DOCS", 2)
    store = _store(backend, tmp_path)
    await store.load_points(_points(1, *[0.9] * 300, 0.95))
    await store.load_points(_points(2, 0.2, 0.3))
    await store.load_points(_points(3, 0.4))
    await store.load_points(_points(4, 0.99))  # not asked for

    hits = await store.best_chunks_by_vector([1.0, 0.0], [1, 2, 3, 5])

    assert {h.document_id: h.score for h in hits} == pytest.approx({1: 0.95, 2: 0.3, 3: 0.4}, abs=1e-3)
    assert {h.document_id: h.passage for h in hits}[2] == "doc 2 chunk 1 score 0.3"


@pytest.mark.asyncio
async def test_chroma_tags_keep_the_absolute_rule_only(db_engine, tmp_path) -> None:
    store = _store("chroma", tmp_path)
    scores = {**_TIGHT, 13: 0.45, 14: 0.1}
    for doc_id, score in scores.items():
        await store.load_points(_points(doc_id, score))

    candidates = await _scan(db_engine, store, list(scores))

    assert [(c["document_id"], c["reason"]) for c in candidates] == [(14, "low_score")]


@pytest.mark.asyncio
async def test_scan_with_empty_index_flags_nothing(db_engine, tmp_path) -> None:
    assert await _scan(db_engine, _store("qdrant", tmp_path), list(_TIGHT)) == []
