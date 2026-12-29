"""Qdrant vector store."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from backend.protocols import LLMProvider, Reranker
from backend.vectors.base import (
    Candidate,
    _build_base_meta,  # pyright: ignore[reportPrivateUsage]  # package-internal
    _build_embed_prefix,  # pyright: ignore[reportPrivateUsage]  # package-internal
    _EmbeddingBackedStore,  # pyright: ignore[reportPrivateUsage]  # package-internal
)
from backend.vectors.chunking import DEFAULT_CHUNK_OVERLAP, DEFAULT_CHUNK_SIZE, _chunk  # pyright: ignore[reportPrivateUsage]  # package-internal
from backend.vectors.neighbours import merge_passages, neighbour_keys
from backend.vectors.qdrant_scores import scores_of

if TYPE_CHECKING:
    from qdrant_client import models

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
        sparse_language: str = "english",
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
        self._sparse_language = sparse_language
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

    def _ensure_sparse_encoder(self) -> Any:
        """Lazily load the fastembed sparse encoder (optional dependency)."""
        if self._sparse_encoder is None:
            try:
                from fastembed import SparseTextEmbedding  # pyright: ignore[reportMissingImports, reportUnknownVariableType]  # optional extra qdrant-hybrid
            except ImportError as exc:  # pragma: no cover - exercised via build path
                raise RuntimeError(
                    "Hybrid search needs the sparse encoder. Install it with "
                    "`pip install 'paperless-iq[qdrant-hybrid]'` (adds fastembed), "
                    "or disable qdrant_hybrid_search."
                ) from exc
            logger.info(
                "Loading sparse encoder '%s' for %s (first run downloads the model).",
                self._sparse_model, self._sparse_language,
            )
            self._sparse_encoder = SparseTextEmbedding(self._sparse_model, language=self._sparse_language)
        return self._sparse_encoder  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]  # optional extra

    async def _sparse_vectors(self, texts: list[str]) -> list[Any]:
        """Batch-encode texts to Qdrant SparseVectors (CPU encoder, off-loop)."""
        from qdrant_client import models

        if not texts:
            return []
        loop = asyncio.get_running_loop()

        def _encode() -> list[Any]:
            encoder = self._ensure_sparse_encoder()
            out: list[Any] = []
            for emb in encoder.embed(texts):
                indices = emb.indices.tolist() if hasattr(emb.indices, "tolist") else list(emb.indices)
                values = emb.values.tolist() if hasattr(emb.values, "tolist") else list(emb.values)
                out.append(models.SparseVector(indices=indices, values=values))
            return out

        return await loop.run_in_executor(None, _encode)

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
                    ("created_ts", models.PayloadSchemaType.INTEGER),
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

    async def upsert(self, doc_id: int, text: str, metadata: dict[str, Any]) -> None:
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

    async def set_document_payload(self, doc_id: int, fields: dict[str, Any]) -> None:
        """Merge ``fields`` into the payload of a document's points; no re-embed."""
        if await self._collection_present():
            await self._client.set_payload(
                collection_name=self._collection,
                payload=fields,
                points=self._doc_filter(doc_id),
            )

    @staticmethod
    def _norm_score(similarity: float) -> float:
        """Map cosine similarity [-1,1] to the [0,1] score Chroma uses, (cos+1)/2."""
        return max(0.0, min(1.0, (similarity + 1.0) / 2.0))

    def _point_scores(self, points: list[models.ScoredPoint], *, fused: bool) -> list[float]:
        """Normalised [0,1] score per point. Dense: (cos+1)/2. Hybrid: RRF fused
        scores aren't similarities, so min-max normalise them across the result
        set (best→1.0); ordering is preserved either way."""
        if not fused:
            return [self._norm_score(p.score) for p in points]
        raw = [p.score for p in points]
        if not raw:
            return []
        lo, hi = min(raw), max(raw)
        if hi - lo < 1e-9:
            return [1.0 for _ in raw]
        return [(s - lo) / (hi - lo) for s in raw]

    def _query_filter(
        self,
        exclude_tag_id: int | None,
        entity_filter: dict[str, Any] | None,
        exclude_doc_id: int | None = None,
    ):
        from qdrant_client import models

        def match(key: str, value: Any):
            return models.FieldCondition(key=key, match=models.MatchValue(value=value))

        must: list[models.Condition] = []
        if entity_filter:
            must.extend(
                match(key, entity_filter[key])
                for key in ("correspondent", "document_type")
                if key in entity_filter
            )
            if "tag_ids" in entity_filter:  # any of them
                must.append(models.FieldCondition(
                    key="tag_ids", match=models.MatchAny(any=entity_filter["tag_ids"])
                ))
            gte, lte = entity_filter.get("created_ts_gte"), entity_filter.get("created_ts_lte")
            if gte is not None or lte is not None:
                must.append(models.FieldCondition(key="created_ts", range=models.Range(gte=gte, lte=lte)))
        excluded = [] if exclude_tag_id is None else [exclude_tag_id]
        must_not: list[models.Condition] = [match("tag_ids", t) for t in excluded]
        if exclude_doc_id is not None:
            must_not.append(match("document_id", exclude_doc_id))
        if not must and not must_not:
            return None
        return models.Filter(must=must or None, must_not=must_not or None)

    async def _search(
        self,
        query: str | list[float],
        limit: int,
        *,
        exclude_tag_id: int | None = None,
        entity_filter: dict[str, Any] | None = None,
        exclude_doc_id: int | None = None,
    ) -> list[Candidate]:
        """Dense retrieval, or dense+sparse RRF for a text query with hybrid on.

        A vector query always uses the dense vector only: RRF-fused scores are
        not similarities and would not be comparable to the scan thresholds. For
        the same reason ``min_score`` without a reranker needs ``dense_score``.
        Filters are applied server-side (``tag_ids`` is a real integer array).
        """
        if not await self._collection_present():
            return []
        from qdrant_client import models

        query_filter = self._query_filter(exclude_tag_id, entity_filter, exclude_doc_id)
        dense = await self._embed(query, is_query=True) if isinstance(query, str) else query
        fused_text = query if self._hybrid_search and isinstance(query, str) else None
        if fused_text is not None:
            sparse = (await self._sparse_vectors([fused_text]))[0]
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
                using="dense" if self._hybrid_search else None,
                limit=limit,
                query_filter=query_filter,
                with_payload=True,
            )

        dense_scores: dict[Any, float] | None = None
        if fused_text is not None and self._min_score > 0 and self._reranker is None and res.points:
            # Fusion returns no similarities; ask for those of exactly these points.
            exact = await scores_of(self._client, self._collection, "dense", dense, [p.id for p in res.points])
            dense_scores = {point_id: self._norm_score(score) for point_id, score in exact.items()}

        candidates: list[Candidate] = []
        scores = self._point_scores(res.points, fused=fused_text is not None)
        for p, score in zip(res.points, scores):
            payload = p.payload or {}
            candidates.append(Candidate.from_payload(
                payload,
                document_id=payload.get("document_id", 0),
                passage=payload.get("passage", ""),
                score=score,
                dense_score=None if dense_scores is None else dense_scores.get(p.id, 0.0),
            ))
        return candidates

    async def _explain(self, text: str, candidates: list[Candidate]) -> list[Candidate]:
        """With hybrid search ``score`` only ranks: ask for both signals. A chunk
        that shares no word with ``text`` has no sparse score."""
        if not self._hybrid_search or not candidates:
            return await super()._explain(text, candidates)
        ids = [self._point_id(c.document_id, c.chunk_index) for c in candidates]
        client, col = self._client, self._collection
        dense = await scores_of(client, col, "dense", await self._embed(text, is_query=True), ids)
        sparse = await scores_of(client, col, "sparse", (await self._sparse_vectors([text]))[0], ids)
        return [
            replace(
                c,
                dense_score=self._norm_score(dense[point_id]) if point_id in dense else None,
                sparse_score=sparse.get(point_id),
            )
            for c, point_id in zip(candidates, ids)
        ]

    async def _best_chunks(self, vector: list[float], document_ids: list[int]) -> list[Candidate]:
        if not await self._collection_present():
            return []
        from backend.vectors import qdrant_cohort  # imports qdrant_client, like the lazy imports here

        using = "dense" if self._hybrid_search else None
        hits = await qdrant_cohort.best_chunks(self._client, self._collection, using, vector, document_ids)
        return [
            Candidate.from_payload(
                payload,
                document_id=payload.get("document_id", 0),
                passage=payload.get("passage", ""),
                score=self._norm_score(similarity),
            )
            for payload, similarity in hits
        ]

    async def with_neighbours(self, hits: list[Candidate]) -> list[Candidate]:
        """``hits`` as contiguous passages including chunk_index ± 1 (D-60).

        Loaded by point id, which needs no payload index. Best effort: on a
        failure the hits are returned as they are.
        """
        if not hits:
            return hits
        try:
            records = await self._client.retrieve(
                collection_name=self._collection,
                ids=[self._point_id(*key) for key in neighbour_keys(hits)],
                with_payload=["document_id", "chunk_index", "passage"],
            )
            texts: dict[tuple[int, int], str] = {}
            for record in records:
                payload = record.payload or {}
                texts[payload["document_id"], payload["chunk_index"]] = payload["passage"]
        except Exception:
            logger.warning("Loading neighbour chunks failed; using the chunks as found", exc_info=True)
            return hits
        return merge_passages(hits, texts, self._chunk_size, self._chunk_overlap, self._chunk_strategy)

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
                    "vector": [float(x) for x in vec],  # pyright: ignore[reportArgumentType]  # dense vector is flat floats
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

        structs: list[Any] = []
        for idx, p in enumerate(points):
            meta: dict[str, Any] = dict(p.get("metadata") or {})
            # Re-derive the Qdrant-only tag_ids list from the canonical json so
            # exclude_tag_id filtering keeps working after a migration.
            tag_ids: list[Any]
            try:
                tag_ids = json.loads(meta.get("tag_ids_json") or "[]")
            except (json.JSONDecodeError, TypeError):
                tag_ids = []
            payload: dict[str, Any] = {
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
