# Paperless IQ — Technical Architecture

> This document is the authoritative reference for the system structure, module responsibilities, and key data flows. Update it when you add, remove, or significantly alter a subsystem.

---

## 1. System Overview

```mermaid
graph TD
    Browser["Browser — SPA\nReact 18 · TypeScript · Vite · TanStack Query · Mantine UI"]

    subgraph FastAPI["FastAPI Backend — Python 3.12 · SQLAlchemy 2 async · SQLite"]
        direction LR
        Analyzer["Document\nAnalyzer"]
        Discovery["Discovery\n& RAG"]
        Automation["Automation\nEngine"]
    end

    LLM["LLM Provider Layer\nOllama · Bedrock · Anthropic · OpenAI"]
    Storage["Storage\nSQLite (ORM) · ChromaDB / Qdrant (vectors)"]
    NGX["Paperless NGX\nREST API (token-authenticated)"]

    Browser -->|"HTTP / REST + SSE"| FastAPI
    Analyzer --> LLM
    Discovery --> LLM
    Automation --> LLM
    FastAPI <-->|"read / write"| Storage
    Analyzer -->|"GET /api/documents/"| NGX
    FastAPI -->|"PATCH /api/documents/"| NGX
```

---

## 2. Backend Modules

### `backend/main.py`
The FastAPI application entry-point. Contains:
- Logging setup, the `FastAPI` app and one `include_router` per router module; no route handlers or loops (D-33)
- `lifespan()` — startup/shutdown: **fail-closed auth guard** (refuse to start without `PAPERLESS_URL`, D-24), Alembic migrations, settings seed, launch of the background tasks
- The CORS, auth and rate-limit middleware

The settings instance `_settings_svc` lives in `settings_service.py`, so `main.py`, `permissions.py`, `indexing.py`, `scheduler.py`, `discovery/router.py`, `routers/grooming.py`, `routers/settings.py`, `routers/system.py` and `routers/users.py` share it.

### `backend/permissions.py`, `backend/frontend_static.py`, `backend/version.py`
- `permissions.py` — `require_perm(*perms)` (route dependency), `_check_can_access()` (base check of the auth middleware) and `_MODULE_PERMS` (permissions tied to a module switch)
- `frontend_static.py` — `mount_frontend(app)` serves the built SPA; call it after all routers, its route catches every path
- `version.py` — `_get_app_version()`

### `backend/routers/`
Each module exposes `make_router(require_perm)` (`documents.py` also takes the app, for its routes without a `Request`); `main.py` includes the router.
- `documents.py` — `/api/documents*` (list, tags, preview, page count, content update), `/api/analyze*`, `/api/ollama/vision-support` and `/api/paperless/*` (entity lists, connection test); `_paperless_list()` maps `PaperlessNGXClient.list_all` errors to HTTP responses
- `queue.py` — `/api/queue*` (enqueue, list, approve/reject, bulk, empty, re-analyze) and `/api/tracking/*`
- `grooming.py` — `/api/grooming/*` (entities, description generation, dedup, merge, mismatch scan), all behind `can_groom`
- `settings.py` — `GET`/`PUT /api/settings` (a save rebuilds providers, stores and the inbox poller), `/api/config/export` and `/import`, `/api/translate-prompt`, all behind `can_settings`; `/api/theme` needs no extra permission
- `users.py` — `/api/auth/login`, `/logout`, `/me` (login upserts the `user_permissions` row) and `/api/piq-users*` (own permissions; listing and editing need `can_settings`)
- `audit.py` — `/api/audit` (query) and `/api/audit/export` (`can_settings`)
- `system.py` — `/health`, `/api/version`, `/api/status`, `/api/reindex` and `/api/reindex/since`, `/api/vector/migrate`, `/api/webhook/register` and `/api/webhook/paperless`, `/api/embeddings/pending` and `/api/embeddings/refresh`

### `backend/indexing.py`
- `_background_index(paperless_client, vector_store, config, queue)` — embeds every processed document that is not in the store yet; `_heal_dim_mismatch()` resets the store first when the embedding dimension changed
- `_reindex_document(doc_id, vs, pc, queue)` — single-document re-index (webhook, reindex-since)
- `schedule_reembed()` / `_flush_dirty_reembeds` — deferred re-embedding chokepoint and flush (D-22); `_record_document_embed()` stamps `last_embedded_at` + writes an `embedded` audit event at every embed
- `_run_content_drift_reindex` / `_run_tag_drift_reindex` — weekly safety net (same `content_drift_reindex_days` setting): the first re-embeds documents whose Paperless `modified` is newer than `last_embedded_at`; the second re-embeds documents whose *current tags* no longer match `last_tag_ids_json` — bulk tag removals/deletions fire neither the webhook nor a `modified` bump, so they need their own full-scan check (D-22)

