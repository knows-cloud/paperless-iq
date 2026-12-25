"""Qdrant vector store."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import Any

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
)
from backend.vectors.chunking import DEFAULT_CHUNK_OVERLAP, DEFAULT_CHUNK_SIZE, _chunk

logger = logging.getLogger(__name__)

# Stable namespace for deriving Qdrant point UUIDs from "{doc_id}_{chunk_index}".
_QDRANT_POINT_NAMESPACE = uuid.UUID("6f9619ff-8b86-d011-b42d-00cf4fc964ff")


class QdrantVectorStore(_EmbeddingBackedStore):
    """Vector store backed by Qdrant with chunked embeddings.

    Mirrors ChromaVectorStore semantics (same chunking, embed prefix, payload
    shape, and SearchResult.score convention) so results are comparable across
    backends. Uses the async client (D-06: never get_event_loop()).
    """

    def __init__(
        self,
        llm_provider: LLMProvider,
        url: str = "http://qdrant:6333",
        api_key: str = "",
        collection_name: str = "paperless_iq_chunks",
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        chunk_overlap: int = DEFAULT_CHUNK_OVERLAP,
        embed_concurrency: int = 1,
        embed_batch_size: int = 1,
        chunk_strategy: str = "char",
        overfetch_multiplier: int = 5,
        min_score: float = 0.0,
        reranker: Reranker | None = None,
        rerank_top_k: int = 20,
        hnsw_ef: int = 128,
        hnsw_m: int = 16,
        quantization: str = "none",
        hybrid_search: bool = False,
        sparse_model: str = "Qdrant/bm25",
    ) -> None:
        from qdrant_client import AsyncQdrantClient

        self._llm = llm_provider
        self._chunk_size = chunk_size
        self._chunk_overlap = chunk_overlap
        self._chunk_strategy = chunk_strategy
        self._overfetch_multiplier = overfetch_multiplier
        self._min_score = min_score
        self._reranker = reranker
        self._rerank_top_k = rerank_top_k
        self._hnsw_ef = hnsw_ef
        self._hnsw_m = hnsw_m
        self._quantization = quantization
        # Hybrid = dense + sparse (BM25/SPLADE) fused with RRF. The sparse encoder
        # (fastembed) is an optional dep, loaded lazily on first use. Tests may
        # inject a fake encoder by setting ``_sparse_encoder`` before indexing.
        self._hybrid_search = hybrid_search
        self._sparse_model = sparse_model
        self._sparse_encoder: Any = None
        self._embed_sem = asyncio.Semaphore(embed_concurrency)
        self._embed_concurrency = embed_concurrency
        self._embed_batch_size = embed_batch_size
        self._collection = collection_name
        if url == ":memory:":
            self._client = AsyncQdrantClient(location=":memory:")
        else:
            self._client = AsyncQdrantClient(url=url, api_key=api_key or None)
        self._ready = False
        self._init_lock = asyncio.Lock()

    @staticmethod
    def _point_id(doc_id: int, chunk_index: int) -> str:
        return str(uuid.uuid5(_QDRANT_POINT_NAMESPACE, f"{doc_id}_{chunk_index}"))

    def _ensure_sparse_encoder(self):
        """Lazily load the fastembed sparse encoder (optional dependency)."""
        if self._sparse_encoder is None:
            try:
                from fastembed import SparseTextEmbedding
            except ImportError as exc:  # pragma: no cover - exercised via build path
                raise RuntimeError(
                    "Hybrid search needs the sparse encoder. Install it with "
                    "`pip install 'paperless-iq[qdrant-hybrid]'` (adds fastembed), "
                    "or disable qdrant_hybrid_search."
                ) from exc
            logger.info("Loading sparse encoder '%s' (first run downloads the model).", self._sparse_model)
            self._sparse_encoder = SparseTextEmbedding(self._sparse_model)
        return self._sparse_encoder

    async def _sparse_vectors(self, texts: list[str]) -> list:
        """Batch-encode texts to Qdrant SparseVectors (CPU encoder, off-loop)."""
        from qdrant_client import models

        if not texts:
            return []
        loop = asyncio.get_running_loop()

        def _encode():
            encoder = self._ensure_sparse_encoder()
            out = []
            for emb in encoder.embed(texts):
                indices = emb.indices.tolist() if hasattr(emb.indices, "tolist") else list(emb.indices)
                values = emb.values.tolist() if hasattr(emb.values, "tolist") else list(emb.values)
                out.append(models.SparseVector(indices=indices, values=values))
            return out

        return await loop.run_in_executor(None, _encode)

    async def _search_points(self, text: str, limit: int, query_filter=None):
        """Run dense (or hybrid dense+sparse RRF) retrieval, returning points."""
        from qdrant_client import models

        dense = await self._embed(text, is_query=True)
        if self._hybrid_search:
            sparse = (await self._sparse_vectors([text]))[0]
            res = await self._client.query_points(
                collection_name=self._collection,
                prefetch=[
                    models.Prefetch(query=dense, using="dense", limit=limit, filter=query_filter),
                    models.Prefetch(query=sparse, using="sparse", limit=limit, filter=query_filter),
                ],
                query=models.FusionQuery(fusion=models.Fusion.RRF),
                limit=limit,
                with_payload=True,
            )
        else:
            res = await self._client.query_points(
                collection_name=self._collection,
                query=dense,
                limit=limit,
                query_filter=query_filter,
                with_payload=True,
            )
        return res.points

    def _quantization_config(self):
        from qdrant_client import models

        if self._quantization == "scalar":
            return models.ScalarQuantization(
                scalar=models.ScalarQuantizationConfig(type=models.ScalarType.INT8, always_ram=True)
            )
        if self._quantization == "binary":
            return models.BinaryQuantization(
                binary=models.BinaryQuantizationConfig(always_ram=True)
            )
        return None

    async def _collection_present(self) -> bool:
        """True if the collection exists (cached once seen)."""
        if self._ready:
            return True
        try:
            exists = await self._client.collection_exists(self._collection)
        except Exception:
            return False
        self._ready = exists
        return exists

    async def _ensure_collection(self, dim: int) -> None:
        """Create the collection (with HNSW + quantization config) on first use."""
        from qdrant_client import models

        async with self._init_lock:
            if self._ready:
                return
            if not await self._client.collection_exists(self._collection):
                dense_params = models.VectorParams(
                    size=dim,
                    distance=models.Distance.COSINE,
                    hnsw_config=models.HnswConfigDiff(m=self._hnsw_m, ef_construct=self._hnsw_ef),
                    quantization_config=self._quantization_config(),
                )
                if self._hybrid_search:
                    # Named dense + sparse vectors for RRF fusion. Toggling hybrid
                    # changes the schema, so it requires a reindex (documented).
                    await self._client.create_collection(
                        collection_name=self._collection,
                        vectors_config={"dense": dense_params},
                        sparse_vectors_config={
                            "sparse": models.SparseVectorParams(modifier=models.Modifier.IDF)
                        },
                    )
                else:
                    await self._client.create_collection(
                        collection_name=self._collection,
                        vectors_config=dense_params,
                    )
                # Payload indexes speed up filtering (server only; no-op locally).
                for field, schema in (
                    ("document_id", models.PayloadSchemaType.INTEGER),
                    ("document_type", models.PayloadSchemaType.KEYWORD),
                    ("correspondent", models.PayloadSchemaType.KEYWORD),
                    ("tag_ids", models.PayloadSchemaType.INTEGER),
                ):
                    try:
                        await self._client.create_payload_index(
                            self._collection, field_name=field, field_schema=schema
                        )
                    except Exception:
                        logger.debug("Qdrant payload index on %s skipped.", field, exc_info=True)
            self._ready = True

    def _doc_filter(self, doc_id: int):
        from qdrant_client import models

        return models.Filter(
            must=[models.FieldCondition(key="document_id", match=models.MatchValue(value=doc_id))]
        )

    async def upsert(self, doc_id: int, text: str, metadata: dict) -> None:
        """Chunk, embed in parallel under the semaphore, and bulk-upsert points."""
        from qdrant_client import models

        chunks = _chunk(text, self._chunk_size, self._chunk_overlap, self._chunk_strategy)
        if not chunks:
            await self.delete(doc_id)
            return

        embed_prefix = _build_embed_prefix(metadata)
        base_meta = _build_base_meta(doc_id, metadata)
        total = len(chunks)

        embeddings = await self._embed_many([embed_prefix + chunk for chunk in chunks])
        ok = [
            (i, emb, chunk)
            for i, (chunk, emb) in enumerate(zip(chunks, embeddings))
            if emb is not None
        ]

        # tag_ids as a real list enables a server-side must_not filter for
        # exclude_tag_id (Qdrant-specific; derived from the canonical
        # tag_ids_json so it stays consistent and migration-safe).
        tag_ids = json.loads(base_meta.get("tag_ids_json") or "[]")

        # Sparse vectors for hybrid search — encode the same prefixed text as the
        # dense embedding so keyword matches include title/correspondent terms.
        sparse_by_idx: dict[int, Any] = {}
        if self._hybrid_search and ok:
            sparse_list = await self._sparse_vectors([embed_prefix + chunk for _, _, chunk in ok])
            sparse_by_idx = {i: sv for (i, _, _), sv in zip(ok, sparse_list)}

        points: list[Any] = []
        dim: int | None = None
        for i, emb, chunk in ok:
            dim = dim or len(emb)
            payload = {
                **base_meta,
                "tag_ids": tag_ids,
                "chunk_index": i,
                "total_chunks": total,
                "passage": chunk,
                "chunk_id": f"{doc_id}_{i}",
            }
            vector: Any = {"dense": emb, "sparse": sparse_by_idx[i]} if self._hybrid_search else emb
            points.append(models.PointStruct(id=self._point_id(doc_id, i), vector=vector, payload=payload))

        if not points or dim is None:
            raise RuntimeError(f"All {total} chunk embeddings failed for document {doc_id}")

        await self._ensure_collection(dim)
        await self.delete(doc_id)  # replace any existing chunks for this document
        await self._client.upsert(collection_name=self._collection, points=points)
        logger.info("Upserted %d/%d chunks for document %d.", len(points), total, doc_id)

    async def delete(self, doc_id: int) -> None:
        """Remove all points for a document."""
        if not await self._collection_present():
            return
        try:
            await self._client.delete(
                collection_name=self._collection, points_selector=self._doc_filter(doc_id)
            )
        except Exception:
            logger.debug("Qdrant delete failed for doc %d", doc_id, exc_info=True)

    def _candidate_count(self, top_n: int) -> int:
        if self._reranker is not None:
            return max(self._rerank_top_k, top_n)
        return top_n * self._overfetch_multiplier

    @staticmethod
    def _norm_score(similarity: float) -> float:
        """Qdrant returns cosine similarity in [-1,1]; map to the same [0,1]
        SearchResult.score convention Chroma uses ((cos+1)/2)."""
        return max(0.0, min(1.0, (similarity + 1.0) / 2.0))

    def _point_scores(self, points) -> list[float]:
        """Normalised [0,1] score per point. Dense: (cos+1)/2. Hybrid: RRF fused
        scores aren't similarities, so min-max normalise them across the result
        set (best→1.0); ordering is preserved either way."""
        if not self._hybrid_search:
            return [self._norm_score(p.score) for p in points]
        raw = [p.score for p in points]
        if not raw:
            return []
        lo, hi = min(raw), max(raw)
        if hi - lo < 1e-9:
            return [1.0 for _ in raw]
        return [(s - lo) / (hi - lo) for s in raw]

    async def query(self, text: str, top_n: int) -> list[SearchResult]:
        if not await self._collection_present():
            return []
        points = await self._search_points(text, self._candidate_count(top_n))
        scores = self._point_scores(points)
        candidates: list[dict[str, Any]] = []
        for p, sc in zip(points, scores):
            payload = p.payload or {}
            candidates.append({
                "document_id": payload.get("document_id", 0),
                "title": payload.get("title", ""),
                "passage": payload.get("passage", ""),
                "score": sc,
            })
        rerank_scores = await _maybe_rerank(
            self._reranker, text, [c["passage"] for c in candidates]
        )
        return _assemble_doc_results(candidates, rerank_scores, self._min_score, top_n)

    async def query_chunks(self, text: str, top_n_chunks: int) -> list[dict[str, Any]]:
        if not await self._collection_present():
            return []
        points = await self._search_points(text, top_n_chunks)
        scores = self._point_scores(points)
        candidates: list[dict[str, Any]] = []
        for p, sc in zip(points, scores):
            payload = p.payload or {}
            doc_id = payload.get("document_id", 0)
            candidates.append({
                "document_id": doc_id,
                "title": payload.get("title", ""),
                "passage": payload.get("passage", ""),
                "score": sc,
                "deeplink_url": _deeplink(doc_id),
                "chunk_index": payload.get("chunk_index", 0),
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

        Always queries the dense vector even when hybrid search is enabled:
        RRF-fused scores are not similarities and would not be comparable to
        the scan thresholds. ``tag_id`` filters work here (``tag_ids`` is a
        real integer array in the payload).
        """
        if not await self._collection_present():
            return []
        from qdrant_client import models

        query_filter = None
        if entity_filter:
            conditions = []
            if "tag_id" in entity_filter:
                conditions.append(models.FieldCondition(
                    key="tag_ids", match=models.MatchValue(value=int(entity_filter["tag_id"]))
                ))
            for key in ("correspondent", "document_type"):
                if key in entity_filter:
                    conditions.append(models.FieldCondition(
                        key=key, match=models.MatchValue(value=entity_filter[key])
                    ))
            if conditions:
                query_filter = models.Filter(must=conditions)

        kwargs: dict[str, Any] = {
            "collection_name": self._collection,
            "query": vector,
            "limit": top_n_chunks,
            "query_filter": query_filter,
            "with_payload": True,
        }
        if self._hybrid_search:
            kwargs["using"] = "dense"
        res = await self._client.query_points(**kwargs)

        out: list[dict[str, Any]] = []
        for p in res.points:
            payload = p.payload or {}
            out.append({
                "document_id": payload.get("document_id", 0),
                "title": payload.get("title", ""),
                "passage": payload.get("passage", ""),
                "score": self._norm_score(p.score),
                "tags_json": payload.get("tags_json", "[]"),
                "tag_ids_json": payload.get("tag_ids_json", "[]"),
                "correspondent": payload.get("correspondent", ""),
                "document_type": payload.get("document_type", ""),
            })
        return out

    async def query_similar_metadata(
        self,
        text: str,
        top_n: int,
        exclude_tag_id: int | None = None,
    ) -> dict[str, set[str]]:
        empty = {
            "tags": set(),
            "correspondents": set(),
            "document_types": set(),
            "custom_fields": {},
        }
        if not await self._collection_present():
            return empty
        from qdrant_client import models

        # Exclude documents carrying the given tag (e.g. the inbox tag) server-side
        # so suggestions don't come from un-reviewed documents.
        query_filter = None
        if exclude_tag_id is not None:
            query_filter = models.Filter(
                must_not=[
                    models.FieldCondition(
                        key="tag_ids", match=models.MatchValue(value=exclude_tag_id)
                    )
                ]
            )
        points = await self._search_points(
            text, top_n * self._overfetch_multiplier, query_filter=query_filter
        )

        all_tags: set[str] = set()
        all_correspondents: set[str] = set()
        all_document_types: set[str] = set()
        all_custom_fields: dict[str, set[str]] = {}
        seen_doc_ids: set[int] = set()

        for p in points:
            payload = p.payload or {}
            doc_id = payload.get("document_id", 0)
            if doc_id in seen_doc_ids:
                continue
            seen_doc_ids.add(doc_id)
            if len(seen_doc_ids) > top_n:
                break
            try:
                tag_list = json.loads(payload.get("tags_json") or "[]")
            except (json.JSONDecodeError, TypeError):
                tag_list = []
            for t in tag_list:
                if t:
                    all_tags.add(t)
            corr = payload.get("correspondent", "")
            if corr:
                all_correspondents.add(corr)
            dt = payload.get("document_type", "")
            if dt:
                all_document_types.add(dt)
            try:
                cf_dict = json.loads(payload.get("custom_fields_json") or "{}")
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

    async def get_collection_dim(self) -> int | None:
        """Return the dense-vector dimension stored in the Qdrant collection, or None."""
        try:
            if not await self._client.collection_exists(self._collection):
                return None
            info = await self._client.get_collection(self._collection)
            vecs = info.config.params.vectors
            if self._hybrid_search and isinstance(vecs, dict):
                dense = vecs.get("dense")
                return dense.size if dense is not None else None
            return getattr(vecs, "size", None)
        except Exception:
            logger.debug("get_collection_dim failed", exc_info=True)
            return None

    async def count(self) -> int:
        if not await self._collection_present():
            return 0
        result = await self._client.count(collection_name=self._collection)
        return result.count

    async def get_indexed_chunk_counts(self) -> tuple[dict[int, int], dict[int, int]]:
        doc_chunk_counts: dict[int, int] = {}
        doc_expected_chunks: dict[int, int] = {}
        if not await self._collection_present():
            return doc_chunk_counts, doc_expected_chunks
        offset = None
        while True:
            points, offset = await self._client.scroll(
                collection_name=self._collection,
                limit=256,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
            for p in points:
                payload = p.payload or {}
                doc_id = payload.get("document_id")
                if not isinstance(doc_id, int):
                    continue
                doc_chunk_counts[doc_id] = doc_chunk_counts.get(doc_id, 0) + 1
                if "total_chunks" in payload:
                    doc_expected_chunks[doc_id] = int(payload["total_chunks"])
            if offset is None:
                break
        return doc_chunk_counts, doc_expected_chunks

    async def reindex_all(self, documents: list[dict[str, Any]]) -> None:
        await self.reset()
        for doc in documents:
            await self.upsert(doc["doc_id"], doc["text"], doc.get("metadata", {}))

    async def reset(self) -> None:
        """Delete the collection; it is recreated lazily on the next upsert."""
        try:
            if await self._client.collection_exists(self._collection):
                await self._client.delete_collection(self._collection)
        except Exception:
            logger.debug("Qdrant reset: delete_collection failed.", exc_info=True)
        self._ready = False
        logger.info("Qdrant collection '%s' reset (all vectors cleared).", self._collection)

    async def dump_points(self) -> list[dict[str, Any]]:
        """Export all points (id, vector, document, metadata) for migration.

        ``id`` is the logical chunk id ("docid_chunkidx") so the destination can
        derive the same uuid5 point id; ``passage``/``chunk_id`` are split back
        out of the payload into the common shape Chroma uses.
        """
        if not await self._collection_present():
            return []
        points: list[dict[str, Any]] = []
        offset = None
        while True:
            records, offset = await self._client.scroll(
                collection_name=self._collection,
                limit=256,
                offset=offset,
                with_payload=True,
                with_vectors=True,
            )
            for r in records:
                if r.vector is None:
                    continue
                # Named-vector (hybrid) collections return a dict; migrate only
                # the dense vector (sparse is re-encoded from the passage on load).
                vec = r.vector["dense"] if isinstance(r.vector, dict) else r.vector
                payload = dict(r.payload or {})
                logical_id = payload.pop("chunk_id", None) or str(r.id)
                document = payload.pop("passage", "")
                # tag_ids is a Qdrant-only list (Chroma can't store lists);
                # tag_ids_json in the payload is the migration-safe form.
                payload.pop("tag_ids", None)
                points.append({
                    "id": logical_id,
                    "vector": [float(x) for x in vec],
                    "document": document,
                    "metadata": payload,
                })
            if offset is None:
                break
        return points

    async def load_points(self, points: list[dict[str, Any]]) -> int:
        """Bulk-insert points from dump_points() preserving ids/vectors/payload."""
        from qdrant_client import models

        if not points:
            return 0
        await self._ensure_collection(len(points[0]["vector"]))

        # For a hybrid destination, rebuild sparse vectors from the passages
        # (dump only carries dense). Batch-encode once.
        sparse_vecs: list[Any] = []
        if self._hybrid_search:
            sparse_vecs = await self._sparse_vectors([p.get("document", "") for p in points])

        structs = []
        for idx, p in enumerate(points):
            meta = dict(p.get("metadata") or {})
            # Re-derive the Qdrant-only tag_ids list from the canonical json so
            # exclude_tag_id filtering keeps working after a migration.
            try:
                tag_ids = json.loads(meta.get("tag_ids_json") or "[]")
            except (json.JSONDecodeError, TypeError):
                tag_ids = []
            payload = {
                **meta, "tag_ids": tag_ids,
                "passage": p.get("document", ""), "chunk_id": p["id"],
            }
            vector: Any = (
                {"dense": p["vector"], "sparse": sparse_vecs[idx]}
                if self._hybrid_search else p["vector"]
            )
            structs.append(models.PointStruct(
                id=str(uuid.uuid5(_QDRANT_POINT_NAMESPACE, p["id"])),
                vector=vector,
                payload=payload,
            ))
        await self._client.upsert(collection_name=self._collection, points=structs)
        return len(structs)
