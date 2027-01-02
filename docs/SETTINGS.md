# Paperless IQ — Settings Reference

This page documents every configurable setting, its default, and — most importantly —
its **caveats**: the non-obvious behaviours that surprise people (scores that aren't
what they look like, changes that silently do nothing until you re-index, knobs that
trade recall for latency, and options with hidden dependencies or cost).

It is organised to mirror the **Settings** page in the app. Each setting lists its
config key (as stored in the database `settings` row) so you can cross-reference logs
and API payloads.

> **Source of truth:** the authoritative schema is
> [`backend/models.py` → `PaperlessIQConfig`](../backend/models.py). If this page and
> the code ever disagree, the code wins — please open a PR to fix the doc.

---

## Read this first — two cross-cutting caveats

### 1. "Re-index required" vs "applied live"

Some settings change how documents are **embedded and stored**. Changing them does
**not** retroactively rewrite the existing index — your old vectors stay as they were,
and only newly-indexed documents use the new value, until you rebuild. Until then you
get an inconsistent or silently-degraded index.

After changing any setting marked 🔁 **Requires re-index**, go to
**Settings → Access Control → Reindex all documents**.

Settings that require a re-index: `chunk_size`, `chunk_overlap`, `chunk_strategy`,
the **embedding model/provider**, `qdrant_hybrid_search`, `qdrant_sparse_language`
(with hybrid search on), `qdrant_quantization`,
HNSW params (`*_hnsw_m`, `*_construction_ef`, `*_hnsw_ef`, `*_search_ef`).
Query-time params (`search_min_score`, `search_overfetch_multiplier`, rerank
settings) apply **live**.

### 2. The "score" is not a cosine similarity — and its meaning changes

This is the single most misunderstood setting. `search_min_score` (UI: **Min Score**)
filters results by a score in `[0, 1]`, but **what that number represents depends on
the active mode**:

| Mode | What the score is | What Min Score compares against |
|------|-------------------|--------------------------------|
| **Dense only** (no hybrid, no rerank) | `(cosine + 1) / 2`. Inflated: unrelated (cos 0) → **0.5**, so even loose matches score ~0.6–0.8. | That score. A 0.45 threshold is very permissive. |
| **Hybrid on, no rerank** (a common default) | RRF fusion score, **min-max normalised across that one query's results**. Relative: the best hit is always **1.0**, the worst **0.0**. | **Not** that score, but the dense `(cosine + 1) / 2` of the same passage — the same scale as dense only. |
| **Reranker on** (any fusion) | The reranker's own score (overrides the above). LLM reranker → rating `0–10 ÷ 10`, i.e. quantised to `{0.0, 0.1 … 1.0}` (a 0.45 cutoff ≈ "keep ≥ 5/10"). Local cross-encoder → calibrated `sigmoid(logit)`. | That score. |

**Consequences to know:**

- In **hybrid, no-rerank** mode the *displayed* score of the top result is always ~1.0,
  even when nothing in the archive is relevant. Min Score is what can drop such results.
- There a passage that matches only by keyword (an ID, a rare name) but is semantically
  far from the question is dropped too, once its dense score is below Min Score.
- **Upgrading:** earlier versions applied Min Score to the relative fusion score in this
  mode. A value chosen then means something else now; check it, or set `0`.