### `backend/scheduler.py`
All background loops; `lifespan()` creates the tasks.
- `_automation_loop(app, poll_interval)` — the **inbox poller** (continuous; processes every inbox-tagged document each poll)
- `_cron_loop(name, get_expr, run_job)` — generic **cron-driven** loop (croniter); re-reads its expression each tick so settings changes apply without a restart (D-02). Drives `_run_scheduler_batch` (`schedule_cron`), `_run_scheduled_grooming_scan` (`grooming_scan_cron`, incremental) and the Firefly jobs
- `_make_analysis_callbacks(app, session, label)` — the per-document analyse→enqueue→(auto-approve) closures shared by the poller and the batch job
- `_daily_reembed_loop`, `_content_drift_loop`, `_embed_health_monitor`, `_audit_cleanup_loop`
- `_session_expiry_loop(app)` — hourly: extracts memories from sessions older than 24 hours, then deletes them (see D-19)

### `backend/discovery/`
- `router.py` — `make_router(require_perm)`: `GET /api/search`, `POST /api/discover` (RAG chat), session close and the `/api/memories` CRUD, all behind `can_discover`; `main.py` includes it
- `service.py` — `_extract_memories_from_session(session, ...)` extracts and deduplicates memories; called from explicit session close (`router.py`) and from `_session_expiry_loop`
- `prompts.py` — the default Discovery system prompt (overridden by the `discovery_system_prompt` setting)

**Session management rule:**
- HTTP route handlers receive `session: AsyncSession = Depends(get_session)` — the session lifecycle is managed by FastAPI's dependency injection.
- Background tasks and lifespan code use `async with AsyncSessionLocal() as db` — they run outside a request context.
- Never use `AsyncSessionLocal()` inside a route handler and never use `Depends(get_session)` in a background task.

### `backend/app_state.py`
`AppState` (typed dataclass of the shared runtime objects and background tasks) and `get_app_state(app)`, a view on `app.state` (D-30).

### `backend/paperless_client.py`
`PaperlessNGXClient` — the Paperless NGX REST client (D-15). One connection pool, created in `lifespan()` and closed on shutdown. `get_document`, `get_document_ocr_text`, `get_document_bytes`, `get_document_preview`, `get_documents_page` / `count_documents` / `document_pages` (document queries), `user_pages`, `ping`, `list_workflows` / `save_workflow`, `patch_document`, `bulk_edit_documents`, `create_entity` / `delete_entity`, `list_all(entity, fields)` (follows pagination), `entity_pages` (raw items page by page), `list_entities` / `list_entities_with_map` / `list_custom_field_definitions` (uncached), `entity_maps()` (`id → name` including custom fields, cached 60 s; `refresh=True` skips the cache), `entity_maps_for(document)` (reloads them when the document uses an unknown ID). Non-2xx responses raise `httpx.HTTPStatusError`. The module functions `request_token` / `find_users_as` serve the login in `auth.py`: they run with the user's credentials and return the raw response.

### `backend/analyzer.py`
`DocumentAnalyzer` — the core intelligence pipeline.

Key responsibilities:
- `analyze(document_id)` — full pipeline: fetch metadata, build prompt, call LLM, parse JSON, apply creation policy, persist suggestion
- `_fetch_entity_context()` → `tuple[str, list[str], list[str], list[str]]` — fetches all tags / correspondents / document types from Paperless NGX in parallel, returns both the formatted prompt string and the raw lists (to avoid duplicate API calls in `_apply_creation_policy`)
- `_build_field_instructions()` — assembles per-field instruction text from `config.field_descriptions`
- `_apply_creation_policy(suggestion, …, all_tags, all_correspondents, all_document_types)` — accepts pre-fetched entity lists as keyword args to skip redundant API calls; falls back to fetching individually if not provided

**OCR vs full-document mode:**
OCR text is already included in the Paperless NGX `GET /api/documents/{id}/` metadata response (`content` field). The analyzer reuses `doc_meta["content"]` directly — it does **not** make a second `GET /api/documents/{id}/content/` call.

