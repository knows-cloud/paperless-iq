# Vector Stores

Paperless IQ uses a vector store to embed your document archive and power semantic search in Discovery. The default is ChromaDB — it requires no extra setup. Qdrant adds hybrid search and better performance at scale. Amazon Bedrock Knowledge Base is supported with [heavy limitations](#amazon-bedrock-knowledge-base).

---

## Backends at a glance

| Backend | Setup | Highlights | Best for |
|---------|-------|-----------|----------|
| **ChromaDB** (`local`) | Zero — embedded in the container | Default; no network dep; data on disk | Small to medium archives, getting started |
| **Qdrant** (`qdrant`) | One extra compose service | Hybrid search; scalar/binary quantization; HNSW tuning | Larger archives, exact-term queries (names, IDs, dates) |
| **Bedrock KB** (`bedrock_kb`) | AWS console setup required | Managed by AWS; no Discovery, no indexing by Paperless IQ | Querying an existing Knowledge Base through the search API |

---

## ChromaDB (default)

ChromaDB is embedded directly in the Paperless IQ container. No extra services, no configuration required. Document chunks are stored on disk at `/data/chroma/` inside the persistent volume.

**Switch to ChromaDB:** in Settings → AI Provider → Vector Store, set the backend to `Local (ChromaDB)`. This is the default.

### HNSW tuning

ChromaDB's HNSW index parameters are configurable in Settings. They are fixed when the collection is created, so a change needs a [re-index](#re-indexing):

| Setting | Default | Effect |
|---------|---------|--------|
| `chroma_hnsw_search_ef` | 100 | Candidate list size at query time. Higher = better recall, more latency. 🔁 Requires re-index. |
| `chroma_hnsw_m` | 16 | Graph connectivity per node. Higher = better recall, more memory. 🔁 Requires re-index. |
| `chroma_hnsw_construction_ef` | 100 | Index build quality. Higher = better index, slower indexing. 🔁 Requires re-index. |

`search_ef` must be ≥ `similar_docs_count × overfetch_multiplier` — the settings page enforces this.

---

## Qdrant

Qdrant is a dedicated vector database that runs as a separate service alongside Paperless IQ. It enables:
- **Hybrid search** — combines dense semantic vectors with sparse BM25 keyword vectors via Reciprocal Rank Fusion (RRF). Better recall for exact terms like invoice numbers, account numbers, names, and dates.
- **Quantization** — reduce memory footprint with scalar (INT8, ~4× smaller) or binary (~32× smaller, some quality loss) compression.
- **HNSW tuning** — see [below](#hnsw-tuning-1).

### Setup

The Qdrant service is defined in `docker-compose.yml` under the `qdrant` profile. Start it with:

```bash
docker compose --profile qdrant up -d
```

Switch the backend in **Settings → AI Provider → Vector Store → Backend → Qdrant**. A new installation can also start with it; these variables are only read while no settings are saved yet:
```yaml
PIQ_VECTOR_STORE_BACKEND: qdrant
PIQ_QDRANT_URL: http://qdrant:6333
```

### Qdrant Cloud

For cloud-hosted Qdrant, set mode to `cloud`, provide the Qdrant Cloud cluster URL and API key in Settings. The API key is Fernet-encrypted at rest.

### Hybrid search

Enable it in **Settings → AI Provider → Similarity Search Tuning → Hybrid search (dense + sparse)**. This adds sparse BM25 vectors to your index alongside the dense semantic vectors. Set the [keyword search language](SETTINGS.md#similarity-search-tuning) to the language of your documents.

**Important:** switching hybrid search on or off, or changing the keyword search language, requires a [re-index](#re-indexing).

> Hybrid search requires the `fastembed` package. This is included in the default image build (`PIQ_EXTRAS: qdrant-hybrid,rerank-local`). If you built with `PIQ_EXTRAS=` (empty), you need to rebuild with `qdrant-hybrid` included.

### HNSW tuning

All of these are applied when the collection is created, so a change needs a [re-index](#re-indexing):

| Setting | Default | Effect |
|---------|---------|--------|
| `qdrant_hnsw_ef` | 128 | Candidate list size while building the index (`ef_construct`), which Qdrant also uses at query time. Higher = better recall, slower indexing and search. 🔁 Requires re-index. |
| `qdrant_hnsw_m` | 16 | Graph connectivity. 🔁 Requires re-index. |
| `qdrant_quantization` | `none` | `scalar` = INT8, ~4× smaller, minimal quality loss. `binary` = ~32× smaller, noticeable quality loss. 🔁 Requires re-index. |

---

## Amazon Bedrock Knowledge Base

Bedrock KB delegates all embedding storage and retrieval to AWS managed infrastructure. Queries go through the Bedrock Retrieve API.

**Setup:**
1. Create a Knowledge Base in the AWS Bedrock console
2. In Settings → AI Provider → Vector Store, set the backend to `bedrock_kb`
3. Enter the **Bedrock Knowledge Base ID** there

**Limitations:**
- Paperless IQ does not send documents to the Knowledge Base. Fill it through its own data source in AWS (documents synced to S3 and re-synced through the KB pipeline). **Reindex all documents** and migration do not work with it
- Discovery does not work: the backend lacks the chunk search it needs
- Document analysis gets no similar documents as examples
- The Knowledge Base is queried in `us-east-1`, with the AWS credentials of the container's environment, not those entered in Settings
- The grooming mismatch scan is disabled on this backend (no filterable vector queries)
- Switching away from Bedrock KB needs a full re-index

---

## Migrating between backends

Between ChromaDB and Qdrant, Paperless IQ copies the existing embeddings and long-term memories **without re-embedding**, as long as the embedding model hasn't changed: switch the backend in Settings and save. The copy runs during the save.

- If copying the embeddings fails, the Settings page shows **Embeddings need attention** with **Migrate embeddings** (copies from the local ChromaDB store) and **Full re-index**.
- A new backend that already holds vectors is left as it is. If they are outdated, [re-index](#re-indexing).
- With hybrid search on, the keyword vectors of copied chunks are built from the chunk text only, without title, correspondent and the other metadata. A re-index includes them.

**If the embedding model also changed:** the old vectors cannot be reused (the dimensions differ, or the space is not comparable). Save, then click **Full re-index** in the notice. This re-fetches and re-embeds every document from scratch. Long-term memories are not copied in this case, and a re-index covers documents only.

---

## Re-indexing

**Reindex all documents** (Settings → Access Control) rebuilds the entire vector index of ChromaDB or Qdrant from scratch. Use it when:

- You changed the embedding model
- You changed chunk size, overlap or strategy
- You switched hybrid search on or off, or changed the keyword search language
- You changed HNSW or quantization settings
- The index seems corrupted or shows dimension mismatch errors

Indexing progress is visible on the **Processing** page. For large archives, it may take a while depending on your `embed_concurrency` setting and embedding provider speed.

---

## Stored metadata

Besides the vector and the passage, every chunk in ChromaDB and Qdrant carries its position (`chunk_index`, `total_chunks`) and its document's metadata: `document_id`, `title`, `tags_json`, `tag_ids_json`, `correspondent`, `document_type`, `custom_fields_json` and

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

A question in Discovery (the first one of a conversation only with [`discovery_question_analysis`](Settings#similarity-search-tuning) on) can ask for a correspondent, document type, tags or document dates. Matching documents come first, others fill up the rest ([how it works](Discovery#search-filters)). What a backend can apply differs:

| Filter | Qdrant | ChromaDB |
|--------|--------|----------|
| Correspondent, document type | yes | yes |
| Tags (any of them) | yes | **no** (Chroma cannot filter on the stored tag list) |
| Document date range (both days included) | yes | yes |

On Qdrant and ChromaDB, a filter the backend cannot apply is ignored and the search still runs. Discovery does not work with Bedrock KB, which lacks the chunk search it needs.

On both:

- The date filter needs `created_ts`. Chunks indexed without it never match a date filter until you run **Backfill metadata** (see above); they can still appear as unfiltered fill-up.

On Qdrant only:

- A collection created by an earlier version has no payload index on `created_ts`. A server that refuses filtering on unindexed fields (strict mode, e.g. Qdrant Cloud) then rejects a filtered search; Discovery logs `Filtered search failed` and searches without any filter. **Reindex all documents** creates the index.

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

**Use Bedrock KB only when** you already run a Knowledge Base and can live with its [limitations](#amazon-bedrock-knowledge-base) — in particular, no Discovery.

---

## Score semantics

The similarity score returned by each backend has different meaning depending on the active configuration. See the [Min Score section in Discovery](Discovery#understanding-min-score) and [[Settings#similarity-search-tuning]] for the full explanation.