- The thing that judges relevance best is the **reranker** (see
  [Re-ranking](#re-ranking)). If results feel insufficiently relevant, enable reranking
  rather than chasing a higher `min_score`.
- Implementation: [`vectors/qdrant.py` → `_search`](../backend/vectors/qdrant.py).

> The in-app tooltip calls this a "normalised cosine score," which is accurate only
> without re-ranking.

---

## Connection

Paperless NGX connectivity and callback URLs. The credentials live in the **environment**,
not the settings database (see [Environment variables](#environment-variables-not-in-the-ui)).

| Setting | Key | Default | Notes & caveats |
|---------|-----|---------|-----------------|
| Webhook secret | `webhook_secret` | `""` (auto-generated on first run) | Stored **encrypted**. Authenticates the Paperless NGX webhook callback. Empty = no auth required (not recommended if reachable beyond localhost). |
| Public Paperless URL | `paperless_public_url` | `""` | The URL your **browser** can reach Paperless at. `PAPERLESS_URL` (env) is the internal Docker address; deep-links in Discovery are rewritten from internal → public using this. Set it if internal and public hostnames differ. |
| Paperless IQ internal URL | `paperless_iq_internal_url` | `""` | URL of Paperless IQ **as reachable from Paperless NGX** (used when registering the webhook). Leave empty to derive it from the incoming request. |

---

## Contracts

Optional module (off by default) for contract terms. While it is on, analyzing a contract
document adds them to the suggestion, with extra LLM calls (see
[Contracts](Contracts.md#what-happens-when-a-document-is-analyzed)).

| Setting | Key | Default | Notes & caveats |
|---------|-----|---------|-----------------|
| Enable module | `contracts_enabled` | `false` | The field setup on the tab works either way. `PIQ_CONTRACTS_ENABLED` sets it on first start. |
| Document types that are contracts | `contract_document_type_ids` | `[]` | Stored as Paperless IDs, so renaming a type keeps it selected. **Empty = no document counts as a contract.** Usual choices: contract, contract change, insurance policy, premium invoice, cancellation. |

---

## Firefly III

Optional module (off by default) that talks to a Firefly III instance through its REST API.
It never touches the Firefly database or host, and the bank import keeps running in
Firefly's own Data Importer.

| Setting | Key | Default | Notes & caveats |
|---------|-----|---------|-----------------|
| Enable module | `firefly_enabled` | `false` | Off = all Firefly pages and routes disabled. The connection test works either way. |
| Firefly III URL | `firefly_url` | `""` | Base URL as reachable **from the Paperless IQ server**; a trailing `/api/v1` is stripped. |
| Personal Access Token | `firefly_token` | `""` | Stored **encrypted**. Firefly III tokens are always read-write — Paperless IQ only writes after you approve a proposal. Leaving the field blank keeps the stored token. The connection test uses the stored token only against the stored URL. **Changing the URL clears the stored token** unless a new one is entered in the same save. |
| Time zone | `firefly_timezone` | `Europe/Berlin` | IANA zone for comparing booking dates (bank imports often sit at 22:00/23:00 UTC of the previous day). |
| Order number pattern | `firefly_order_regex` | Amazon, `-` or `.` separators | Regular expression that finds shop order numbers in the bank text. Validated on save. |
| Tag prefix | `firefly_tag_prefix` | `piq` | Prefix for tags Paperless IQ writes (`piq:split`, …). `a-z 0-9 _ -`, max 20. |
| Re-match schedule | `firefly_rematch_cron` | empty | Cron for retrying orders whose bank booking had not arrived yet. Empty = manual only. Scheduled runs use rules only and never call the LLM. Read in `firefly_timezone` (DST-aware), not UTC. |
| LLM for unknown categories | `firefly_llm_fallback` | `false` | When no category rule matches an item, ask the configured chat LLM to pick one of the existing Firefly categories. **Only item titles and shop category paths are sent** — never bank text, amounts or account names — but with a cloud provider they do leave the server. Answers are stored as `llm` rules (one per shop category path, or per ASIN when the item has no path) and keep proposals at medium confidence until confirmed. |
| Automation schedule | `firefly_automation_cron` | empty | Cron for the post-import steps (Firefly → Automation): description rules → re-run rule groups → split rules → optional merge and rename of accounts matching spellings or patterns. Best shortly after the daily bank import. Empty = only by hand. Read in `firefly_timezone` (DST-aware), not UTC. |
| Automation look-back | `firefly_automation_days` | `14` | Days of bookings each step looks at (1–400). |
| Re-run Firefly rules | `firefly_rerun_mode` | `auto` | After description rules changed bookings, Firefly's rules run again over those days — Firefly applies its rules when a booking is created, before the text was cleaned. `auto`: every active rule group except groups with actions that would apply twice (append/prepend description or notes, move text between them, switch accounts, piggy banks); `selected`: only `firefly_rerun_groups`; `off`: never. Nothing runs when no description changed. |
| Rule groups to run again | `firefly_rerun_groups` | empty | Used with `firefly_rerun_mode = selected`. |
| Merge spelling and pattern matches | `firefly_auto_merge` | `false` | Automation step before the budget rules: accounts named like another account's spelling or pattern are merged into the matching account, or renamed if the other direction has none yet (see [Counterparty spellings](#counterparty-spellings)). The only switch for the scheduled run. |
| Counterparty rule group | `firefly_counterparty_group` | `PIQ – counterparty categories` | Firefly rule group that holds the counterparty → category rules (one rule per category + tags, triggers *has no category* and *account is …*). Paperless IQ owns this group and rewrites its rules; rules of any other shape in it are left alone. To take over an existing group, enter its exact title. |
| Bank import status source | `firefly_status_source` | `json` | `prometheus` or `json` — where the status below comes from. |
| Bank import status URL | `firefly_status_url` | empty | Optional. **Prometheus:** base URL of the server (e.g. `http://prometheus:9090`); Paperless IQ runs one read-only instant query for the metrics listed below. **JSON:** a document your import tooling publishes (`finished`, `ok`, `imported`, `errors`, `last_success`, `consent_valid_until`). Either way Paperless IQ only reads (no redirects, max 64 KB, only these fields are passed on) and shows it under Firefly → Status, warning when the bank consent expires within 14 days, the last run failed, or nothing succeeded for 36 hours. |
| Metric prefix | `firefly_status_metric_prefix` | `firefly_import_` | Prometheus only. Metrics read: `<prefix>last_run_timestamp_seconds`, `<prefix>last_success_timestamp_seconds`, `<prefix>last_run_ok` (1/0), `<prefix>last_run_imported`, `<prefix>session_valid_until_seconds` (bank consent expiry). |

Environment overrides (first start only, like all `PIQ_*`): `PIQ_FIREFLY_ENABLED`, `PIQ_FIREFLY_URL`, `PIQ_FIREFLY_TOKEN`, `PIQ_FIREFLY_TIMEZONE`.

**Firefly III behind single sign-on.** If Firefly III identifies users by a proxy header
(`AUTHENTICATION_GUARD=remote_user_guard`, e.g. behind Authentik or Authelia), do **not**
give Paperless IQ direct access to the Firefly container: anyone who can reach it directly
can send that header and act as any user. Instead let the reverse proxy pass only
`/api/v1/*` without the SSO step and **always strip the identity header** there. The API
then authenticates by the Personal Access Token alone, and Paperless IQ uses the proxy URL.

---

## AI Provider

### LLM

| Setting | Key | Default | Notes & caveats |
|---------|-----|---------|-----------------|
| Provider | `llm_provider` | — (required) | One of `ollama`, `bedrock`, `anthropic`, `openai`. |
| Model | `llm_model` | provider-specific | Per-provider defaults: ollama `llama3`, bedrock `claude-3-haiku`, anthropic `claude-3-5-haiku`, openai `gpt-4o-mini`. |
| Credentials | `llm_credentials` | — | **Fernet-encrypted**, never returned to the UI. The `__KEEP__` sentinel means "keep the stored value." |
| Utility model | `utility_model` | `""` (= `llm_model`) | Model for short helper calls, currently the Discovery query rewrite of follow-up questions and the [filter analysis of first questions](#similarity-search-tuning). A small, fast model is enough. It uses the LLM provider's endpoint and credentials, so it must exist there; change or clear it when you switch providers, otherwise questions are searched as typed and without filters (a warning is logged). Env: `PIQ_UTILITY_MODEL`. |
| Ollama URL | `ollama_url` | `http://localhost:11434` | Only used when provider is `ollama`. |
| LLM timeout (s) | `llm_timeout_seconds` | `120` | Max seconds to wait for an LLM response. `0` = no limit. Applies to analysis, discovery answers, the Discovery query rewrite, and the LLM reranker. The filter analysis of a first Discovery question waits at most 30 s, less if this is lower. |

### Vector store

| Setting | Key | Default | Notes & caveats |
|---------|-----|---------|-----------------|
| Backend | `vector_store_backend` | `local` | `local` = ChromaDB (in-container, zero setup). `qdrant` = external Qdrant service (better at scale, supports hybrid search + quantization). `bedrock_kb` = AWS Bedrock Knowledge Base (managed; AWS does its own retrieval). |
| Bedrock KB ID | `bedrock_kb_id` | `null` | Required when backend is `bedrock_kb`. |

**Switching backends** between `local` and `qdrant`: saving the settings copies your
vectors across **without re-embedding**, as long as the embedding model is unchanged. If
the model changed, a full re-index is required. See
[Migrating between backends](Vector-Stores#migrating-between-backends).

#### Qdrant backend

| Setting | Key | Default | Notes & caveats |
|---------|-----|---------|-----------------|
| Mode | `qdrant_mode` | `local` | `local` = self-hosted (compose service). `cloud` = Qdrant Cloud (set URL + API key). |
| URL | `qdrant_url` | `http://qdrant:6333` | Default is the compose service DNS name. |
| API key | `qdrant_api_key` | `""` | **Fernet-encrypted**, never returned to the UI. Needed for Qdrant Cloud. |
| Collection | `qdrant_collection` | `paperless_iq_chunks` | Document-chunk collection name. |
| Memory collection | `qdrant_memory_collection` | `piq_memories` | Long-term memory collection name. |

> These next three groups live in the **Vector Store** section of the page (they
> describe how the index is built and stored). Query-time relevance knobs are under
> [Similarity Search Tuning](#similarity-search-tuning).

#### Chunking (all backends)

How documents are split before embedding. 🔁 **Changing any of these requires a re-index.**

| Setting | Key | Default | Notes & caveats |
|---------|-----|---------|-----------------|
| Chunk size (chars) | `chunk_size` | `1000` | Max characters per embedded chunk. Smaller = more precise retrieval; larger = more context per chunk. |
| Chunk overlap (chars) | `chunk_overlap` | `200` | Characters shared between consecutive chunks, so answers straddling a boundary are still retrieved. |
| Chunk strategy | `chunk_strategy` | `sentence` | `sentence` = packs whole sentences and lines up to `chunk_size`; only one longer than that is cut. `char` = fixed-width windows. Installations set up before `sentence` became the default keep their setting. An index built with `sentence` before line breaks counted keeps its old chunks until re-indexed. |

#### ChromaDB index — HNSW (when backend = `local`)

| Setting | Key | Default | Notes & caveats |
|---------|-----|---------|-----------------|
| Search ef | `chroma_hnsw_search_ef` | `100` | Query candidate-list size. Higher = better recall, more latency. **Must be ≥ `similar_docs_count × search_overfetch_multiplier`** or recall silently caps (validator-enforced). Fixed when the collection is created. 🔁 **Requires re-index.** |
| M (graph connectivity) | `chroma_hnsw_m` | `16` | Links per node. Higher = better recall, more memory. 🔁 **Build-time — requires re-index.** |
| Construction ef | `chroma_hnsw_construction_ef` | `100` | Index build quality. Higher = better recall, slower indexing. 🔁 **Build-time — requires re-index.** |

#### Qdrant index — HNSW & quantization (when backend = `qdrant`)

| Setting | Key | Default | Notes & caveats |
|---------|-----|---------|-----------------|
| HNSW ef | `qdrant_hnsw_ef` | `128` | Candidate list while building the index (`ef_construct`), which Qdrant also uses at query time. Higher = better recall, slower indexing and search. **Must be ≥ `similar_docs_count × search_overfetch_multiplier`** (validator-enforced). 🔁 **Requires re-index.** |
| M | `qdrant_hnsw_m` | `16` | Graph connectivity. 🔁 **Build-time — requires re-index.** |
| Quantization | `qdrant_quantization` | `none` | `none` = full precision. `scalar` = INT8, ~4× smaller, minimal quality loss. `binary` = ~32× smaller, noticeable quality loss. 🔁 **Requires re-index.** |

### Embeddings

Used for semantic search and smart entity selection. **Can use a different provider than
the chat LLM** — embedding models are small and fast.

| Setting | Key | Default | Notes & caveats |
|---------|-----|---------|-----------------|
| Embedding provider | `embed_provider` | `ollama` | `ollama`, `bedrock`, or `openai`. |
| Embedding model | `embedding_model` | `nomic-embed-text` | Per-provider defaults: ollama `nomic-embed-text`, bedrock `amazon.titan-embed-text-v1`, openai `text-embedding-3-small`. 🔁 **Changing the model requires re-indexing** — the vector dimension must match the index, or search fails with a dimension-mismatch error. |
| Parallel embeddings | `embed_concurrency` | `1` | Embedding API calls in flight at once. For Ollama this is chunks-per-document; for cloud providers it now also overlaps **whole documents** during indexing. `1` is safe for a local Ollama. Raise to **4–8** for a remote/GPU Ollama, and to **~8** for Bedrock (the Bedrock embeddings panel defaults this to 8). The vector store's embed semaphore caps total concurrent calls, so raising it never exceeds this number regardless of how many documents are being indexed. |
| Embedding batch size | `embed_batch_size` | `32` | Texts sent per embedding API call. **Only Cohere Embed models on Bedrock** batch multiple texts in one call (up to 96) — this cuts request count and cost during indexing. Titan and all non-Bedrock providers ignore it and always send one text per call. |
| Embedding endpoint | `embed_base_url` | *(empty)* | Point embeddings at a **different server than the chat model** — a GPU box, a local vLLM, a separate OpenAI-compatible host. Empty = inherit the LLM section's endpoint. 🔁 **Changing this requires re-indexing**: the same model name served by a different host produces incompatible vectors, and mixing two vector spaces in one collection degrades retrieval with *no error*. |
| Embedding API key | `embed_credentials` | *(empty)* | A key just for the embedding endpoint. Empty = reuse the LLM's key, which only applies when the LLM provider is compatible (an OpenAI-style embed role never inherits Bedrock credentials). Self-hosted endpoints such as vLLM usually need no key. Rotating this does **not** trigger a re-index — same endpoint, same vectors. |

> **Mixing providers is now supported.** Earlier versions required
> `llm_provider = openai` before `embed_provider = openai` would work, because both
> roles shared one provider instance. Each role now resolves independently
> ([D-27](DECISIONS.md)), so a local Ollama chat model with OpenAI-compatible
> embeddings on another host is a valid configuration.

### Embedding refresh

Controls **when metadata changes re-embed a document**. A re-embed happens after an
approval writes new metadata, after a webhook edit, and after a grooming merge —
because chunk embeddings carry a metadata prefix (tags/correspondent/type), so changing
those should refresh the vector. First-time indexing always embeds immediately and is
unaffected. The chokepoint is `schedule_reembed()`; only *re*-embeds of already-indexed
documents are deferred.

| Setting | Key | Default | Notes & caveats |
|---------|-----|---------|-----------------|
| Refresh mode | `embed_refresh_mode` | `immediate` | `immediate` = re-embed the moment metadata changes (vectors always fresh; default, zero behaviour change). `daily` = stamp the document dirty and re-embed all dirty docs once per day. `manual` = stamp dirty and wait for the user to flush. Daily/manual **debounce** repeated same-day edits (one re-embed, not N) and spread embedding cost — useful on metered embedding APIs or after a large grooming merge. The dirty document re-fetches its current content + metadata from Paperless at flush time, so the deferred vector reflects the latest state, not the state when it was stamped. |
| Daily flush hour (UTC) | `embed_refresh_hour` | `3` | `0–23`. Only used when mode = `daily`. The flush loop checks every minute and runs when the UTC hour matches. |
| Content-drift reindex (days) | `content_drift_reindex_days` | `7` | Safety net for **content/OCR edits and tag removals** that didn't fire the webhook. Every N days: (1) documents whose Paperless `modified` is newer than our last embed are re-embedded, and (2) every document's current tags are compared against the tags it had at its last embed — a mismatch re-embeds it too. `0` disables both. This second check exists because Paperless NGX's bulk tag edit (`remove_tag`/`modify_tags`) and deleting a tag outright neither fire the webhook nor bump `modified`, so they're invisible to (1) and to the webhook alike. The **webhook remains the primary, real-time path** for everything else — this only catches drift it missed. First run is one interval after startup. Compares against the per-document `last_embedded_at`/`last_tag_ids_json`, so it never re-embeds an unchanged document. |

When dirty re-embeds are pending (`daily`/`manual`), the count is exposed at
`GET /api/embeddings/pending`; `POST /api/embeddings/refresh` flushes them now (the UI
surfaces a banner). See **D-22** for why merges defer rather than re-embed inline.

> **Embed visibility.** Every document embed writes an `embedded` event to the audit
> log (with the document title and a `change_source` naming the trigger:
> `system:index`, `approval`, `webhook`, `system:flush`, `drift`). This makes
> double-embeds visible — e.g. a freshly *added* document fires the webhook *and* gets
> picked up for analysis → embedded on approval. Filter the Audit page by the `embedded`
> action (and by source) to see the history; old rows are pruned by `audit_retention_days`.

### Similarity Search Tuning

Query-time relevance knobs — all applied **live** (no re-index). Index-build settings
(chunking, HNSW) live in the [Vector store](#vector-store) section instead.

| Setting | Key | Default | Notes & caveats |
|---------|-----|---------|-----------------|
| Overfetch multiplier | `search_overfetch_multiplier` | `5` | Candidates fetched = `top_n × this`. Higher = better recall, more post-processing. With [re-ranking](#re-ranking) it also sizes the pool the reranker scores; Discovery without re-ranking does not use it. Also feeds the HNSW `ef` validation. |
| Min Score | `search_min_score` | `0.0` (off) | Drop results below this `[0,1]` score. **⚠️ Meaning is mode-dependent — see [the score caveat](#2-the-score-is-not-a-cosine-similarity--and-its-meaning-changes).** `0` disables the filter. |
| Discovery context budget | `discovery_context_tokens` | `8000` | `1000`–`100000`. How much document text Discovery sends the model, in tokens estimated at 3 characters each (no tokenizer: text in e.g. Japanese or Chinese takes about three times as many real tokens, so set a third). Matching passages (chunks) are added best first, **at most 3 per document**, until the budget is full; with Qdrant the [neighbouring chunks](Vector-Stores#passages-in-discovery) count too and are left out where they do not fit. The best match is always sent, even if it alone is larger. The candidates are `4 × discovery_top_n` chunks, so a large budget only fills up if that is high enough. The instructions, the conversation, memories and up to `2048` tokens of answer come on top: with a local model check that its context window holds all of it (Ollama: `OLLAMA_CONTEXT_LENGTH` on the Ollama server), or part of the prompt is cut off without an error. Env: `PIQ_DISCOVERY_CONTEXT_TOKENS`. |
| Discovery top N | `discovery_top_n` | `8` | `1`–`50`. Discovery retrieves `4 × this` of the best matching passages (chunks) and sends the model as many of them as the context budget above holds, at most 3 per document; the sources list their documents. Higher gives more to choose from. With [re-ranking](#re-ranking) on, the reranker scores the larger of `rerank_top_k`, `this × search_overfetch_multiplier` and `4 × this` passages (`40` with the defaults). A reranker that cannot take that many stops scoring without a visible error (every passage gets `0.5`, only a warning in the log; with Min Score above `0.5` Discovery then finds nothing). `tei`: sent in requests of 32, its default `--max-client-batch-size`. `llm`: the reply is limited in length and may be cut off above roughly `120` passages. Env: `PIQ_DISCOVERY_TOP_N`. |
| Read search filters from the first question | `discovery_question_analysis` | `true` | One additional short call to the [Utility model](#llm) per new Discovery conversation: a sender, document type, tag or year named in the first question then [ranks matching documents first](Discovery#search-filters). The question is still searched as typed. The call waits at most 30 s (less with a lower [LLM timeout](#llm)); if it fails, the search runs without filters. Off: no call for a first question; follow-up questions are rewritten and filtered either way. Applies to the whole installation, also after an upgrade. Env: `PIQ_DISCOVERY_QUESTION_ANALYSIS` (seeds a new installation only, like the other variables). |
| Amount fields | `discovery_amount_fields` | `[]` (detect) | The custom fields that hold the amount of a document, in order of priority. A document has **one** amount: the first filled field counts, two fields are never added, and if that field cannot be read the document has no readable amount. See [amount fields](#amount-fields). No environment variable. |
| Hybrid search | `qdrant_hybrid_search` | `false` | *(Qdrant only.)* Combines dense (semantic) + sparse (BM25 keyword) vectors via **RRF fusion** — improves recall for precise/rare-term queries (names, IDs, exact phrases). It's a query strategy, so it lives here rather than with the index settings. **Caveats:** ① needs the `fastembed` sparse encoder (`paperless-iq[qdrant-hybrid]` extra). ② 🔁 **Requires re-index** to build the sparse vectors. ③ **changes the meaning of the shown score** to relative min-max — see [the score caveat](#2-the-score-is-not-a-cosine-similarity--and-its-meaning-changes). |
| Keyword search language | `qdrant_sparse_language` | `auto` | *(Qdrant hybrid search only.)* Stop words and word stemming of the BM25 half. `auto` derives it from [`target_language`](#language) (English or native name, or ISO 639-1 code, e.g. `German`, `Deutsch`, `de`); if that is empty or has no stemmer (e.g. Japanese), **English** is used. Choose the language of your **documents**: set it explicitly if it differs from the output language. One language for the whole index. Values: `auto`, `arabic`, `danish`, `dutch`, `english`, `finnish`, `french`, `german`, `greek`, `hungarian`, `italian`, `norwegian`, `portuguese`, `romanian`, `russian`, `spanish`, `swedish`, `tamil` (no stop words), `turkish`. 🔁 **Requires re-index** when the effective language changes, also through `target_language`; saving in the web UI then asks for it. **Upgrading:** earlier versions always used English. If your effective language is not English, re-index once after the update. Env: `PIQ_QDRANT_SPARSE_LANGUAGE`. |

#### Amount fields

Nothing in Discovery uses the amounts yet; this setting prepares sums over documents.

**Detection** (while the setting is empty) takes, in this order:

1. `monetary` fields whose name means a total (Amount, Total, Invoice amount, Gross, Betrag, Gesamtbetrag, Rechnungsbetrag, Summe, Brutto and the French, Spanish, Italian and Japanese words),
2. and `float`, `integer` and `string` fields with such a name,
3. only without any of these: the `monetary` field, if there is exactly one that does not mean a part. Not if a left-out `monetary` name may still be the total ("Total incl. 20% VAT"): then the field has to be chosen.

Every word of a name must be known, so "Gross weight" is not taken. Names that mean a part (tax, VAT, net, discount, deposit, fee …) are never detected. With several monetary fields and no telling name nothing is detected: choose the field. A chosen field that was deleted in Paperless is ignored and shown; if none is left, there is no amount field, detection does not take over.

**Reading values:** `monetary` is `EUR123.45`, or `123.45` with the field's default currency. Numbers have no currency. In text fields `1.234,56 €`, `1,234.56`, `EUR 12,50`, `CHF 1'234.50` and `-5,00` are read; `€` is EUR, `£` is GBP, a code of three capital letters counts as it is, other symbols (`$`, `¥`) mean an unknown currency. A number that can be read in two ways (`1.234`, `1,234`) is not guessed, and neither is `12,-`. Sums are kept per currency, unknown being one of its own.

### Re-ranking

After vector search, re-score `(query, passage)` pairs to **significantly improve
precision**. This is the real lever for relevance quality (more so than `min_score`).
Ships **OFF**. Adds latency proportional to the number of candidates × passage length.

| Setting | Key | Default | Notes & caveats |
|---------|-----|---------|-----------------|
| Enable re-ranking | `rerank_enabled` | `false` | Master switch. When on, the reranker's score **overrides** the vector/fusion score everywhere. |
| Reranker | `rerank_method` | `llm` | See method comparison below. |
| Re-rank top K | `rerank_top_k` | `20` | Minimum number of candidates passed to the reranker; `top_n × search_overfetch_multiplier` (Discovery also `4 × discovery_top_n`) if that is larger. Higher = better recall before reranking, more reranker latency. A filtered Discovery question can rerank twice (filtered, then the fill-up). `llm` method: the reply is limited in length and may be cut off above roughly `120` passages; every passage then gets `0.5`. This also applies to `/api/search` (`top_n` above about `24` with the default multiplier). |
| Model | `rerank_model` | `BAAI/bge-reranker-v2-m3` | HuggingFace ID (for `local`), Bedrock model ID/ARN (for `api`), or the model name the rerank server expects (for `cohere_api`). The default is multilingual (~560 MB, downloaded on first use). **TEI ignores this field** — it serves whichever model it was started with. |
| Rerank endpoint | `rerank_base_url` | *(empty)* | Base URL of the rerank server, **without** the path — Paperless IQ appends `/v1/rerank` for `cohere_api` and `/rerank` for `tei`. Required for both HTTP methods; empty falls back to the OpenAI base URL when the LLM provider is OpenAI. |
| Rerank API key | `rerank_api_key` | *(empty)* | Sent as a `Bearer` token. Empty = reuse the LLM API key (OpenAI/Anthropic only), or send none at all. Self-hosted vLLM and TEI usually need no key. |

**Method comparison:**

| Method | Dependencies | Cost / latency profile | Caveats |
|--------|--------------|------------------------|---------|
| `llm` (your chat LLM, listwise) | None — reuses LLM creds | One extra LLM call per query | Scores are quantised to `rating/10`. Cheapest to operate; recommended default. **If automation is on**, every suggestion also reranks → extra LLM load. |
| `local` (in-process cross-encoder) | `paperless-iq[rerank-local]` (sentence-transformers + torch) | **CPU-bound and heavy** | ⚠️ The model is **CPU-only here** and saturates all cores. A single shared instance is used by Discovery *and* the automation loop; inference is now **serialised** and the model is **loaded once** ([`rerankers.py`](../backend/rerankers.py)), but on a busy box it still adds seconds per query. The image bundles a **CPU-only torch** build (`PIQ_EXTRAS` includes `rerank-local`) — see [Environment variables](#environment-variables-not-in-the-ui). First use downloads the weights into `HF_HOME` (persisted). |
| `api` (Amazon Bedrock Rerank) | Bedrock as the LLM provider | Per-call AWS cost | Requires `llm_provider = bedrock`. Enter a Bedrock rerank model ID/ARN (e.g. `amazon.rerank-v1:0`, `cohere.rerank-v3-5:0`). |
| `cohere_api` (rerank API) | A reachable rerank endpoint | One HTTP call per query | Speaks the **Cohere rerank format**, which Cohere, Jina, **vLLM** and Infinity all share: `POST {base}/v1/rerank`. The best option for a self-hosted GPU reranker — no local CPU cost, no torch dependency. |
| `tei` (Hugging Face TEI) | A reachable TEI endpoint | One HTTP call per query | Text Embeddings Inference is **not** Cohere-compatible despite often being described as such — it uses `POST {base}/rerank` with a different body and a bare-array response. Pick this rather than `cohere_api` for a TEI server, or every request will fail. A TEI server takes 32 passages per request by default (`--max-client-batch-size`); Discovery sends `4 ×` [`discovery_top_n`](#similarity-search-tuning), so raise the limit if that value is above `8`. |

---

## Metadata Rules

### Analysis defaults

| Setting | Key | Default | Notes & caveats |
|---------|-----|---------|-----------------|
| Default analysis mode | `default_analysis_mode` | `ocr` | `ocr` = send the existing OCR text (fast, cheap). `full_document` = send the rendered document (vision models; higher quality, higher cost). |
| Per-doctype analysis mode | `per_doctype_analysis_mode` | `{}` | Override the mode per document type (id → `ocr`/`full_document`). |
| Context window (chars) | `context_window_chars` | `128000` | Max characters of document text sent to the LLM; a longer text is **truncated**, keeping its first 70 % and last 30 %. Keep well below your model's context window: instructions and entity lists come on top. |
| Vision page warning | `vision_max_pages_warning` | `5` | When `full_document` is used and a doc exceeds this page count, the UI warns (Keep / Limit / Cancel) before incurring vision cost. |

### Smart entity selection

Hybrid strategy for suggesting tags/correspondents/types: vector similarity to past
documents, with a frequency-based fallback. The document being analyzed never counts as
one of its own similar documents. Similar documents are searched with the first three chunks
of its text (sender, subject), split by the [Chunking](#chunking-all-backends) settings, so
each analysis makes up to three query embedding calls.

The prompt lists those documents, most similar first, as examples (title, correspondent,
document type, tags, storage path, date, custom fields) with vote counts such as
`Correspondent Example Ltd: 7 of 10`. **Their titles and custom field values therefore reach the
LLM and are stored with the suggestion's prompt.** Storage path and date are missing for
documents indexed before these fields were stored, until you run the metadata backfill.

| Setting | Key | Default | Notes & caveats |
|---------|-----|---------|-----------------|
| Smart entity selection | `smart_entity_selection` | `true` | When off, all entities are sent, most used first. |
| Similar documents to consider | `similar_docs_count` | `10` | How many similar docs feed entity suggestions. Also one factor in the HNSW `ef` validation. |
| Minimum similarity of examples | `similar_docs_min_score` | `0.0` (off) | Similar documents scoring below this `[0,1]` dense score are neither shown as examples nor contribute entities; if none is left, only the fallback entities are offered (none with a fallback count of 0). The score is `(cosine + 1) / 2`, so unrelated text is about `0.5`, and the useful value depends on the embedding model: compare runs of the [suggestion evaluation](Document-Analysis). With Qdrant hybrid search, a value above 0 makes this search dense only. Env: `PIQ_SIMILAR_DOCS_MIN_SCORE`. |
| Frequency fallback count | `frequency_fallback_count` | `20` | The N most used tags, correspondents and document types (by Paperless document count), offered in addition to those of the similar documents. |

### Creation policies

| Setting | Key | Default | Notes & caveats |
|---------|-----|---------|-----------------|
| Tag policy | `tag_creation_policy` | `existing_only` | `existing_only` = only existing tags; a near spelling is assigned to the existing one. `allow_new` = LLM may propose new ones. |
| Correspondent policy | `correspondent_creation_policy` | `existing_only` | As above, for correspondents. Also matches short and full names ("Example" ↔ "Example Insurance Ltd."). A short name can belong to a different organisation with the same first words, and auto-apply writes the match without review. |
| Document-type policy | `doctype_creation_policy` | `existing_only` | As above, for document types. |
| Storage-path policy | `storage_path_creation_policy` | `existing_only` | As above, for storage paths. |

---

## Prompts & Fields

| Setting | Key | Default | Notes & caveats |
|---------|-----|---------|-----------------|
| Global prompt template | `global_prompt_template` | built-in classifier prompt | The instruction that opens the analysis prompt; context and document text follow. See [Prompt templates](Document-Analysis#prompt-templates). |
| Per-field prompt templates | `per_field_prompt_templates` | `{}` | Override the prompt for a specific field. |
| Per-doctype prompt templates | `per_doctype_prompt_templates` | `{}` | Override the prompt per document type. |
| Discovery system prompt | `discovery_system_prompt` | `null` (built-in default) | The system prompt body for the Discovery (RAG) answer. The passages in the context are labelled `[1a]`, `[1b]`, `[2a]` (document and passage); ask for these labels to get [passage citations](Discovery#citations-and-sources). The built-in prompt does. |
| Field descriptions | `field_descriptions` | `{}` | Per-field instructions telling the LLM how to populate each metadata field. |

---

## Automation

The background loop that analyses (and optionally applies metadata to) incoming
documents.

| Setting | Key | Default | Notes & caveats |
|---------|-----|---------|-----------------|
| Automation enabled | `automation_enabled` | `false` | Master switch for the background loop. **Caveat:** when on, it continuously runs analysis *and* embedding/entity search — which means it also exercises the reranker continuously. With `rerank_method = local` this keeps the CPU busy and can starve interactive Discovery. |
| Inbox tag | `inbox_tag_id` | `null` | The tag that marks "needs processing." Documents with it are picked up; suggestions exclude already-tagged (reviewed) docs. |
| Auto-apply | `auto_apply` | `false` | When on, the suggestions of the poller/scheduler that pass `auto_apply_scope` are **approved automatically and immediately**, and entities allowed by the creation policies are created in Paperless at that moment (audited as `change_source=automation`). Off = suggestions wait in the queue for human approval, and nothing is created until you approve. |
| Suggestions to apply | `auto_apply_scope` | `confident` | Only relevant while auto-apply is on. `confident`: every field with a value must be rated `high` by the model, else the whole suggestion waits. `all`: ratings are not checked. With either value a suggestion without tags or with transcribed document text waits, and empty custom fields are not written. Env: `PIQ_AUTO_APPLY_SCOPE`. **Caveat:** the default also applies to existing installations, so more suggestions wait than before; `all` writes unsure values again. To see how often `high` is right on your documents, and how many pass `confident`, run the [suggestion eval](Document-Analysis.md#can-high-be-trusted). Details: [Auto-apply](Document-Analysis.md#auto-apply). |
| Poll interval (s) | `poll_interval_seconds` | `10` | How often the **inbox poller** checks for new documents. **Minimum 1** (validator-enforced). |
| Batch size | `batch_size` | `10` | Group size of a **scheduled** batch run, which processes all due documents. **Minimum 1** (validator-enforced). |
| Schedule (cron) | `schedule_cron` | `null` | Cron expression for **scheduled batch analysis** (separate from the always-on inbox poller). A real cron schedule (croniter) — e.g. `0 2 * * *` = 2 AM daily. Empty/null disables it. **Invalid expressions are rejected on save** (422). Edits apply within ~30s, no restart. |

---

## Library & Grooming

Vocabulary maintenance — entity descriptions, duplicate detection, and a similarity
**mismatch scan** that suggests tag/correspondent/type corrections. The whole feature
is **off by default** and gated behind a dedicated `can_groom` permission. The Library
page is hidden for everyone (admins included) until `grooming_enabled` is on. The scan
is **zero-LLM / zero-embed** (it reuses stored entity vectors); the only LLM spend is
description generation. See **D-42/D-22/D-23** for the design decisions.

| Setting | Key | Default | Notes & caveats |
|---------|-----|---------|-----------------|
| Enable grooming | `grooming_enabled` | `false` | Master switch. Off = Library page hidden, scheduled scans idle, analysis ignores descriptions and exclusions. On = the analysis prompt lists each offered tag, correspondent and document type with its description (cut to 120 characters) and does not offer excluded ones or the inbox tag. Descriptions make the prompt longer and are sent to the LLM; generated ones are based on document contents and can be read in the stored prompt by anyone with queue access. |
| Entity types | `grooming_entity_types` | `["tag","correspondent","document_type"]` | Which entity kinds the Library manages. |
| Dedup — name threshold | `grooming_dedup_name_threshold` | `0.85` | `[0,1]` fuzzy-name similarity to flag a name-duplicate pair (LLM-free). Short and full correspondent names are paired regardless. |
| Dedup — embedding threshold | `grooming_dedup_embed_threshold` | `0.90` | `[0,1]` cosine between **entity** vectors to flag a semantic-duplicate pair. Only fires for entities that have a generated description (hence an embedding). |
| Description — sample docs | `grooming_desc_sample_docs` | `5` | How many representative documents are sampled to generate an entity's description. |
| Description — snippet chars | `grooming_desc_snippet_chars` | `300` | Characters of content per sampled doc included in the generation prompt. |
| Scan — add threshold | `grooming_add_threshold` | `0.80` | Doc similarity at/above which the scan suggests **adding** the entity. **Must be > remove threshold** (validator-enforced — the dead band between them is the hysteresis that prevents flip-flopping). |
| Scan — remove threshold | `grooming_remove_threshold` | `0.35` | An assigned tag is suggested for **removal** (correspondent and document type: replace or needs decision) when the document's best passage scores below this. |
| Scan — remove percentile | `grooming_remove_percentile` | `10` | Cohort rule: a document in the bottom N% of the documents with the same entity is also flagged, but only if it scores clearly below the rest (at least 0.05 under the median, more in a widely spread cohort). `0` switches the rule off. Needs ≥10 indexed documents. On ChromaDB it applies to correspondents and document types, not tags (D-66). |
| Scan — min supporting chunks | `grooming_min_supporting_chunks` | `2` | An **add** needs at least this many chunks above the add threshold — one lucky chunk isn't enough. |
| Scan — top-K | `grooming_scan_top_k` | `100` | Chunks retrieved per entity vector query when looking for documents to **add**. Documents that already carry the entity are all scored regardless. |
| Scan — max suggestions / run | `grooming_max_suggestions_per_scan` | `50` | Hard cap on documents enqueued per scan, highest `|score − threshold|` first — protects the queue from flooding on the first scan of a large corpus. |
| Scan schedule (cron) | `grooming_scan_cron` | `null` | Cron for **scheduled** scans (croniter; e.g. `0 3 * * *`). Empty/null = manual-only (Library → Scan → *Scan now*). Invalid expressions rejected on save. **Scheduled scans are incremental** — only entities that are new, whose description changed, or whose documents were re-embedded since their last scan (content drift) are re-examined; the manual *Scan now* is always a full scan. The scan is **hard-disabled on the `bedrock_kb` backend** (no vector queries) and skips while the embed circuit breaker is open. |
| Re-suggest after (days) | `grooming_resuggest_after_days` | `0` | `0` = a rejected suggestion is **never** re-suggested (rejection = permanent answer, D-23). `>0` = a dismissal expires after N days and may resurface. |

> **Dry run first.** Embedding-model and corpus differences make universal thresholds
> impossible. Use **Library → Scan → Dry run** to preview scored candidates without
> enqueueing, and tune `grooming_add_threshold` / `grooming_remove_threshold` against
> your actual data before turning on a scheduled scan.

---

## Access Control

| Setting | Key | Default | Notes & caveats |
|---------|-----|---------|-----------------|
| Sync NGX admins | `sync_ng_admins` | `true` | Paperless NGX superusers/staff automatically get full Paperless IQ access. Per-user permissions (`can_access`, `can_view_queue`, `can_approve`, `can_analyze`, `can_discover`, `can_settings`, `can_groom`) are managed in this tab's user list, not in this config blob. `can_groom` is additionally gated by `grooming_enabled` — even an admin can't see the Library when grooming is off. |

> Authentication is **required**: Paperless IQ refuses to start unless `PAPERLESS_URL`
> (env) is set, because login validates against Paperless (there is no open mode — see
> **D-24**). The `PAPERLESS_TOKEN` lives **only** in the environment and never in the
> settings DB.

---

## Long-term Memory

| Setting | Key | Default | Notes & caveats |
|---------|-----|---------|-----------------|
| Memory enabled | `memory_enabled` | `true` | When on, relevant stored memories are retrieved and injected into Discovery answers (only those above a relevance threshold). Memory CRUD lives in the Memories tab. |

---

## Audit

| Setting | Key | Default | Notes & caveats |
|---------|-----|---------|-----------------|
| Audit retention (days) | `audit_retention_days` | `180` | How long change-history rows are kept. **Minimum 30** (validator-enforced). |

---

## Localization

| Setting | Key | Default | Notes & caveats |
|---------|-----|---------|-----------------|
| Target language | `target_language` | `null` | Forces the language of LLM-generated output (titles, Discovery answers). Empty = match the user's input language. Also the default [keyword search language](#similarity-search-tuning) of Qdrant hybrid search. |

---

## Appearance

Theme settings (Appearance tab). These are purely cosmetic and apply live.

| Key | Default | Notes |
|-----|---------|-------|
| `mantine_color` | `teal` | Mantine primary palette name. |
| `color_scheme` | `dark` | `light` / `dark` / `auto`. |
| `theme_primary_color` | `#1a7288` | Primary accent. |
| `theme_sidebar_from` / `theme_sidebar_to` | `#0a3344` / `#0e4458` | Sidebar gradient. |
| `theme_font` / `theme_font_size` | `Roboto` / `14px` | Base typography. |
| `theme_text_color` / `theme_bg_color` / `theme_card_color` | `#2d3239` / `#f8f9fb` / `#ffffff` | Core colours. |
| `theme_card_alt_hex` / `theme_card_alt_opacity` | `#1a7288` / `12` | Alternate card tint. |
| `theme_chip_color` | `""` | Empty = derive from `theme_primary_color`. |
| `theme_nav_icons` | `{}` | Per-nav-item icon overrides. |

---

## Environment variables (not in the UI)

These are set in `docker-compose.yml` / the container environment, **not** the settings
database. Several are deliberately kept out of the DB for security.

| Variable | Purpose | Caveats |
|----------|---------|---------|
| `PAPERLESS_URL` | Internal Paperless NGX address (Docker network). | **Required — the app refuses to start without it** (login validates against Paperless; there is no open mode, see D-24). |
| `PAPERLESS_TOKEN` | Paperless NGX API token. | **Environment only — never stored in the settings DB.** Required for Paperless operations; if absent the app still starts (auth enforced) but warns loudly that search/writes/indexing will fail. |
| `SECRET_KEY` | Fernet key for encrypting credentials. | Auto-generated on first run into `/data/.secret_key`. Set explicitly if you need to restore an encrypted DB backup after a volume loss. |
| `DATABASE_URL` | SQLite path. | Defaults to `/data/paperless_iq.db` in the volume. |
| `PIQ_VECTOR_STORE_BACKEND` | Overrides the vector backend at boot. | Optional; the UI setting normally governs this. |
| `PIQ_QDRANT_URL` | Qdrant URL override. | Defaults to the compose service DNS. |
| `PIQ_EXTRAS` | **Build arg** selecting optional dependency extras baked into the image. | Default `qdrant-hybrid,rerank-local`. Controls whether hybrid search (`fastembed`) and the local reranker (`sentence-transformers` + **CPU-only torch**) are installed. Set to `qdrant-hybrid` (or empty) for a leaner image. Changing it requires a rebuild. |
| `HF_HOME` | HuggingFace cache dir. | Set to `/data/hf-cache` so reranker/sparse-encoder weights are downloaded **once** and survive restarts. |

---

## Quick caveat index

- **"I raised Min Score but bad results still show / good ones disappeared."** → Without
  a reranker it compares an inflated `(cos+1)/2`, also in hybrid mode, where the shown
  score is *relative per query*. See [the score caveat](#2-the-score-is-not-a-cosine-similarity--and-its-meaning-changes). Use a **reranker** for real relevance gating.
- **"I changed chunk size / embedding model / hybrid / quantization and nothing changed."**
  → Those need a **re-index** (Settings → Access Control → Reindex all documents).
- **"Discovery hangs / is very slow."** → Likely `rerank_method = local` on a CPU box,
  especially with automation also running. Switch to `llm` rerank, or accept the latency.
- **"My image is huge (~6 GB)."** → A CUDA torch build. Ensure the CPU-only torch path is
  used (`PIQ_EXTRAS` + the Dockerfile CPU-wheel install); a correct build is ~1.7 GB.
- **"Search errors with a dimension mismatch."** → The embedding model changed after
  indexing. Re-index.


### Publishing the bank import status

Paperless IQ does not run the bank import; it only shows its status. The simplest way to provide one, if you already run Prometheus with node-exporter, is the textfile collector — let your import script write this file after every run (timestamps in Unix seconds):

```text
# /var/lib/node_exporter/textfile/firefly_import.prom
firefly_import_last_run_timestamp_seconds 1796700000
firefly_import_last_success_timestamp_seconds 1796700000
firefly_import_last_run_ok 1
firefly_import_last_run_imported 12
firefly_import_session_valid_until_seconds 1802000000
```

Without Prometheus, serve a JSON file with the same information from any web server Paperless IQ can reach:

```json
{"finished": "2026-03-01T06:00:00Z", "ok": true, "imported": 12, "errors": 0,
 "last_success": "2026-03-01T06:00:00Z", "consent_valid_until": "2026-05-30T12:00:00Z"}
```

The same metrics are a good basis for alerts in Grafana (e.g. `time() - firefly_import_last_success_timestamp_seconds > 36*3600` and `firefly_import_session_valid_until_seconds - time() < 14*86400`).

### Counterparty spellings

Firefly → Counterparties keeps, per expense/revenue account, the bank spellings that mean it. They are stored in the **notes of the Firefly account**, one per line, so Firefly stays the source of truth and any other text in the notes is kept:

```text
piq:alias VISA CORNER BAKERY 0815 MAIN ST
piq:pattern *Deliverio*
piq:exclude *Northgas Tools*
```

- `piq:alias` — an exact bank string. The Firefly Data Importer only matches exact strings, so import tooling that builds the importer's opposing-account mapping should read these lines (one SQL query over the `notes` table, `noteable_type = 'FireflyIII\Models\Account'`). Aliases are unique per account type: an expense account and a revenue account may share one, which lets tooling map outgoing and incoming payments of the same counterparty differently.
- `piq:pattern` / `piq:exclude` — case-insensitive wildcards (`*`, `?`, at least three fixed characters); an exception also blocks matches by spelling.
- **After the import**, an expense/revenue account without own spellings or patterns matches when its name equals a `piq:alias` of another account, a card-prefix variant of that account's name or aliases (case and extra spaces ignored), or matches its pattern. Same account type: it is merged into that account. Other type (refunds): it is merged into the account of its own type that has the owner's name, or renamed to that name if there is none. A same-type match wins over an other-type one and an exact spelling over a pattern; two targets of equal rank mean nothing happens. Your own accounts take no part.
- Renaming keeps the old name as an alias. Merging moves every booking, keeps the merged account's name and spellings as aliases, and deletes the merged account only once it is empty.
- Firefly allows 32,768 characters per account note — several hundred spellings per account.

### Post-import automation

Firefly → Automation holds two kinds of rules. Neither uses regular expressions — matching is plain text plus a fixed amount format, so a rule cannot slow the server down.

- **Description rules**: bookings whose text contains a marker get the text after it (optionally up to a second marker) as their description; the original can be kept in the notes. Example: `contains = purpose:`, `after = purpose:` turns `mandateref:…,purpose:Rent March` into `Rent March`.
- **Split rules**: a single withdrawal to one counterparty whose text matches a pattern such as `Principal {principal} Interest {interest}` is split into one part per placeholder, each with its own destination account (e.g. the loan account), category and tags. Placeholders must be separated by a word; the parts must add up exactly, otherwise the booking is listed as skipped. Amounts like `1.000,50` and `1,000.50` are both read.

Every change is logged with the booking as it was before and can be undone from the change list. A dry run (or the per-rule test) shows the changes without writing.
