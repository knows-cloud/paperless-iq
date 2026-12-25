"""Local ChromaDB vector store."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import chromadb

from backend.models import SearchResult
from backend.protocols import LLMProvider, Reranker
from backend.vectors.base import (
    _assemble_chunk_results,
    _assemble_doc_results,
    _build_base_meta,
    _build_embed_prefix,
    _deeplink,
    _EmbeddingBackedStore,
    _maybe_rerank,
    _meta_has_tag,
)
from backend.vectors.chunking import DEFAULT_CHUNK_OVERLAP, DEFAULT_CHUNK_SIZE, _chunk

logger = logging.getLogger(__name__)


class ChromaVectorStore(_EmbeddingBackedStore):
    """Local persistent vector store backed by ChromaDB with chunked embeddings.

    Documents are split into overlapping chunks before embedding. Each chunk
    is stored as a separate vector with metadata linking back to the parent
    document. This ensures full document content is searchable regardless of
    embedding model context limits.
    """

    def __init__(
        self,
        llm_provider: LLMProvider,
        persist_directory: str = "/data/chroma",
        collection_name: str = "paperless_iq_chunks",
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        chunk_overlap: int = DEFAULT_CHUNK_OVERLAP,
        embed_concurrency: int = 1,
        embed_batch_size: int = 1,
        chunk_strategy: str = "char",
        overfetch_multiplier: int = 5,
        min_score: float = 0.0,
        hnsw_search_ef: int = 100,
        hnsw_m: int = 16,
        hnsw_construction_ef: int = 100,
        reranker: Reranker | None = None,
        rerank_top_k: int = 20,
    ) -> None:
        self._llm = llm_provider
        self._chunk_size = chunk_size
        self._chunk_overlap = chunk_overlap
        self._chunk_strategy = chunk_strategy
        self._overfetch_multiplier = overfetch_multiplier
        self._min_score = min_score
        self._reranker = reranker
        self._rerank_top_k = rerank_top_k
        # HNSW index configuration. ef_search is query-time; max_neighbors (M)
        # and ef_construction are build-time — they only take effect on a fresh
        # collection, so changing them requires reset()/reindex.
        self._collection_config = {
            "hnsw": {
                "space": "cosine",
                "ef_search": hnsw_search_ef,
                "max_neighbors": hnsw_m,
                "ef_construction": hnsw_construction_ef,
            }
        }
        self._embed_sem = asyncio.Semaphore(embed_concurrency)
        self._embed_concurrency = embed_concurrency
        self._embed_batch_size = embed_batch_size
        self._client = chromadb.PersistentClient(path=persist_directory)
        self._collection = self._client.get_or_create_collection(
            name=collection_name,
            configuration=self._collection_config,
        )

    async def upsert(self, doc_id: int, text: str, metadata: dict) -> None:
        """Split document into chunks, embed all in parallel, and store with metadata."""
        # First delete any existing chunks for this document
        await self.delete(doc_id)

        chunks = _chunk(text, self._chunk_size, self._chunk_overlap, self._chunk_strategy)
        if not chunks:
            return

        # Prefix captures WHO/WHAT the document is (title, type, correspondent,
        # tags, custom fields) so a salary-slip chunk that merely mentions
        # "Lebensversicherung" doesn't outrank an actual life-insurance document.
        embed_prefix = _build_embed_prefix(metadata)
        base_meta = _build_base_meta(doc_id, metadata)
        total = len(chunks)
        loop = asyncio.get_running_loop()

        embeddings = await self._embed_many([embed_prefix + chunk for chunk in chunks])

        ids: list[str] = []
        vectors: list[list[float]] = []
        documents: list[str] = []
        metadatas: list[dict] = []
        for i, (chunk, emb) in enumerate(zip(chunks, embeddings)):
            if emb is None:
                continue
            ids.append(f"{doc_id}_{i}")
            vectors.append(emb)
            documents.append(chunk)
            metadatas.append({**base_meta, "chunk_index": i, "total_chunks": total})

        if not ids:
            raise RuntimeError(f"All {total} chunk embeddings failed for document {doc_id}")

        await loop.run_in_executor(
            None,
            lambda: self._collection.upsert(
                ids=ids, embeddings=vectors, documents=documents, metadatas=metadatas,
            ),
        )
        logger.info("Upserted %d/%d chunks for document %d.", len(ids), total, doc_id)

    async def delete(self, doc_id: int) -> None:
        """Remove all chunks for a document."""
        loop = asyncio.get_running_loop()
        try:
            existing = await loop.run_in_executor(
                None,
                lambda: self._collection.get(
                    where={"document_id": doc_id}, include=[]
                ),
            )
            if existing["ids"]:
                await loop.run_in_executor(
                    None,
                    lambda: self._collection.delete(ids=existing["ids"]),
                )
        except Exception:
            # Fallback: try deleting by ID pattern (for old single-embedding format)
            try:
                await loop.run_in_executor(
                    None,
                    lambda: self._collection.delete(ids=[str(doc_id)]),
                )
            except Exception:
                pass

    def _candidate_count(self, top_n: int) -> int:
        """How many chunks to fetch from the vector index before post-processing.

        With a reranker, pull the top rerank_top_k candidates; otherwise
        over-fetch to surface enough unique documents.
        """
        if self._reranker is not None:
            return max(self._rerank_top_k, top_n)
        return top_n * self._overfetch_multiplier

    async def query(self, text: str, top_n: int) -> list[SearchResult]:
        """Find the most relevant document chunks and group by document.

        Returns up to top_n documents, each with the best matching passage.
        When a reranker is configured, candidates are re-scored before grouping.
        """
        embedding = await self._embed(text, is_query=True)
        loop = asyncio.get_running_loop()
        count = self._collection.count()
        if count == 0:
            return []

        n_chunks = min(self._candidate_count(top_n), count)
        results = await loop.run_in_executor(
            None,
            lambda: self._collection.query(
                query_embeddings=[embedding],
                n_results=n_chunks,
                include=["documents", "metadatas", "distances"],
            ),
        )

        if not results["ids"] or not results["ids"][0]:
            return []

        ids = results["ids"][0]
        documents = results["documents"][0] if results["documents"] else []
        metadatas = results["metadatas"][0] if results["metadatas"] else []
        distances = results["distances"][0] if results["distances"] else []

        # Build candidates with a normalised score (1 - dist/2 ∈ [0,1]),
        # resolving doc_id from metadata or the "docid_chunkidx" id format.
        candidates: list[dict[str, Any]] = []
        for i, chunk_id in enumerate(ids):
            meta = metadatas[i] if i < len(metadatas) else {}
            doc_id = meta.get("document_id", 0)
            if not doc_id:
                try:
                    doc_id = int(chunk_id.split("_")[0])
                except (ValueError, IndexError):
                    continue
            dist = distances[i] if i < len(distances) else 1.0
            candidates.append({
                "document_id": doc_id,
                "title": meta.get("title", ""),
                "passage": documents[i] if i < len(documents) else "",
                "score": 1.0 - (dist / 2.0),
            })

        rerank_scores = await _maybe_rerank(
            self._reranker, text, [c["passage"] for c in candidates]
        )
        return _assemble_doc_results(candidates, rerank_scores, self._min_score, top_n)

    async def query_similar_metadata(
        self,
        text: str,
        top_n: int,
        exclude_tag_id: int | None = None,
    ) -> dict[str, set[str]]:
        """Query similar document chunks and return parent document metadata.

        Groups chunks by document and collects entity names from the top-N
        unique documents.
        """
        embedding = await self._embed(text, is_query=True)
        loop = asyncio.get_running_loop()
        count = self._collection.count()
        if count == 0:
            return {"tags": set(), "correspondents": set(), "document_types": set()}

        n_chunks = min(top_n * self._overfetch_multiplier, count)
        results = await loop.run_in_executor(
            None,
            lambda: self._collection.query(
                query_embeddings=[embedding],
                n_results=n_chunks,
                include=["metadatas"],
            ),
        )

        all_tags: set[str] = set()
        all_correspondents: set[str] = set()
        all_document_types: set[str] = set()
        all_custom_fields: dict[str, set[str]] = {}
        seen_doc_ids: set[int] = set()

        if results["metadatas"] and results["metadatas"][0]:
            for meta in results["metadatas"][0]:
                doc_id = meta.get("document_id", 0)
                if doc_id in seen_doc_ids:
                    continue
                # Skip documents carrying the excluded tag (e.g. the inbox tag)
                # so suggestions don't come from un-reviewed documents.
                if exclude_tag_id is not None and _meta_has_tag(meta, exclude_tag_id):
                    continue
                seen_doc_ids.add(doc_id)
                if len(seen_doc_ids) > top_n:
                    break

                tags_json = meta.get("tags_json", "[]")
                try:
                    tag_list = json.loads(tags_json) if isinstance(tags_json, str) else tags_json
                except (json.JSONDecodeError, TypeError):
                    tag_list = []
                for t in tag_list:
                    if t:
                        all_tags.add(t)
                corr = meta.get("correspondent", "")
                if corr:
                    all_correspondents.add(corr)
                dt = meta.get("document_type", "")
                if dt:
                    all_document_types.add(dt)
                try:
                    cf_dict = json.loads(meta.get("custom_fields_json") or "{}")
                except (json.JSONDecodeError, TypeError):
                    cf_dict = {}
                for cf_name, cf_value in cf_dict.items():
                    if cf_value is not None and str(cf_value).strip():
                        all_custom_fields.setdefault(cf_name, set()).add(str(cf_value))

        return {
            "tags": all_tags,
            "correspondents": all_correspondents,
            "document_types": all_document_types,
            "custom_fields": all_custom_fields,
        }

    async def count(self) -> int:
        """Return the number of chunks in the store."""
        return self._collection.count()

    async def get_indexed_chunk_counts(self) -> tuple[dict[int, int], dict[int, int]]:
        """Enumerate stored chunks and return per-document counts.

        Returns ``(per_doc_chunk_count, per_doc_expected_total)`` where the
        expected total comes from each chunk's ``total_chunks`` metadata. Used
        to detect partially-indexed documents that need re-embedding.
        """
        loop = asyncio.get_running_loop()
        existing = await loop.run_in_executor(
            None,
            lambda: self._collection.get(include=["metadatas"]),
        )
        doc_chunk_counts: dict[int, int] = {}
        doc_expected_chunks: dict[int, int] = {}
        metadatas = existing.get("metadatas") or []
        for i, chunk_id in enumerate(existing.get("ids", [])):
            try:
                doc_id_part = int(str(chunk_id).split("_")[0])
                doc_chunk_counts[doc_id_part] = doc_chunk_counts.get(doc_id_part, 0) + 1
                meta = metadatas[i] if i < len(metadatas) else {}
                if meta and "total_chunks" in meta:
                    doc_expected_chunks[doc_id_part] = int(meta["total_chunks"])
            except (ValueError, IndexError):
                pass
        return doc_chunk_counts, doc_expected_chunks

    async def query_chunks(self, text: str, top_n_chunks: int) -> list[dict[str, Any]]:
        """Return the top-N most relevant chunks (not grouped by document).

        Each result includes document_id, title, passage, score, and deeplink.
        Multiple chunks from the same document may appear.
        """
        embedding = await self._embed(text, is_query=True)
        loop = asyncio.get_running_loop()
        count = self._collection.count()
        if count == 0:
            return []

        results = await loop.run_in_executor(
            None,
            lambda: self._collection.query(
                query_embeddings=[embedding],
                n_results=min(top_n_chunks, count),
                include=["documents", "metadatas", "distances"],
            ),
        )

        if not results["ids"] or not results["ids"][0]:
            return []

        ids = results["ids"][0]
        documents = results["documents"][0] if results["documents"] else []
        metadatas = results["metadatas"][0] if results["metadatas"] else []
        distances = results["distances"][0] if results["distances"] else []

        candidates: list[dict[str, Any]] = []
        for i, chunk_id in enumerate(ids):
            meta = metadatas[i] if i < len(metadatas) else {}
            doc_id = meta.get("document_id", 0)
            dist = distances[i] if i < len(distances) else 1.0
            candidates.append({
                "document_id": doc_id,
                "title": meta.get("title", ""),
                "passage": documents[i] if i < len(documents) else "",
                "score": 1.0 - (dist / 2.0),
                "deeplink_url": _deeplink(doc_id),
                "chunk_index": meta.get("chunk_index", 0),
            })

        rerank_scores = await _maybe_rerank(
            self._reranker, text, [c["passage"] for c in candidates]
        )
        return _assemble_chunk_results(candidates, rerank_scores, self._min_score)

    async def query_chunks_by_vector(
        self,
        vector: list[float],
        top_n_chunks: int,
        entity_filter: dict | None = None,
    ) -> list[dict[str, Any]]:
        """Vector-input chunk query for the grooming scan — no embed, no rerank
        (scan thresholds need raw cosine-derived scores).

        Chroma can filter on the scalar ``correspondent`` / ``document_type``
        fields but not on tag ids (they live in ``tag_ids_json``, a JSON
        string) — a ``tag_id`` filter raises NotImplementedError so the caller
        falls back to absolute-threshold rules.
        """
        where: dict[str, Any] | None = None
        if entity_filter:
            if "tag_id" in entity_filter:
                raise NotImplementedError("Chroma cannot filter chunks by tag id")
            where = {
                k: v for k, v in entity_filter.items()
                if k in ("correspondent", "document_type")
            } or None

        loop = asyncio.get_running_loop()
        count = self._collection.count()
        if count == 0:
            return []

        results = await loop.run_in_executor(
            None,
            lambda: self._collection.query(
                query_embeddings=[vector],
                n_results=min(top_n_chunks, count),
                where=where,
                include=["documents", "metadatas", "distances"],
            ),
        )
        if not results["ids"] or not results["ids"][0]:
            return []

        ids = results["ids"][0]
        documents = results["documents"][0] if results["documents"] else []
        metadatas = results["metadatas"][0] if results["metadatas"] else []
        distances = results["distances"][0] if results["distances"] else []

        out: list[dict[str, Any]] = []
        for i in range(len(ids)):
            meta = metadatas[i] if i < len(metadatas) else {}
            dist = distances[i] if i < len(distances) else 1.0
            out.append({
                "document_id": meta.get("document_id", 0),
                "title": meta.get("title", ""),
                "passage": documents[i] if i < len(documents) else "",
                "score": 1.0 - (dist / 2.0),
                "tags_json": meta.get("tags_json", "[]"),
                "tag_ids_json": meta.get("tag_ids_json", "[]"),
                "correspondent": meta.get("correspondent", ""),
                "document_type": meta.get("document_type", ""),
            })
        return out

    async def reindex_all(self, documents: list[dict[str, Any]]) -> None:
        """Re-index all documents with chunking. Clears existing data first."""
        await self.reset()
        for doc in documents:
            await self.upsert(doc["doc_id"], doc["text"], doc.get("metadata", {}))

    async def reset(self) -> None:
        """Delete and recreate the ChromaDB collection (wipes all vectors).

        Call this before switching embedding models or to recover from a
        dimension-mismatch error.  All documents will need to be re-indexed.
        """
        loop = asyncio.get_running_loop()
        collection_name = self._collection.name
        await loop.run_in_executor(
            None,
            lambda: self._client.delete_collection(collection_name),
        )
        self._collection = await loop.run_in_executor(
            None,
            lambda: self._client.get_or_create_collection(
                name=collection_name,
                configuration=self._collection_config,
            ),
        )
        logger.info("Vector store collection '%s' reset (all vectors cleared).", collection_name)

    async def dump_points(self) -> list[dict[str, Any]]:
        """Export all stored points (id, vector, document, metadata) for
        backend-agnostic migration. No re-embedding."""
        loop = asyncio.get_running_loop()
        data = await loop.run_in_executor(
            None,
            lambda: self._collection.get(include=["embeddings", "documents", "metadatas"]),
        )
        ids = data.get("ids", []) or []
        embeddings = data.get("embeddings")
        embeddings = embeddings if embeddings is not None else []
        documents = data.get("documents") or []
        metadatas = data.get("metadatas") or []
        points: list[dict[str, Any]] = []
        for i, pid in enumerate(ids):
            if i >= len(embeddings) or embeddings[i] is None:
                continue
            points.append({
                "id": str(pid),
                "vector": [float(x) for x in embeddings[i]],
                "document": documents[i] if i < len(documents) else "",
                "metadata": dict(metadatas[i]) if i < len(metadatas) and metadatas[i] else {},
            })
        return points

    async def load_points(self, points: list[dict[str, Any]]) -> int:
        """Bulk-insert points from dump_points() preserving ids/vectors/metadata."""
        if not points:
            return 0
        loop = asyncio.get_running_loop()
        ids = [p["id"] for p in points]
        embeddings = [p["vector"] for p in points]
        documents = [p.get("document", "") for p in points]
        metadatas = [p.get("metadata") or {} for p in points]
        await loop.run_in_executor(
            None,
            lambda: self._collection.upsert(
                ids=ids, embeddings=embeddings, documents=documents, metadatas=metadatas
            ),
        )
        return len(points)