### `backend/providers/`
Four provider adapters that all implement `protocols.LLMProvider`:

| Module | Provider | Notes |
|--------|----------|-------|
| `ollama_provider.py` | Ollama | Single `AsyncClient` instance (singleton per provider object); request queue via `ollama_queue.py` |
| `bedrock.py` | Amazon Bedrock | Lazy boto3 runtime client; cached until `ExpiredTokenException`, then invalidated + retried once |
| `anthropic_provider.py` | Anthropic | Thin wrapper around `anthropic.AsyncAnthropic` |
| `openai_provider.py` | OpenAI | Thin wrapper around `openai.AsyncOpenAI` |

All blocking (boto3) calls use `loop.run_in_executor(None, fn)` with `asyncio.get_running_loop()`.

### `backend/protocols.py`
`LLMProvider`, `VectorStore`, and `Reranker` as `typing.Protocol` (structural subtyping). Implementations are not required to inherit from these — they just need to match the method signatures. This keeps the adapters decoupled.

### `backend/vectors/`
Three `VectorStore` implementations, one module each; the package exports the classes and the chunking defaults:

| Class | Backend | Notes |
|-------|---------|-------|
| `ChromaVectorStore` | ChromaDB (local disk, `/data/chroma`) | Default; HNSW configurable via `configuration=` API |
| `QdrantVectorStore` | Qdrant (self-hosted or Qdrant Cloud) | Async client (D-06); lazy collection bootstrap; `location=":memory:"` for tests |
| `BedrockKnowledgeBaseStore` | Amazon Bedrock Knowledge Base | Delegates embedding storage to managed KB; read-only query |

The Chroma and Qdrant stores share one retrieval pipeline in `base.py` (D-34). Each implements `_search(text | vector, limit, exclude_tag_id=, entity_filter=) -> list[Candidate]` plus its writes; `_EmbeddingBackedStore` builds `query`, `query_chunks`, `query_chunks_by_vector` and `query_similar_metadata` on top of it (rerank, min score, grouping per document, metadata aggregation). `Candidate` is one chunk hit with a score in [0,1]; `query_chunks` and `query_chunks_by_vector` return it. `base.py` also holds the shared write helpers `_build_embed_prefix` and `_build_base_meta`.

Chunking lives in `chunking.py`: `_chunk` → `_chunk_text` (char windows) or `_chunk_text_sentences` (sentence-aware packing).

`dump_points`/`load_points` on each store enables backend-agnostic migration without re-embedding.

### `backend/vector_factory.py`
`make_vector_store(config, embed_provider, concurrency, providers)` — single construction point for all three backends. Wires search-tuning knobs (overfetch, min-score, chunking, HNSW, reranker) consistently. Never construct a store class directly in `main.py` (see D-20).

### `backend/rerankers.py`
`Reranker` implementations wired into the shared query post-processing path:
- `LLMReranker` — listwise prompt to the configured chat provider; no new deps
- `LocalCrossEncoderReranker` — sentence-transformers cross-encoder; **optional** dep (`pip install 'paperless-iq[rerank-local]'`); torch imported lazily on first call
- `BedrockReranker` — Bedrock Rerank API; reuses existing Bedrock credentials

`build_reranker(config, providers)` factory; ships disabled (`rerank_enabled=False`).

### `backend/vector_migrate.py`
`migrate_embeddings(src, dst)` / `migrate_memories(src, dst)` — copies stored vectors from one backend to another without re-embedding. Used by the settings-reload auto-migration and by `POST /api/vector/migrate`.

### `backend/memory_store.py`
`MemoryStore` base (shared `find_similar` + `SIMILARITY_THRESHOLD = 0.88`). Two backends:
- `ChromaMemoryStore` — default, co-located with the document store on disk
- `QdrantMemoryStore` — uses the same Qdrant client as `QdrantVectorStore`

`make_memory_store(config, provider)` factory selects the backend matching `vector_store_backend`.

