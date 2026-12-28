# Vector Stores

Paperless IQ uses a vector store to embed your document archive and power semantic search in Discovery. Three backends are supported. The default is ChromaDB — it requires no extra setup. Qdrant adds hybrid search and better performance at scale.

---

## Backends at a glance

| Backend | Setup | Highlights | Best for |
|---------|-------|-----------|----------|
| **ChromaDB** (`local`) | Zero — embedded in the container | Default; no network dep; data on disk | Small to medium archives, getting started |
| **Qdrant** (`qdrant`) | One extra compose service | Hybrid search; scalar/binary quantization; HNSW tuning | Larger archives, exact-term queries (names, IDs, dates) |
| **Bedrock KB** (`bedrock_kb`) | AWS console setup required | Managed by AWS; no self-hosted infra | AWS-native deployments, Bedrock-only stacks |

---

## ChromaDB (default)

ChromaDB is embedded directly in the Paperless IQ container. No extra services, no configuration required. Document chunks are stored on disk at `/data/chroma/` inside the persistent volume.

**Switch to ChromaDB:** in Settings → AI Provider → Vector Store, set the backend to `Local (ChromaDB)`. This is the default.

### HNSW tuning

ChromaDB's HNSW index parameters are configurable in Settings:

| Setting | Default | Effect |
|---------|---------|--------|
| `chroma_hnsw_search_ef` | 100 | Candidate list size at query time. Higher = better recall, more latency. Applied **live**. |
| `chroma_hnsw_m` | 16 | Graph connectivity per node. Higher = better recall, more memory. 🔁 Requires re-index. |
| `chroma_hnsw_construction_ef` | 100 | Index build quality. Higher = better index, slower indexing. 🔁 Requires re-index. |

`search_ef` must be ≥ `similar_docs_count × overfetch_multiplier` — the settings page enforces this.

---

## Qdrant

Qdrant is a dedicated vector database that runs as a separate service alongside Paperless IQ. It enables:
- **Hybrid search** — combines dense semantic vectors with sparse BM25 keyword vectors via Reciprocal Rank Fusion (RRF). Better recall for exact terms like invoice numbers, account numbers, names, and dates.
- **Quantization** — reduce memory footprint with scalar (INT8, ~4× smaller) or binary (~32× smaller, some quality loss) compression.
- **HNSW tuning** — same knobs as ChromaDB.

### Setup

The Qdrant service is defined in `docker-compose.yml` under the `qdrant` profile. Start it with:

```bash
docker compose --profile qdrant up -d
```

Enable it in Paperless IQ by setting:
```yaml
PIQ_VECTOR_STORE_BACKEND: qdrant
PIQ_QDRANT_URL: http://qdrant:6333
```

Or switch the backend in **Settings → AI Provider → Vector Store → Backend → Qdrant**.

### Qdrant Cloud

For cloud-hosted Qdrant, set mode to `cloud`, provide the Qdrant Cloud cluster URL and API key in Settings. The API key is Fernet-encrypted at rest.

### Hybrid search

Enable hybrid search in Settings → AI Provider → Similarity Search → Hybrid search. This adds sparse BM25 vectors to your index alongside the dense semantic vectors.

**Important:** hybrid search requires a re-index to build the sparse vectors. After enabling it, go to **Settings → Access Control → Re-index Vector Store**.

> Hybrid search requires the `fastembed` package. This is included in the default image build (`PIQ_EXTRAS: qdrant-hybrid,rerank-local`). If you built with `PIQ_EXTRAS=` (empty), you need to rebuild with `qdrant-hybrid` included.

### HNSW tuning

| Setting | Default | Effect |
|---------|---------|--------|
| `qdrant_hnsw_ef` | 128 | Query-time candidate list size. Higher = better recall, more latency. Applied **live**. |
| `qdrant_hnsw_m` | 16 | Graph connectivity. 🔁 Requires re-index. |
| `qdrant_quantization` | `none` | `scalar` = INT8, ~4× smaller, minimal quality loss. `binary` = ~32× smaller, noticeable quality loss. 🔁 Requires re-index. |

---

## Amazon Bedrock Knowledge Base

Bedrock KB delegates all embedding storage and retrieval to AWS managed infrastructure. Paperless IQ sends documents to the Knowledge Base; queries go through the Bedrock Retrieve API.

**Setup:**
1. Create a Knowledge Base in the AWS Bedrock console
2. Set the KB ID in Settings → AI Provider → Vector Store → Bedrock KB ID
3. Set the backend to `bedrock_kb`

**Limitations:**
- Read-only query mode — Paperless IQ queries the KB but relies on AWS for ingestion (documents must be synced to S3 and re-synced through the KB pipeline)
- The grooming mismatch scan is disabled on this backend (no filterable vector queries)
- Migration from/to Bedrock KB re-embedding is always required

---

## Migrating between backends

When you switch vector store backends, your existing embeddings need to move. Paperless IQ can migrate them **without re-embedding** — as long as the embedding model hasn't changed:

