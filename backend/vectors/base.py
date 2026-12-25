"""Helpers shared by the vector store backends."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any

from backend.models import SearchResult
from backend.protocols import LLMProvider, Reranker

logger = logging.getLogger(__name__)

PAPERLESS_URL = os.getenv("PAPERLESS_URL", "http://localhost:8000")


def _deeplink(doc_id: int) -> str:
    base = PAPERLESS_URL.rstrip("/")
    return f"{base}/documents/{doc_id}/details"


def _build_embed_prefix(metadata: dict) -> str:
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
    tags = metadata.get("tags") or []
    if isinstance(tags, list) and any(tags):
        # Coerce defensively: callers should pass tag names, but a stray ID
        # (int) must not crash embedding for the whole document.
        prefix_parts.append(f"Tags: {', '.join(str(t) for t in tags if t)}")
    for cf_name, cf_value in (metadata.get("custom_fields") or {}).items():
        if cf_value is not None and str(cf_value).strip():
            prefix_parts.append(f"{cf_name}: {cf_value}")
    return "\n".join(prefix_parts) + "\n\n" if prefix_parts else ""


def _build_base_meta(doc_id: int, metadata: dict) -> dict[str, Any]:
    """Per-chunk payload fields stored by every backend (shared shape).

    ``tag_ids_json`` is the canonical, migration-safe form of the document's
    tag IDs (Chroma metadata can't hold lists). Backends that can filter on
    arrays (Qdrant) derive a list from it; it powers ``exclude_tag_id``.
    """
    return {
        "document_id": doc_id,
        "title": metadata.get("title", ""),
        "tags_json": json.dumps(metadata.get("tags", [])),
        "tag_ids_json": json.dumps([int(t) for t in (metadata.get("tag_ids") or [])]),
        "correspondent": metadata.get("correspondent") or "",
        "document_type": metadata.get("document_type") or "",
        "custom_fields_json": json.dumps(metadata.get("custom_fields") or {}),
    }


def _meta_has_tag(meta: dict, tag_id: int) -> bool:
    """True if the chunk's stored tag_ids_json contains ``tag_id``."""
    try:
        ids = json.loads(meta.get("tag_ids_json") or "[]")
    except (json.JSONDecodeError, TypeError):
        return False
    return tag_id in ids


async def _maybe_rerank(
    reranker: Reranker | None, query: str, passages: list[str]
) -> list[float] | None:
    """Per-passage rerank scores in [0,1], or None when no reranker is set."""
    if reranker is None or not passages:
        return None
    return await reranker.rerank(query, passages)


def _assemble_doc_results(
    candidates: list[dict[str, Any]],
    rerank_scores: list[float] | None,
    min_score: float,
    top_n: int,
) -> list[SearchResult]:
    """Group candidate chunks by document (best score per doc), drop those
    below min_score, sort by score desc, and return up to top_n results.

    Each candidate carries ``document_id``, ``title``, ``passage`` and a
    normalised ``score`` in [0,1]; ``rerank_scores`` (aligned to ``candidates``)
    overrides the score when present. Shared by every backend.
    """
    seen: dict[int, dict[str, Any]] = {}
    for i, c in enumerate(candidates):
        doc_id = c["document_id"]
        if not doc_id:
            continue
        score = rerank_scores[i] if rerank_scores is not None else c["score"]
        if doc_id not in seen or score > seen[doc_id]["score"]:
            seen[doc_id] = {"score": score, "passage": c["passage"], "title": c["title"]}

    results: list[SearchResult] = []
    for doc_id, info in sorted(seen.items(), key=lambda x: x[1]["score"], reverse=True):
        if info["score"] < min_score:
            continue
        results.append(SearchResult(
            document_id=doc_id,
            document_title=info["title"],
            passage=info["passage"] or "",
            score=info["score"],
            deeplink_url=_deeplink(doc_id),
        ))
    return results[:top_n]


def _assemble_chunk_results(
    candidates: list[dict[str, Any]],
    rerank_scores: list[float] | None,
    min_score: float,
) -> list[dict[str, Any]]:
    """Filter ungrouped chunk candidates by min_score; when reranked, override
    the score and re-sort by it (vector order is already distance-sorted)."""
    out: list[dict[str, Any]] = []
    for i, c in enumerate(candidates):
        score = rerank_scores[i] if rerank_scores is not None else c["score"]
        if score < min_score:
            continue
        out.append({**c, "score": score})
    if rerank_scores is not None:
        out.sort(key=lambda c: c["score"], reverse=True)
    return out


class _EmbeddingBackedStore:
    """Shared embedding plumbing for stores that embed via an ``LLMProvider``.

    Subclasses set ``_llm``, ``_embed_concurrency``, ``_embed_batch_size`` and
    ``_embed_sem`` in their constructor.
    """

    _llm: LLMProvider
    _embed_concurrency: int
    _embed_batch_size: int
    _embed_sem: asyncio.Semaphore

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

        batch_fn = self._llm.embed_batch  # type: ignore[attr-defined]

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