### `backend/grooming.py`
`GroomingService` — all Library/vocabulary-maintenance operations, instantiated per request via the `_grooming_svc()` dependency (and standalone for the scheduled scan). Covers:
- **Entity sync** from Paperless + lazy description rows (`sync_and_list_entities`, `update_entity`)
- **Descriptions** — single + bulk LLM generation (`_generate_one`, `start_bulk_generate`); the only LLM spend in grooming
- **Entity embedding** — `_embed_entity_row` stores the vector as JSON on the row (D-21), not in a collection
- **Dedup** — name + embedding candidate clusters via transitive closure (`get_dedup_candidates`), `merge_entities` (Paperless bulk edit + audit rows + loser deletion)
- **Mismatch scan** — `collect_scan_candidates` (zero-LLM/zero-embed: entity vector → `query_chunks_by_vector` → classify with hysteresis), `run_scan_dry` (calibration preview), `start_scan`/`_scan_bg` (background, capped enqueue, dismissal memory). Pure classification helpers (`classify_tag_entity`, `classify_single_valued_entity`, `compute_cohort_percentiles`) are module-level and unit-tested.

Module-level `_generate_lock` / `_scan_lock` (plain `asyncio.Lock`s — single-process app) serialise the two background operations; status dicts back the polled `/status` endpoints.

### `backend/orm_models.py`
SQLAlchemy 2 ORM declarations. Nine tables:

| Table | Purpose |
|-------|---------|
| `suggestions` | Pending / approved / rejected metadata suggestions (incl. `evidence_json` for grooming scans) |
| `audit_log` | Field-level change history |
| `document_tracking` | Documents seen by the inbox monitor (first seen, last analyzed, `reembed_dirty_since` (pending deferred re-embed), `last_embedded_at` (vector last refreshed; drives content-drift reindex), `last_tag_ids_json` (tag IDs embedded last time; drives tag-drift reindex)) |
| `settings` | Single-row JSON blob for `PaperlessIQConfig` |
| `conversation_sessions` | Discovery chat sessions (verbatim turns + rolling summary) |
| `user_memories` | Long-term memory facts |
| `user_permissions` | Per-user access-control flags incl. `can_groom`; created/updated at every login |
| `entity_descriptions` | Per-entity description + embedding vector (JSON) + scan bookkeeping (D-21) |
| `grooming_dismissals` | Permanent rejection memory for dedup pairs and scan actions (D-23) |

Schema changes are applied by **Alembic** (`backend/alembic/`) at startup — `_run_alembic_migrations()` self-heals pre-Alembic and stale-revision databases by stamping the live-schema baseline before upgrading.

### `backend/models.py`
Pydantic v2 models. Separate from ORM models — the API serialises Pydantic, persistence uses ORM. Mapping is explicit (`from_attributes=True`).

### `backend/settings_service.py`
Loads `PaperlessIQConfig` from the database; falls back to `PIQ_*` env vars on first run. After the first UI save the database value is canonical. Credentials are Fernet-encrypted before storage (via `providers/encryption.py` + `SECRET_KEY`).

### `backend/approval_queue.py` / `backend/inbox_monitor.py`
`ApprovalQueue` — methods to list, approve, reject, and bulk-action suggestions, handling entity creation when `allow_new` policies are active.
`InboxMonitor` — fetches documents tagged with the inbox tag that haven't been seen before.