1. Switch the backend in Settings and save
2. Go to **Settings → Access Control**
3. Click **Migrate embeddings**

The migration copies stored vectors from the old backend to the new one. Progress is visible on the Processing page.

**If the embedding model also changed:** migration without re-embedding is not possible (the vector dimensions differ, or the space is not comparable). In this case you need a full re-index:

1. Change the backend and embedding model in Settings and save
2. Go to **Settings → Access Control**
3. Click **Re-index Vector Store**

This re-fetches and re-embeds every document from scratch.

---

## Re-indexing

**Re-index Vector Store** (Settings → Access Control) rebuilds the entire vector index from scratch. Use it when:

- You changed the embedding model
- You changed chunk size or overlap
- You enabled hybrid search for the first time
- You changed quantization settings
- The index seems corrupted or shows dimension mismatch errors

Indexing progress is visible on the **Processing** page. For large archives, it may take a while depending on your `embed_concurrency` setting and embedding provider speed.

---

## Stored metadata

Besides the vector and the passage, every chunk in ChromaDB and Qdrant carries its document's metadata: `document_id`, `title`, `tags_json`, `tag_ids_json`, `correspondent`, `document_type`, `custom_fields_json` and

| Field | Content |
|-------|---------|
| `storage_path` | Name of the Paperless storage path, `""` if none |
| `created` | Document date as `YYYY-MM-DD`, `""` if unknown |
| `created_ts` | The same date as an integer (Unix seconds at UTC midnight) for range filters; missing if the date is unknown (a backfill does not remove an older value) |

Bedrock KB manages its own metadata.

### Backfilling an existing index

Documents indexed before `storage_path`, `created` and `created_ts` existed do not have them. **Settings → Access Control → Backfill metadata** (or `POST /api/vector/backfill-payload`, permission `can_settings`) adds them **without re-embedding**:

- It runs in the background and logs its progress to the server log (`Payload backfill: …`).
- If nothing is indexed or the vector store cannot be reached, it logs a warning and changes nothing.
- It only touches these three fields of documents that are already indexed.
- Running it again is safe. It overwrites the fields with the current values from Paperless, so it also repairs values that went stale.
- A storage path whose name Paperless does not return (for example, no permission to list storage paths) is left as stored.
- Bedrock KB is not supported (HTTP 409).

---

## Search filters in Discovery

A follow-up question in Discovery can ask for a correspondent, document type, tags or document dates. Matching documents come first, others fill up the rest ([how it works](Discovery#search-filters)). What a backend can apply differs:

| Filter | Qdrant | ChromaDB |
|--------|--------|----------|
| Correspondent, document type | yes | yes |
| Tags (any of them) | yes | **no** (Chroma cannot filter on the stored tag list) |
| Document date range | yes | **no** |

On Qdrant and ChromaDB, a filter the backend cannot apply is ignored and the search still runs. Discovery does not work with Bedrock KB, which lacks the chunk search it needs.

On Qdrant:

- The date filter needs `created_ts`. Chunks indexed without it never match a date filter until you run **Backfill metadata** (see above); they can still appear as unfiltered fill-up.
- A collection created by an earlier version has no payload index on `created_ts`. A server that refuses filtering on unindexed fields (strict mode, e.g. Qdrant Cloud) then rejects a filtered search; Discovery logs `Filtered search failed` and searches without any filter. **Re-index Vector Store** creates the index.

---

## Passages in Discovery

With **Qdrant**, the model reads every matching chunk together with the chunk before and after it, merged into one continuous passage without the repeated overlap. A table or paragraph cut at a chunk boundary is then complete more often. No re-index is needed. If you changed chunk size or overlap and have not re-indexed yet, a passage can contain some text twice.

With **ChromaDB**, the model reads the matching chunks only.

With both, Discovery reads at most 3 matching chunks of one document, then moves on to the next best document.

All of this is filled up to the [Discovery context budget](Settings#similarity-search-tuning); where a passage with its neighbours does not fit, the matching chunks in it are sent alone, each one that still fits. The longer Qdrant passages therefore leave room for fewer of them. Search, re-ranking and Min Score work on the single chunk with both backends; the sources list shows the passages as the model read them.

---

## Which backend to choose?

**Start with ChromaDB.** It requires nothing beyond the initial setup and works well for thousands of documents. You can always migrate to Qdrant later without re-embedding.

**Switch to Qdrant when:**
- Discovery results for exact terms (account numbers, names, dates) are poor
- Your archive has tens of thousands of documents and you want better performance
- You want quantization to reduce memory usage
- You want HNSW ef to be independently tunable per query vs. index build

**Use Bedrock KB when:**
- Your entire stack is AWS-native and you prefer managed infrastructure
- You already have a Bedrock Knowledge Base set up

---

## Score semantics

The similarity score returned by each backend has different meaning depending on the active configuration. See the [Min Score section in Discovery](Discovery#understanding-min-score) and [[Settings#similarity-search-tuning]] for the full explanation.
