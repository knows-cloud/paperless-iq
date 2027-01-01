"""Local ChromaDB vector store."""

from __future__ import annotations

import asyncio
import logging
import math
from typing import Any

import chromadb

from backend.protocols import LLMProvider, Reranker
from backend.vectors.base import (
    Candidate,
    _build_base_meta,  # pyright: ignore[reportPrivateUsage]  # package-internal
    _build_embed_prefix,  # pyright: ignore[reportPrivateUsage]  # package-internal
    _EmbeddingBackedStore,  # pyright: ignore[reportPrivateUsage]  # package-internal
    _meta_has_tag,  # pyright: ignore[reportPrivateUsage]  # package-internal
)
from backend.vectors.chunking import DEFAULT_CHUNK_OVERLAP, DEFAULT_CHUNK_SIZE, _chunk  # pyright: ignore[reportPrivateUsage]  # package-internal

logger = logging.getLogger(__name__)

# Date filter keys → Chroma operator on ``created_ts``.
_RANGE_OPERATORS = {"created_ts_gte": "$gte", "created_ts_lte": "$lte"}


class ChromaVectorStore(_EmbeddingBackedStore):
    """Local persistent vector store backed by ChromaDB with chunked embeddings.

    Documents are split into overlapping chunks before embedding. Each chunk
    is stored as a separate vector with metadata linking back to the parent
    document. This ensures full document content is searchable regardless of
    embedding model context limits.
    """

    # Tags keep the absolute threshold on Chroma (D-66).
    ranks_tag_cohorts = False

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
        # Any: chromadb wants its own TypedDict here.
        self._collection_config: Any = {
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

    async def upsert(self, doc_id: int, text: str, metadata: dict[str, Any]) -> None:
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
        metadatas: list[dict[str, Any]] = []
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
                ids=ids, embeddings=vectors, documents=documents, metadatas=metadatas,  # pyright: ignore[reportArgumentType]  # chromadb stubs are invariant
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

    async def set_document_payload(self, doc_id: int, fields: dict[str, Any]) -> None:
        """Merge ``fields`` into the metadata of a document's chunks; no re-embed."""
        loop = asyncio.get_running_loop()
        existing = await loop.run_in_executor(
            None, lambda: self._collection.get(where={"document_id": doc_id}, include=[])
        )
        ids = existing["ids"]
        if ids:
            await loop.run_in_executor(
                None,
                lambda: self._collection.update(
                    ids=ids, metadatas=[fields] * len(ids),  # pyright: ignore[reportArgumentType]  # chromadb stubs are invariant
                ),
            )

    async def _best_chunks(self, vector: list[float], document_ids: list[int]) -> list[Candidate]:
        """Compares with the stored embeddings: a filtered HNSW query can miss documents."""
        loop = asyncio.get_running_loop()

        def _score() -> list[Candidate]:
            got: Any = self._collection.get(
                where={"document_id": {"$in": document_ids}},  # pyright: ignore[reportArgumentType]  # list is invariant
                include=["embeddings", "documents", "metadatas"],
            )
            if not got["ids"]:
                return []
            matrix = got["embeddings"]  # one row per chunk (numpy array)
            norms = (matrix * matrix).sum(axis=1) ** 0.5 * math.hypot(*vector)
            norms[norms == 0] = 1.0
            scores = (1.0 + matrix @ vector / norms) / 2.0  # same scale as _search
            best: dict[int, int] = {}  # document → row of its best chunk
            for row, meta in enumerate(got["metadatas"]):
                doc_id = meta["document_id"]
                if doc_id not in best or scores[row] > scores[best[doc_id]]:
                    best[doc_id] = row
            return [
                Candidate.from_payload(
                    got["metadatas"][row],
                    document_id=doc_id,
                    passage=got["documents"][row],
                    score=float(scores[row]),
                )
                for doc_id, row in best.items()
            ]

        return await loop.run_in_executor(None, _score)

    async def _search(
        self,
        query: str | list[float],
        limit: int,
        *,
        exclude_tag_id: int | None = None,
        entity_filter: dict[str, Any] | None = None,
        exclude_doc_id: int | None = None,
    ) -> list[Candidate]:
        """Nearest chunks, scored ``1 - cosine_distance / 2``.

        Chroma can filter on the scalar ``correspondent``, ``document_type`` and
        ``created_ts`` fields (``created_ts_gte`` / ``created_ts_lte``; a chunk
        without a date never matches), but not on tag ids (they live in
        ``tag_ids_json``, a JSON string): the filter key ``tag_ids`` is ignored,
        and ``exclude_tag_id`` is applied after the search.
        """
        clauses: list[dict[str, Any]] = []
        if entity_filter:
            clauses = [
                {"created_ts": {_RANGE_OPERATORS[k]: v}} if k in _RANGE_OPERATORS else {k: v}
                for k, v in self.applied_filters(entity_filter).items()
            ]
        if exclude_doc_id is not None:
            clauses.append({"document_id": {"$ne": exclude_doc_id}})
        # Chroma wants exactly one condition per dict; several need ``$and``.
        where: dict[str, Any] | None = {"$and": clauses} if len(clauses) > 1 else next(iter(clauses), None)

        vector = await self._embed(query, is_query=True) if isinstance(query, str) else query
        loop = asyncio.get_running_loop()
        count = self._collection.count()
        if count == 0:
            return []

        results = await loop.run_in_executor(
            None,
            lambda: self._collection.query(
                query_embeddings=[vector],
                n_results=min(limit, count),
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

        candidates: list[Candidate] = []
        for i, chunk_id in enumerate(ids):
            meta = (metadatas[i] if i < len(metadatas) else None) or {}
            # Excluded documents (e.g. inbox tag) must not feed suggestions.
            if exclude_tag_id is not None and _meta_has_tag(meta, exclude_tag_id):
                continue
            # Resolve doc_id from metadata or the "docid_chunkidx" id format.
            doc_id = meta.get("document_id", 0)
            if not doc_id:
                try:
                    doc_id = int(chunk_id.split("_")[0])
                except ValueError:
                    doc_id = 0
            dist = distances[i] if i < len(distances) else 1.0
            candidates.append(Candidate.from_payload(
                meta,
                document_id=doc_id,  # pyright: ignore[reportArgumentType]  # stored as int
                passage=documents[i] if i < len(documents) else "",
                score=1.0 - (dist / 2.0),
            ))
        return candidates


    def applied_filters(self, entity_filter: dict[str, Any]) -> dict[str, Any]:
        scalar = ("correspondent", "document_type")
        return {k: v for k, v in entity_filter.items() if k in scalar or k in _RANGE_OPERATORS}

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
        metadatas: list[Any] = existing.get("metadatas") or []
        for i, chunk_id in enumerate(existing.get("ids", [])):
            try:
                doc_id_part = int(str(chunk_id).split("_")[0])
                doc_chunk_counts[doc_id_part] = doc_chunk_counts.get(doc_id_part, 0) + 1
                meta: Any = metadatas[i] if i < len(metadatas) else None
                if meta and "total_chunks" in meta:
                    doc_expected_chunks[doc_id_part] = int(meta["total_chunks"])
            except (ValueError, IndexError):
                pass
        return doc_chunk_counts, doc_expected_chunks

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
        metadatas: list[Any] = [p.get("metadata") or {} for p in points]
        await loop.run_in_executor(
            None,
            lambda: self._collection.upsert(
                ids=ids, embeddings=embeddings, documents=documents, metadatas=metadatas
            ),
        )
        return len(points)