### `backend/firefly/` (optional module, D-28)
Firefly III integration, off unless `firefly_enabled`. `client.py` — async Firefly III API client (`httpx`, base URL + Personal Access Token, pagination, error mapping that never echoes the token; `put_group` enforces `group_title` for multi-split updates). `orders.py` — pure export parsers (`PARSERS` registry; first: Amazon Order History Reporter items CSV), order-id normalisation (`-`/`.`), money parsing to `Decimal`. `service.py` — shop profiles, uploads (sha256 no-op on re-upload, per-item dedup key) and order summary; tables `firefly_shop_profiles` / `firefly_uploads` / `firefly_order_items` (migration 006, deletes are explicit because SQLite does not enforce `ON DELETE CASCADE` here). Uploads are sent as JSON text (≤ 5 MB), not multipart, so no form-parsing dependency is needed. Matching (read-only towards Firefly): `matcher.py` parses Firefly groups (order numbers from description/notes, local booking date in `firefly_timezone`) and groups orders ↔ debits that reference each other; `splitter.py` distributes debits over order lines (largest-remainder rounding, so splits always sum exactly; exact subset-sum for split and partial shipments, proportional fallback with a deviation code); `mapping.py` resolves categories (`asin` → longest `shop_category_prefix` → `keyword` rule, optional LLM fallback constrained to existing Firefly categories via `output_schema`); `proposals.py` runs it all and upserts `firefly_proposals` (one per Firefly group; only `pending` rows are recomputed or removed). Rules live in `firefly_category_rules` (migration 007). `review.py` (Steps 5–6): split edits on pending proposals (remembering the rule's suggestion), status changes approve / reject / reset (approving turns edited splits into `learned` ASIN rules; proposals with an uncategorised split cannot be approved), random sample for bulk approval (5 %, min 10, max 30, `secrets.SystemRandom`; more than one corrected sample proposal stops it and reports the responsible rules), and the only two Firefly writes: **apply** (re-reads the group, refuses if it changed since matching, stores the full group as `original_json`, then one `PUT` that updates the existing journal in place — keeping `external_id`/import hash so the bank importer still sees a duplicate — and adds one split per further item, tags `{prefix}:split` + `{prefix}:{shop}`, `apply_rules`/`fire_webhooks` false) and **revert** (`PUT` with only the original journal and its original fields; Firefly's `GroupUpdateService` deletes journals missing from the request). Both run one group at a time in the module's single background job slot (`JobRunner`, shared with matching) and write an audit-log event (`firefly_apply`, `firefly_revert`, `…_failed`, `firefly_approve` …). The run is a background task (`JobRunner` in `routes/context.py`, own session per D-05, one run at a time). `router.py` — `make_router(get_config, require_perm, get_llm)`, mounted under `/api/firefly`; module routes require `firefly_enabled` (404 otherwise) and `can_firefly` (migration 005). It only composes `routes/`, one module per area, each with its request models and a `register(router, ctx)`; the call order is the route registration order. `routes/context.py` holds what they share: `FireflyContext` (created once per `make_router` call: injected dependencies, job slot, caches, category/account/budget-rule helpers) and `client_from_config`, which route modules call as `context.client_from_config` so tests patch one place. Approving also learns `shop_category_prefix` rules: a shop category path corrected at least twice, always to the same category, becomes a `learned` prefix rule (manual rules are never changed). `firefly_rematch_cron` re-runs matching through the job slot (rules only, no LLM). `counterparties.py` (Step 8): counterparty → category/tags mapping kept **in Firefly** as one rule group (`firefly_counterparty_group`), one rule per (category, tags) with triggers `has_no_category` + `account_id` (strict; ID lists chunked to the 255-character trigger limit as `(1)`, `(2)` …). Writes are diff-based (create/update/delete only what changed, serialised by a lock); rules of another shape in the group are reported as foreign and never touched. Accounts deliberately left without a rule are the only thing stored in PIQ (`firefly_counterparty_ignores`, migration 008). A one-time CSV import replaces the mapping after a dry run; *apply to existing bookings* uses Firefly's rule-group `test` (count) and `trigger` endpoints. A single account's existing bookings are backfilled separately (D-29): saving a rule returns the number of its uncategorised bookings (`uncategorised`), and `POST /counterparties/{id}/backfill` (confirmed category, optional journal ids) writes category and tags through `uncategorised.py`, adds an audit entry and runs the budget rules; 409 if the rule's category changed. `uncategorised.py` (Step 9): withdrawals/deposits without a category, suggestions from the counterparty rules or (on request, `firefly_llm_fallback`) the LLM, bulk categorise that re-reads each group and only sets the category of still-uncategorised listed journals (journals are listed by id so none is dropped, `apply_rules` false), optional *remember as counterparty rule*; new counterparties = active accounts used recently with neither rule nor ignore mark. `importer_status.py` (Step 10): status from a JSON document or one Prometheus instant query for the `<prefix>*` textfile metrics (no redirects, 64 KB cap, whitelisted fields, metric prefix validated, consent/failed/stale warnings). `aliases.py` (Step 11): canonical counterparties — `piq:alias` / `piq:pattern` / `piq:exclude` lines in the Firefly account notes (rest of the notes kept, 32 KB limit checked; aliases unique per account type), rename (old name becomes an alias), duplicate suggestions (`normkey`: card prefixes, legal forms, order numbers, umlauts; short keys only on whole words), matching after the import (`plan_matches`: merges and renames by alias, card-prefix variant or pattern, also across expense/revenue; D-32), and merge (re-reads the source's groups, re-targets only the source side of each split by journal id, folds spellings and the counterparty rule into the target, deletes the source only when Firefly reports it empty); merges run in the job slot, on demand or as part of the automation. A merge categorises nothing; its job stats list, per target with a rule, the moved bookings without category (`backfill`) for the UI to offer, including those moved before a failure. Own asset/liability accounts carry aliases only (unique across all types); card prefixes are the Firefly user preference `piq_card_prefixes`. `automation.py` (Step 12): description and split rules (`firefly_automation_rules`, migration 009) without user regexes — split templates compile to literal text plus a fixed amount group, placeholders separated by a letter, at most six; every write is logged with the original group (`firefly_automation_log`) for undo; the pipeline (descriptions → re-run rule groups → splits → optional spelling/pattern merge and rename) runs in the job slot, as a dry run, on demand or via `firefly_automation_cron`. Order import (`orders.py`): columns detected by alias names (unit or total price, `;`/`,`), otherwise the upload returns the header and the UI asks for a `column_map`; import errors carry a code for translation. All writes add audit events (`firefly_counterparty`, `firefly_categorise`). Frontend: `pages/FireflyPage.tsx` (tabs Shop orders / Proposals / Item rules / Counterparties / Review / Automation / Status), settings tab `pages/settings/FireflyTab.tsx`. User guide: `docs/Firefly.md`.

### Infrastructure and helper modules
- `background.py`: `spawn(coro)` starts a fire-and-forget task, keeps a reference to it and logs what it did not handle
- `database.py`: async SQLAlchemy engine, `AsyncSessionLocal`, the `get_session` dependency and the ORM `Base`
- `db_migrate.py`: `run_migrations()`, the Alembic upgrade run at startup
- `auth.py`: signed session tokens, login rate limit, webhook secret check, Paperless-ngx admin check (see §6)
- `keystore.py`: `get_machine_key()`; the `SECRET_KEY` env var, else a key generated once in `/data/.secret_key`
- `audit_log.py`: `AuditLogService` records, queries, exports and cleans up audit entries
- `rate_limiter.py`: in-memory token bucket per client IP, applied by a middleware in `main.py`
- `provider_registry.py`: `build_providers()` / `ProviderRegistry`, one provider per role (`llm`, `embed`, `rerank`)
- `ollama_queue.py`: priority queue that serialises Ollama requests
- `manual_analysis.py`: `ManualAnalysisService`, single-document analysis with per-run provider/model overrides
- `pdf_utils.py`: PDF page count and page rendering (`pypdfium2`)
- `translation.py`: `TranslationService` (LLM translation with a disk cache); currently only tests import it

---

## 3. Frontend Structure

```
frontend/src/
├── api.ts                   # All API calls (single module, typed return values)
├── test/                    # vitest setup + render helper; tests are *.test.tsx next to the code
├── i18n.ts                  # react-i18next init (LanguageDetector → localStorage "piq_lang")
├── locales/{en,de,fr,es,it,ja}/translation.json  # Translation resources (single namespace)
├── App.tsx                  # Router, layout, nav sidebar; fetches + applies permissions
├── ThemeProvider.tsx        # MantineProvider + createTheme driven by /api/theme settings
├── main.tsx                 # React root
│
├── components/
│   └── MarkdownText.tsx      # renderInline + MarkdownText component + Source type
│                             # Used by DiscoveryPage for LLM answer rendering
│
├── pages/
│   ├── LoginPage.tsx
│   ├── ManualPage.tsx        # On-demand document analysis
│   ├── QueuePage.tsx         # Approval queue
│   ├── ProcessingPage.tsx    # Status panel (monitoring only — no maintenance actions)
│   ├── AuditPage.tsx
│   ├── DiscoveryPage.tsx     # RAG chat interface
│   ├── SettingsPage.tsx      # Orchestrator — all state + handleSubmit
│   └── settings/
│       ├── constants.ts      # METADATA_FIELDS · LLM_MODEL_DEFAULTS · EMBED_MODEL_DEFAULTS
│       ├── ConnectionTab.tsx
│       ├── AIProviderTab.tsx
│       ├── PromptsFieldsTab.tsx
│       ├── MetadataRulesTab.tsx
│       ├── AutomationTab.tsx
│       ├── AppearanceTab.tsx
│       ├── MemoriesTab.tsx
│       ├── FireflyTab.tsx
│       ├── GroomingTab.tsx
│       └── AccessControlTab.tsx  # User permissions table + maintenance actions (reindex, reset)
│
├── AutocompleteInput.tsx     # Reusable tag autocomplete
├── CfNameEditor.tsx          # Custom field name inline editor
├── StatusPanel.tsx           # Background task status widget
└── TagInput.tsx              # Tag chip input
```

### SettingsPage pattern (orchestrator + tab components)

`SettingsPage.tsx` owns **all** state, effects, mutations, and the `handleSubmit` form handler. It renders the active tab component as a pure display tree, passing values and setters as props.

Tab components (`settings/*.tsx`):
- Are **pure display** — no `useQuery`, no `useMutation`, no API calls. Exceptions:
  - `MemoriesTab` owns its fire-and-forget memory CRUD (lifting would require 4+ extra callback props for trivial state)
  - `AccessControlTab` owns its `/api/piq-users` CRUD and maintenance action calls (same reasoning; these don't feed into `handleSubmit`)
  - `FireflyTab` queries the Firefly rule groups; `PromptsFieldsTab` calls the prompt translation
- Receive props via explicit TypeScript `interface Props`
- **Never** define constants that are also needed by `SettingsPage` — put shared constants in `constants.ts`

### State management
- TanStack Query for server state (settings, tags, custom fields, logos)
- `useState` for all form/UI state that needs to survive tab switches (the form is a single `<form>` element wrapping all tab views; switching tabs shows/hides — not unmounts — the content)
- Permissions are fetched once in `App.tsx` from `GET /api/piq-users/me` after login and applied there as page-level gating (`canViewPage` controls which nav items + pages render)
- No Redux or Zustand — the query cache + local component state is sufficient

### Internationalisation (react-i18next)
- `i18n.ts` initialises **react-i18next** with `i18next-browser-languagedetector`. Resources are the per-language JSON files under `locales/<lang>/translation.json` (single `translation` namespace, 6 languages, identical key sets).
- Components consume strings via the `useTranslation()` hook (`const { t } = useTranslation()`) — never a module-level `t` import. Interpolation uses single braces (`t("key", { name })`) via `interpolation: { prefix: "{", suffix: "}" }`.
- Language is **client-side only**: the detector reads/writes localStorage key `piq_lang` (falls back to browser locale, then `en`). There is no backend language field — switching via `i18n.changeLanguage` re-renders live, no reload, no API round-trip.
- Adding a string means adding the key to **all 6** locale files; `npm run check:i18n` (`scripts/check-i18n.mjs`) enforces key parity in CI.

---

## 4. Data Flows

### 4.1 Metadata analysis pipeline

```mermaid
flowchart TD
    Poll["InboxMonitor.poll()"] --> Analyze["DocumentAnalyzer.analyze(doc_id)"]
    Analyze --> Fetch["GET /api/documents/{id}/\nmetadata + OCR content — single call"]
    Analyze --> Entity["_fetch_entity_context()\ntags · correspondents · types — parallel"]
    Analyze --> Fields["_build_field_instructions()"]
    Fetch & Entity & Fields --> Prompt["Assemble prompt"]
    Prompt --> LLM["LLMProvider.complete(prompt)"]
    LLM --> Parse["Parse JSON → MetadataSuggestion"]
    Parse --> Policy["_apply_creation_policy()\nreuses pre-fetched lists — no extra API calls"]
    Policy --> DB[("INSERT suggestions")]
    DB --> Queue["QueuePage"]

    Queue --> Approve{"User approves"}
    Approve --> Write["PATCH /api/documents/{id}/\nwrite metadata to Paperless NGX"]
    Approve --> Audit[("INSERT audit_log\none row per changed field")]
    Approve --> Status[("UPDATE suggestions.status = 'approved'")]
```

### 4.2 Discovery conversation

**Per-question flow:**

```mermaid
flowchart TD
    Ask["POST /api/discover\n{question, session_id?}"] --> Session["get_or_create ConversationSession"]
    Session --> History{"Has prior\nhistory?"}
    History -->|Yes| Reform["LLM reformulates question\n→ standalone search query"]
    History -->|No| Search
    Reform --> Search["VectorStore.query()\n→ source chunks"]
    Session --> Memories["MemoryStore.find_relevant()\n→ inject into system prompt"]
    Memories & Search --> Chat["LLMProvider.chat()\nsystem prompt + history turns + fresh context"]
    Chat --> Return["Return {answer, sources[]}"]
    Return --> Append["Append turn to session.turns"]
    Append --> Window{"len(turns) > 8?"}
    Window -->|Yes| Compress["LLM compresses oldest turns\n→ session.summary"]
    Window -->|No| Done["Done"]
```

**On session close — memory extraction:**

```mermaid
flowchart TD
    Close["Session closed"] --> Extract["LLM extracts memorable facts\nfrom full conversation"]
    Extract --> Loop["For each fact"]
    Loop --> Similar{"MemoryStore.find_similar()\ncosine distance ≤ 0.08?"}
    Similar -->|Duplicate| Update[("UPDATE user_memories\n+ Chroma upsert")]
    Similar -->|New| Insert[("INSERT user_memories\n+ Chroma upsert")]
```

### 4.3 Settings save (frontend → backend)
The form collects state from all tabs into a single `values` dict:
1. Starts from the current full server settings (`{...s}`) so hidden-tab values are not lost
2. Overlays the `FormData` fields of all mounted tabs (all of them shortly after load); a few switches are read only while their tab is active
3. Merges React-state-owned values (theme, prompt text, field descriptions, Bedrock fields) explicitly
4. Sends `PUT /api/settings` with the merged dict

This means every save is a full replacement — the backend receives the complete config, not a patch.

---

## 5. Async Patterns

- All `asyncio.get_event_loop()` calls have been replaced with `asyncio.get_running_loop()`. Do not re-introduce `get_event_loop()`.
- Blocking calls (boto3, heavy crypto) use `await loop.run_in_executor(None, fn)`.
- Fire-and-forget work starts with `spawn(coro)` from `backend/background.py`, not a bare `asyncio.create_task`: the event loop only holds a weak reference to a task. `spawn` keeps it until done and logs an unhandled exception with the coroutine's name; cancellation is not logged. It does not cancel or await tasks on shutdown. A task the caller cancels later keeps its own reference (e.g. in `AppState`).
- The Ollama `AsyncClient` is a singleton per `OllamaProvider` instance — never create a new client per request.
- The Bedrock boto3 runtime client is cached on the provider instance and invalidated on `ExpiredTokenException` (with one automatic retry).

---

## 6. Security

### Credentials
- LLM API keys and Bedrock secrets are Fernet-encrypted with `SECRET_KEY` before being stored in SQLite. Plaintext never appears in logs or API responses.
- Bedrock `__KEEP__` sentinel: the frontend sends `"__KEEP__"` for secret sub-fields that weren't changed; the backend retains the existing encrypted value.
- `PAPERLESS_TOKEN` is stored in the environment only (not in the settings DB) and injected at request time.
- The Firefly III token (`firefly_token`) is a settings credential like the API keys. The connection test only sends the *stored* token to the *stored* URL; testing a different URL requires typing the token again, so a settings user cannot redirect the saved token to another host. For the same reason a settings save that changes `firefly_url` without a new token **clears** the stored token, and the connection test only reports generic error categories (never text from the response body), because its URL is user-supplied.

### Authentication
- Session tokens are HMAC-SHA256 signed (`jti.username_b64.exp.sig`) using the machine key. Valid for 7 days. Revocation is in-memory (cleared on restart).
- Auth is enforced only when `PAPERLESS_URL` is set — and the app **refuses to start** without it (the lifespan logs a `CRITICAL` and raises, so uvicorn exits). There is no running open mode (D-24). The `_is_auth_required()` helper still returns False when unset so route tests can run open via ASGITransport, which bypasses the lifespan guard.
- Login is rate-limited to 10 attempts per IP per 5-minute window (in-memory, resets on restart).
- `POST /api/auth/login` validates credentials against Paperless NGX (`/api/token/`), checks admin status, upserts the `user_permissions` row, and issues the session token.
- Public paths exempt from auth: `/api/auth/*`, `/api/status`, `/api/theme`, `/api/logos`, `/health`.

### Authorisation
- `require_perm(*perms)` in `permissions.py` is a FastAPI dependency factory. It checks that the authenticated user has **any** of the listed permission flags in their `user_permissions` row.
- `sync_ng_admins=True` (default): Paperless NGX superusers/staff are auto-granted full PIQ access on login without manual permission grants (solves the bootstrap problem).
- The `can_access` base check runs in `auth_middleware` using a fresh `AsyncSessionLocal()` session — it cannot use `Depends(get_session)` because middleware runs outside the request dependency graph.
- All per-route permission checks use `Depends(require_perm(...))` with `Depends(get_session)` — never `AsyncSessionLocal()`.

### Webhook
- `POST /api/webhook/paperless` is intentionally unauthenticated (Paperless NGX calls it without a PIQ session token). Set `WEBHOOK_SECRET` in the environment and configure Paperless NGX to send it as `X-Webhook-Secret` to restrict access.
- CORS origins are restricted via `CORS_ALLOWED_ORIGINS` env var (comma-separated). Defaults to `*` for backwards compatibility.
