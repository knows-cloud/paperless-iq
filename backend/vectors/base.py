"""Helpers shared by the vector store backends."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from typing import Any, cast

from backend.models import SearchResult
from backend.protocols import LLMProvider, Reranker
from backend.vectors.chunking import _chunk  # pyright: ignore[reportPrivateUsage]  # shared within backend.vectors

logger = logging.getLogger(__name__)

# The head of a document carries sender and subject; only these chunks look for similar ones (D-45).
_QUERY_HEAD_CHUNKS = 3
# Documents per backend request when the grooming scan scores a cohort (D-66).
_SCORE_BATCH_DOCS = 200

PAPERLESS_URL = os.getenv("PAPERLESS_URL", "http://localhost:8000")


def _deeplink(doc_id: int) -> str:
    base = PAPERLESS_URL.rstrip("/")
    return f"{base}/documents/{doc_id}/details"


@dataclass(frozen=True, slots=True)
class Candidate:
    """One chunk hit from a backend search; ``score`` is normalised to [0,1].

    ``dense_score`` is set only where ``score`` merely ranks within one result
    set (hybrid fusion) and ``min_score`` needs an absolute value. For the debug
    view (D-65) every candidate of a ``trace`` carries it.
    """

    document_id: int
    title: str
    passage: str
    score: float
    chunk_index: int = 0
    tags_json: str = "[]"
    tag_ids_json: str = "[]"
    correspondent: str = ""
    document_type: str = ""
    custom_fields_json: str = "{}"
    storage_path: str = ""
    created: str = ""
    dense_score: float | None = None
    sparse_score: float | None = None  # raw keyword score, debug view only
    rerank_score: float | None = None  # debug view only; ``score`` holds it otherwise
    matches_filter: bool = False  # debug view only

    @classmethod
    def from_payload(
        cls,
        payload: Mapping[str, Any],
        *,
        document_id: int,
        passage: str | None,
        score: float,
        dense_score: float | None = None,
    ) -> Candidate:
        """Build from the stored per-chunk fields (see ``_build_base_meta``)."""
        return cls(
            document_id=document_id or 0,
            title=payload.get("title") or "",
            passage=passage or "",
            score=score,
            dense_score=dense_score,
            chunk_index=payload.get("chunk_index") or 0,
            tags_json=payload.get("tags_json") or "[]",
            tag_ids_json=payload.get("tag_ids_json") or "[]",
            correspondent=payload.get("correspondent") or "",
            document_type=payload.get("document_type") or "",
            custom_fields_json=payload.get("custom_fields_json") or "{}",
            storage_path=payload.get("storage_path") or "",
            created=payload.get("created") or "",
        )

    @property
    def deeplink_url(self) -> str:
        return _deeplink(self.document_id)


@dataclass(slots=True)
class SearchTrace:
    """What one ``query_chunks`` call did, for the debug view (D-65)."""

    candidates: list[Candidate] = field(default_factory=list[Candidate])
    filters: dict[str, Any] = field(default_factory=dict[str, Any])  # those the filtered pass used


@dataclass(frozen=True, slots=True)
class SimilarDocument:
    """Stored metadata of one neighbouring document; ``score`` is that of its best chunk."""

    title: str
    correspondent: str
    document_type: str
    tags: list[str]
    custom_fields: dict[str, Any]
    storage_path: str
    created: str
    score: float
    document_id: int


def _build_embed_prefix(metadata: dict[str, Any]) -> str:  # pyright: ignore[reportUnusedFunction]  # used by sibling modules
    """Build the metadata prefix prepended to every chunk before embedding.

    Captures WHO/WHAT the document is (title, type, correspondent, tags,
    custom fields) so the vector reflects identity, not just raw OCR content.
    Shared by every backend so the embedded text is identical across stores.
    """
    prefix_parts: list[str] = []
    if metadata.get("title"):
        prefix_parts.append(f"Title: {metadata['title']}")
    if metadata.get("document_type"):
        prefix_parts.append(f"Type: {metadata['document_type']}")
    if metadata.get("correspondent"):
        prefix_parts.append(f"From: {metadata['correspondent']}")
    tags: list[Any] | str = metadata.get("tags") or []
    if isinstance(tags, list) and any(tags):
        # Coerce defensively: callers should pass tag names, but a stray ID
        # (int) must not crash embedding for the whole document.
        prefix_parts.append(f"Tags: {', '.join(str(t) for t in tags if t)}")
    cf_values: dict[str, Any] = metadata.get("custom_fields") or {}
    for cf_name, cf_value in cf_values.items():
        if cf_value is not None and str(cf_value).strip():
            prefix_parts.append(f"{cf_name}: {cf_value}")
    return "\n".join(prefix_parts) + "\n\n" if prefix_parts else ""


def location_date_meta(metadata: Mapping[str, Any]) -> dict[str, Any]:
    """``storage_path``, ``created`` (ISO date) and ``created_ts`` (Unix seconds at
    UTC midnight, for range filters; absent without a date) of a stored chunk."""
    fields: dict[str, Any] = {"storage_path": metadata.get("storage_path") or "", "created": ""}
    try:
        # Paperless sends a date, older versions a datetime with the date in front.
        day = date.fromisoformat(str(metadata.get("created") or "")[:10])
    except ValueError:
        return fields
    fields["created"] = day.isoformat()
    fields["created_ts"] = int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp())
    return fields


def _build_base_meta(doc_id: int, metadata: dict[str, Any]) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]  # used by sibling modules
    """Per-chunk payload fields stored by every backend (shared shape).

    ``tag_ids_json`` is the canonical, migration-safe form of the document's
    tag IDs (Chroma metadata can't hold lists). Backends that can filter on
    arrays (Qdrant) derive a list from it; it powers ``exclude_tag_id``.
    """
    tag_ids: list[Any] = metadata.get("tag_ids") or []
    return {
        "document_id": doc_id,
        "title": metadata.get("title", ""),
        "tags_json": json.dumps(metadata.get("tags", [])),
        "tag_ids_json": json.dumps([int(t) for t in tag_ids]),
        "correspondent": metadata.get("correspondent") or "",
        "document_type": metadata.get("document_type") or "",
        "custom_fields_json": json.dumps(metadata.get("custom_fields") or {}),
        **location_date_meta(metadata),
    }


def _meta_has_tag(meta: Mapping[str, Any], tag_id: int) -> bool:  # pyright: ignore[reportUnusedFunction]  # used by sibling modules
    """True if the chunk's stored tag_ids_json contains ``tag_id``."""
    try:
        ids = json.loads(meta.get("tag_ids_json") or "[]")
    except (json.JSONDecodeError, TypeError):
        return False
    return tag_id in ids


def format_passage_header(hit: Candidate) -> str:
    """``Title | Correspondent | Type | Date`` of a hit; empty fields are left out.

    Put above the passage for the reranker and in the LLM context.
    """
    return " | ".join(v for v in (hit.title, hit.correspondent, hit.document_type, hit.created) if v)


async def _maybe_rerank(
    reranker: Reranker | None, query: str, candidates: list[Candidate]
) -> list[float] | None:
    """Per-candidate rerank scores in [0,1], or None when no reranker is set."""
    if reranker is None or not candidates:
        return None
    return await reranker.rerank(query, [f"{format_passage_header(c)}\n{c.passage}" for c in candidates])


def _assemble_doc_results(
    candidates: list[Candidate],
    rerank_scores: list[float] | None,
    min_score: float,
    top_n: int,
) -> list[SearchResult]:
    """Drop chunks below min_score, group the rest by document (best score per
    doc), sort by score desc, and return up to top_n results.

    ``rerank_scores`` (aligned to ``candidates``) overrides the score when
    present. Shared by every backend.
    """
    seen: dict[int, Candidate] = {}
    for c in _assemble_chunk_results(candidates, rerank_scores, min_score):
        doc_id = c.document_id
        if doc_id and (doc_id not in seen or c.score > seen[doc_id].score):
            seen[doc_id] = c

    results: list[SearchResult] = []
    for doc_id, info in sorted(seen.items(), key=lambda x: x[1].score, reverse=True):
        results.append(SearchResult(
            document_id=doc_id,
            document_title=info.title,
            passage=info.passage,
            score=info.score,
            deeplink_url=_deeplink(doc_id),
        ))
    return results[:top_n]


def _assemble_chunk_results(
    candidates: list[Candidate],
    rerank_scores: list[float] | None,
    min_score: float,
) -> list[Candidate]:
    """Filter ungrouped chunk candidates by min_score; when reranked, override
    the score and re-sort by it (vector order is already distance-sorted).

    ``min_score`` applies to the rerank score, else to ``dense_score`` where the
    backend set one, else to ``score``.
    """
    out: list[Candidate] = []
    for i, c in enumerate(candidates):
        score = rerank_scores[i] if rerank_scores is not None else c.score
        absolute = c.dense_score if rerank_scores is None and c.dense_score is not None else score
        if absolute < min_score:
            continue
        out.append(replace(c, score=score))
    if rerank_scores is not None:
        out.sort(key=lambda c: c.score, reverse=True)
    return out


def _from_json[T: (list[Any], dict[str, Any])](raw: str, kind: type[T]) -> T:
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return kind()
    return value if isinstance(value, kind) else kind()


def _similar_documents(candidates: list[Candidate], top_n: int) -> list[SimilarDocument]:
    """The first ``top_n`` distinct documents among ``candidates`` (best first)."""
    documents: dict[int, SimilarDocument] = {}
    for c in candidates:
        if len(documents) >= top_n:
            break
        if c.document_id in documents:
            continue
        documents[c.document_id] = SimilarDocument(
            title=c.title,
            correspondent=c.correspondent,
            document_type=c.document_type,
            tags=[str(t) for t in _from_json(c.tags_json, list) if t],
            custom_fields=_from_json(c.custom_fields_json, dict),
            storage_path=c.storage_path,
            created=c.created,
            score=c.score,
            document_id=c.document_id,
        )
    return list(documents.values())


class _EmbeddingBackedStore:  # pyright: ignore[reportUnusedClass]  # used by sibling modules
    """Shared embedding and retrieval pipeline for stores that embed via an
    ``LLMProvider``.

    Subclasses implement ``_search`` (fetch candidates), ``_best_chunks`` and the writes, and set
    ``_llm``, ``_embed_concurrency``, ``_embed_batch_size``, ``_embed_sem``,
    ``_reranker``, ``_rerank_top_k``, ``_min_score``,
    ``_overfetch_multiplier``, ``_chunk_size``, ``_chunk_overlap`` and
    ``_chunk_strategy`` in their constructor. Reranking, the score threshold,
    grouping and the similar-document list live here only.
    """

    _llm: LLMProvider
    _embed_concurrency: int
    _embed_batch_size: int
    _embed_sem: asyncio.Semaphore
    _reranker: Reranker | None
    _rerank_top_k: int
    _min_score: float
    _overfetch_multiplier: int
    _chunk_size: int
    _chunk_overlap: int
    _chunk_strategy: str
    # Whether the grooming scan compares the documents of a tag with each other (D-66).
    ranks_tag_cohorts: bool = True

    async def _best_chunks(self, vector: list[float], document_ids: list[int]) -> list[Candidate]:
        """The best chunk of each of these documents, by exact search."""
        raise NotImplementedError

    async def _search(
        self,
        query: str | list[float],
        limit: int,
        *,
        exclude_tag_id: int | None = None,
        entity_filter: dict[str, Any] | None = None,
        exclude_doc_id: int | None = None,
    ) -> list[Candidate]:
        """Up to ``limit`` chunks nearest to ``query`` (text or vector), best first."""
        raise NotImplementedError

    def applied_filters(self, entity_filter: dict[str, Any]) -> dict[str, Any]:
        """The part of ``entity_filter`` this backend filters on."""
        return entity_filter

    async def _explain(self, text: str, candidates: list[Candidate]) -> list[Candidate]:  # noqa: ARG002 - for Qdrant
        """``candidates`` with dense and sparse score. Here ``score`` is the dense one."""
        return [replace(c, dense_score=c.score) for c in candidates]

    def _candidate_count(self, top_n: int) -> int:
        """How many chunks to fetch from the vector index before post-processing.

        Over-fetch to surface enough unique documents; a reranker gets at least
        ``rerank_top_k``.
        """
        fetch = top_n * self._overfetch_multiplier
        return max(self._rerank_top_k, fetch) if self._reranker is not None else fetch

    async def query(self, text: str, top_n: int) -> list[SearchResult]:
        """Up to ``top_n`` documents, each with its best matching passage.

        When a reranker is configured, candidates are re-scored before grouping.
        """
        candidates = await self._search(text, self._candidate_count(top_n))
        rerank_scores = await _maybe_rerank(self._reranker, text, candidates)
        return _assemble_doc_results(candidates, rerank_scores, self._min_score, top_n)

    async def query_chunks(
        self,
        text: str,
        top_n_chunks: int,
        entity_filter: dict[str, Any] | None = None,
        top_n_documents: int = 0,
        trace: SearchTrace | None = None,
    ) -> list[Candidate]:
        """The most relevant chunks, not grouped: several may share a document.

        With ``entity_filter`` the matching chunks come first; if there are fewer
        than ``top_n_chunks``, unfiltered ones fill up the rest (D-57). With a
        reranker, ``top_n_documents`` (how many the caller is after) widens the
        candidate pool (D-59).

        ``trace`` collects every candidate each search pass fetched, also those
        cut afterwards, with its per-signal scores, and the filters used unless
        the filtered pass failed (D-65). It never changes the returned chunks.
        """
        hits: list[Candidate] = []
        if entity_filter:
            try:
                hits = await self._ranked_chunks(text, top_n_chunks, top_n_documents, entity_filter, trace)
                if trace is not None:
                    trace.filters = self.applied_filters(entity_filter)
            except Exception:
                logger.warning("Filtered search failed; searching without filters", exc_info=True)
            if len(hits) >= top_n_chunks:
                return hits
        seen = {(c.document_id, c.chunk_index) for c in hits}
        rest = await self._ranked_chunks(text, top_n_chunks, top_n_documents, trace=trace)
        return (hits + [c for c in rest if (c.document_id, c.chunk_index) not in seen])[:top_n_chunks]

    async def _ranked_chunks(
        self,
        text: str,
        top_n_chunks: int,
        top_n_documents: int,
        entity_filter: dict[str, Any] | None = None,
        trace: SearchTrace | None = None,
    ) -> list[Candidate]:
        limit = top_n_chunks
        if self._reranker is not None:
            limit = max(self._candidate_count(top_n_documents), top_n_chunks)
        candidates = await self._search(text, limit, entity_filter=entity_filter)
        rerank_scores = await _maybe_rerank(self._reranker, text, candidates)
        if trace is not None:
            try:
                scored = await self._explain(text, candidates)
            except Exception:
                logger.warning("Debug view: score lookup failed; listing chunks without it", exc_info=True)
                scored = candidates
            if rerank_scores is not None:
                ranked = sorted(zip(rerank_scores, scored, strict=True), key=lambda pair: pair[0], reverse=True)
                scored = [replace(c, rerank_score=score) for score, c in ranked]
            # A store that applies none of the keys searched without a filter.
            filtered = bool(entity_filter and self.applied_filters(entity_filter))
            trace.candidates.extend(replace(c, matches_filter=filtered) for c in scored)
        return _assemble_chunk_results(candidates, rerank_scores, self._min_score)[:top_n_chunks]

    async def with_neighbours(self, hits: list[Candidate]) -> list[Candidate]:
        """The chunks of ``query_chunks`` as passages for the LLM. Only Qdrant
        adds the neighbouring text (D-60)."""
        return hits

    async def query_chunks_by_vector(self, vector: list[float], top_n_chunks: int) -> list[Candidate]:
        """Vector-input chunk query for the grooming scan — no embed, no rerank,
        no min score (scan thresholds need raw cosine-derived scores)."""
        return await self._search(vector, top_n_chunks)

    async def best_chunks_by_vector(self, vector: list[float], document_ids: list[int]) -> list[Candidate]:
        """The best chunk of each of these documents, scored like ``query_chunks_by_vector``."""
        best: list[Candidate] = []
        for start in range(0, len(document_ids), _SCORE_BATCH_DOCS):
            best += await self._best_chunks(vector, document_ids[start : start + _SCORE_BATCH_DOCS])
        return best

    async def query_similar_metadata(
        self,
        text: str,
        top_n: int,
        exclude_tag_id: int | None = None,
        exclude_doc_id: int | None = None,
        min_score: float = 0.0,
    ) -> list[SimilarDocument]:
        """The ``top_n`` documents most similar to the head of ``text``, best first.

        The first chunks are searched one by one and a document ranks by its best
        hit. With hybrid search, scores are relative to each chunk's result set;
        a ``min_score`` therefore searches by dense vector only.
        """
        chunks = _chunk(text, self._chunk_size, self._chunk_overlap, self._chunk_strategy)
        candidates: list[Candidate] = []
        for chunk in chunks[:_QUERY_HEAD_CHUNKS]:
            candidates += await self._search(
                await self._embed(chunk, is_query=True) if min_score > 0 else chunk,
                top_n * self._overfetch_multiplier,
                exclude_tag_id=exclude_tag_id,
                exclude_doc_id=exclude_doc_id,
            )
        candidates.sort(key=lambda c: c.score, reverse=True)
        return _similar_documents([c for c in candidates if c.score >= min_score], top_n)

    async def _embed(self, text: str, *, is_query: bool = False) -> list[float]:
        return await self._llm.embed(text, is_query=is_query)

    def _effective_batch_size(self) -> int:
        """Texts per API call, clamped to what the provider's model supports.

        Falls back to 1 (one call per text) when the provider doesn't expose
        ``embed_batch`` or its model can't batch (e.g. Titan reports limit 1).
        """
        limit_fn = getattr(self._llm, "embed_batch_limit", None)
        batch_fn = getattr(self._llm, "embed_batch", None)
        if limit_fn is None or batch_fn is None:
            return 1
        return max(1, min(self._embed_batch_size, limit_fn()))

    async def _embed_many(self, texts: list[str]) -> list[list[float] | None]:
        """Embed many texts, returning one vector per input (None where it failed).

        Bounds concurrent API calls with ``_embed_sem``. When the provider's model
        supports multi-text batching, texts are grouped into batches of up to
        ``_effective_batch_size()`` and each batch is one API call; otherwise each
        text is embedded individually. A failed batch/text yields None for the
        affected slots rather than aborting the whole document.
        """
        results: list[list[float] | None] = [None] * len(texts)
        batch_size = self._effective_batch_size()

        if batch_size <= 1:
            async def _one(idx: int, text: str) -> None:
                async with self._embed_sem:
                    try:
                        results[idx] = await self._embed(text)
                    except Exception:
                        logger.debug("Failed to embed text %d", idx, exc_info=True)

            await asyncio.gather(*[_one(i, t) for i, t in enumerate(texts)])
            return results

        batch_fn = cast(
            "Callable[[list[str]], Awaitable[list[list[float]]]]",
            self._llm.embed_batch,  # type: ignore[attr-defined]
        )

        async def _batch(start: int, group: list[str]) -> None:
            async with self._embed_sem:
                try:
                    vecs = await batch_fn(group)
                except Exception:
                    logger.debug("Failed to embed batch at offset %d", start, exc_info=True)
                    return
                for j, vec in enumerate(vecs):
                    results[start + j] = vec

        tasks = [
            _batch(start, texts[start:start + batch_size])
            for start in range(0, len(texts), batch_size)
        ]
        await asyncio.gather(*tasks)
        return results

    async def embed_health_check(self) -> bool:
        """Return True if the embedding provider is reachable."""
        return await self._llm.health_check()

    async def rerank_health_check(self) -> bool | None:
        """Reachability of the configured rerank endpoint.

        Returns None when there is nothing to probe — reranking is off, or the
        method runs in-process ('local') or through the chat provider ('llm'),
        which the LLM indicator already covers.
        """
        probe = getattr(getattr(self, "_reranker", None), "health_check", None)
        if probe is None:
            return None
        try:
            return await probe()
        except Exception:
            return False

    async def embed_probe(self) -> bool:
        """Attempt a real minimal embed call — same code path as production embeds."""
        try:
            await self._llm.embed("test")
            return True
        except Exception:
            return False

    @property
    def embed_concurrency(self) -> int:
        """The current embedding concurrency limit (read-only)."""
        return self._embed_concurrency
