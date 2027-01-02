# Paperless IQ — Design Decisions

> Decisions are recorded here so future contributors (and future Claude sessions) understand *why* the code looks the way it does. When you change a decision, update the entry — don't delete it.

Read the index, then only the sections that apply (search for `## D-NN ·`). A new decision takes the next free number, goes at the end and gets an index row.

## Index

| ID | Title | Rule |
|----|-------|------|
| D-01 | Protocol-based provider abstraction | New providers implement all of `protocols.LLMProvider`; no convenience helpers on the protocol. |
| D-02 | Automation = continuous inbox poller + cron-driven jobs | Scheduled work goes through `_cron_loop` with its own cron setting, never `poll_interval`. |
| D-03 | `_fetch_entity_context` returns a 4-tuple | Pass the entity lists from `_fetch_entity_context` on to `_apply_creation_policy`; no second fetch. |
| D-04 | OCR text sourced from metadata response | `analyze()` reads OCR text from the metadata `content` field, not from a second request. |
| D-05 | Session management — `Depends(get_session)` vs `AsyncSessionLocal()` | Routes use `Depends(get_session)`, background code `AsyncSessionLocal()`; never mix. |
| D-06 | `asyncio.get_running_loop()` not `get_event_loop()` | Never use `asyncio.get_event_loop()`. |
| D-07 | Bedrock boto3 client caching and token refresh | Retry Bedrock exactly once on an expired token; do not make it a general retry loop. |
| D-08 | Ollama singleton `AsyncClient` | Never create an `ollama.AsyncClient` per request. |
| D-09 | Memory deduplication via cosine similarity | A near-identical memory fact updates the existing entry; tune the threshold, keep the check. |
| D-10 | Settings: orchestrator + pure tab components | `SettingsPage.tsx` owns the settings state; tabs do not fetch or mutate (listed exceptions). |
| D-11 | Shared constants in `settings/constants.ts` | Define shared settings constants only in `settings/constants.ts`. |
| D-12 | `MarkdownText` is a standalone component | Markdown rendering lives only in `components/MarkdownText.tsx`. |
| D-13 | Full-replacement settings saves (not PATCH) | `handleSubmit` merges server state, then form fields, then React state (wins). |
| D-14 | Two-layer model approach (Pydantic + ORM) | ORM models for DB writes, Pydantic at the API boundary; map fields explicitly. |
| D-15 | `paperless_client.py` is the one way to talk to Paperless | Talk to Paperless only through `PaperlessNGXClient`; no new pagination loop or HTTP client. |
| D-16 | Bedrock uses the Converse API, not model-specific InvokeModel | Bedrock chat uses `converse()`; no `invoke_model()` or model-family branching. |
| D-17 | Permission system: middleware for base access, `Depends` for per-route checks | Base access is checked in middleware, other permissions with `Depends(require_perm(...))`. |
| D-18 | Metadata prefix prepended to chunks before embedding | The chunk metadata prefix is added at embed time only, never stored or returned. |
| D-19 | Session expiry via background loop, not startup hard-delete | Expired sessions are handled by the background loop (memories first), not deleted at startup. |
| D-20 | Vector backend selection via factory; embeddings are app-side and portable | Build vector stores only via `make_vector_store`; no private store access from outside. |
| D-21 | Schema changes go through Alembic; existing databases auto-adopt | Schema changes need an Alembic migration; no `create_all` or `ALTER` in runtime code. |
| D-22 | Grooming merges queue re-embeds; chunk-payload staleness is bounded, not silent | Never re-embed inline in a merge (use `schedule_reembed()`); Paperless holds the truth. |
| D-23 | A rejected grooming suggestion is a permanent answer | A deliberate reject records a dismissal; Empty Queue and swap paths pass `record_judgment=False`. |
| D-24 | Fail closed — refuse to start without `PAPERLESS_URL` | The app refuses to start without `PAPERLESS_URL`; no silent open mode. |
| D-25 | Entity creation is gated per entity type, at approval time only | Entities are created only on approval, gated per type; analyze-time code only reads. |
| D-26 | The PR audit gate blocks *new* advisories; a scheduled sweep watches main | The PR audit gate fails only on new advisories and stays last in the frontend job. |
| D-27 | Provider settings resolve per role, and an empty role field inherits | An empty per-role provider field inherits from the LLM; the embed endpoint is index identity. |
| D-28 | Feature modules ship as an `APIRouter` package; `main.py` only includes it | Optional features are `APIRouter` packages that are off by default. |
| D-29 | Saving a rule or merging accounts categorises existing bookings only after confirmation | Rule save and account merge never categorise existing bookings without confirmation. |
| D-30 | Shared runtime objects are accessed through `get_app_state(app)` | Never touch `app.state` directly; use `get_app_state(app)`. |
| D-31 | No background loop in `main.py` | New background loops go into `scheduler.py`; it does not import `main.py`. |
| D-32 | Spellings apply after the import and across directions | Spelling matches merge automatically but never across account types; similar names do not. |
| D-33 | No routes or loops directly in `main.py` | New routes go into router modules, never onto `app` in `main.py`. |
| D-34 | One retrieval pipeline for the embedding-backed vector stores | Retrieval changes go into `vectors/base.py`; backends hold only database-specific code. |
| D-35 | Config defaults live only in `PaperlessIQConfig` | Setting defaults live only in `PaperlessIQConfig`; no `getattr(config, ...)` fallback. |
| D-36 | Extended ruff rule set; legacy violations are ignored per file | Ruff `per-file-ignores` only shrink. |
| D-37 | Pyright: basic for the backend, strict for the split-out modules | Fix type errors; otherwise ignore the single line and rule, with a reason. |
| D-38 | Duplicate and dead code are CI gates; the duplication level is frozen | Do not raise the duplication `threshold`; merge the duplicate. |
| D-39 | Unused backend code is a CI gate (vulture) | Delete what vulture reports; allowlist only with a stated reason. |
| D-40 | File size is a gate; legacy files may only shrink | Never raise or add a file-size allowlist entry; put new code in another module. |
| D-41 | The backend module map is generated and checked for freshness | Never edit `docs/MODULE_MAP.md`; regenerate it. |
| D-42 | Grooming entity vectors live in SQLite, not a vector collection | Entity vectors stay on `EntityDescriptionORM`, not in a vector collection. |
| D-43 | The retrieval eval measures the `/api/discover` route | The harness calls the route; never copy retrieval logic into `backend/eval/`. |
| D-44 | The suggestion eval analyzes through the application's service, blind and read-only | The analyzer must get neither the metadata nor the index entry of the document under test; the harness never writes to Paperless. |
| D-45 | Similar documents are searched with the head of a document | Never embed a whole document as a search query. |
| D-46 | Chunk metadata is built in one place and can be updated in place | Build upsert metadata with `document_meta()`; a new payload field must not require re-embedding. |
| D-47 | Similar documents reach the prompt as ranked examples | Keep neighbours as one record per document; compare thresholds only with dense scores. |
| D-48 | Grooming knowledge reaches the analysis prompt | Exclusions limit what is offered, never the current state or the policy check. |
| D-49 | Suggested names are matched to existing ones before they are dropped | Compare entity names only through `name_matching.py`; never guess between two matches. |
| D-50 | Corrections to suggestions are stored per field | Record only what a user decided; auto-apply and swaps say nothing. |
| D-51 | Earlier corrections reach the analysis prompt | Never the analyzed document's own feedback; offer only values that still exist. |
| D-52 | The analysis suggests the document date | Accept only `YYYY-MM-DD`; no date means Paperless keeps its own. |
| D-53 | Confidence and evidence per suggested field | Store a quote only if it is in the document text; a missing confidence is not `high`. |
| D-54 | Bulk approve in the queue | By default only what is rated `high` in every field and destroys nothing unrated. |
| D-55 | The analysis prompt has a fixed order | Stable parts first, document text last; the format comes from the output schema. |
| D-56 | Follow-up questions are always rewritten before retrieval | With history: one utility-model call, then search and memories use its query. Without: the call (if switched on) only supplies filters. |
| D-57 | Self-query filters rank first and never empty the result | Filtered hits first, unfiltered fill-up; unresolved names are dropped. |
| D-58 | The BM25 language follows the documents | Get it from `sparse_language(config)`; a change of the effective value asks for a re-index. |
| D-59 | Min score is absolute; a reranker gets an over-fetched pool | Never threshold a fused score; pass `top_n_documents` to `query_chunks`. |
| D-60 | Discovery reads each chunk with its neighbours (Qdrant) | Widen only selected chunks, only for the LLM context; never score merged passages. |
| D-61 | The Discovery context is bounded in tokens, three chunks per document | Put passages into the context only through `fill_token_budget`; list as sources only what it kept. |
| D-62 | Discovery cites passages, checked server-side | Label and check citations only in `discovery/citations.py`; the answer that is returned and stored is the checked one. |
| D-63 | New installations chunk by sentences and lines | A new default for an index setting must not reach saved settings; `load_from_db` supplies the old value. |
| D-64 | Answer feedback appends eval cases to a file | Write the cases file only through `eval/cases.append_case`; store a case only with expected documents the user confirmed. |
| D-65 | Discovery's debug view comes with the answer, for Paperless admins | Scores for diagnosis go into the debug reply, not into the log; only the debug view may depend on the diagnostic `Candidate` fields. |
| D-66 | The grooming scan flags only scored documents that clearly stand out | No score, no suggestion: never put a number in place of a missing score. |
| D-67 | Code, not the model, decides whether a contract term is certain | A contract value needs a quote that proves it; whatever is not fully understood is `uncertain`, never the nearest option. |
| D-68 | Contract terms go on one document per contract | Analyzing a document writes to no other document. |
| D-69 | PIQ overwrites only the contract values it wrote | Ask `ownership.may_write` with the value Paperless holds now before writing a contract field. |
| D-70 | A backfill run proposes, one proposal per contract | A decided proposal is reopened only by a changed fingerprint, an accepted one only by another target or a new value. |
| D-71 | Accepting a proposal is the only backfill write | Check against Paperless right before the PATCH; on any doubt write nothing. |
| D-72 | A cancellation confirmation only proposes | A change to another document than the analyzed one is a proposal, also with auto-apply on. |
| D-73 | A failed analysis is an error, auto-apply never empties the tags | No usable reply or no entity lists: raise, store nothing. An automated write never sends `tags: []`. |
| D-74 | Automation records the outcome of each analysis and retries failures | A tracking row says nothing about an analysis; `analysis_status` does. Select documents only in `analysis_state.py`. |
| D-75 | The model fills custom fields, it never invents them | Keep only names Paperless has. Approval never creates a custom field named like a built-in one. |
| D-76 | Auto-apply writes only what the model is sure of | All of a suggestion or nothing. By default every valued field is rated `high`; automation never writes an empty custom field. |
| D-77 | One amount per document, detection never guesses | Read amounts only through `backend/amounts/`, as `Decimal`. In doubt: no field, unreadable value. |

---

## D-01 · Protocol-based provider abstraction

**Decision:** `LLMProvider` and `VectorStore` are `typing.Protocol` (structural subtyping), not abstract base classes.

**Rationale:** Provider adapters are thin wrappers around external SDKs. Requiring them to inherit from a base class would couple the SDK-facing class hierarchy to our own. Protocols let the adapters look like idiomatic SDK wrappers while still being statically type-checkable as conforming to our interface. New providers need zero extra boilerplate.

**Rule:** New providers must implement all methods of `protocols.LLMProvider`. Do not add convenience helpers to the protocol — put them in the concrete class or a shared utility.

---

## D-02 · Automation = continuous inbox poller + cron-driven jobs

**Decision:** `_automation_loop(app, poll_interval)` is the **inbox poller only** (process every due inbox-tagged document each poll, D-74). *Scheduled* work is cron-driven, not poll-driven: a generic `_cron_loop(name, get_expr, run_job)` fires a one-shot job when a cron expression comes due. Two jobs ride it today — `_run_scheduler_batch` (batch analysis, `schedule_cron`) and `_run_scheduled_grooming_scan` (`grooming_scan_cron`). The shared per-document analysis closures live in `_make_analysis_callbacks`, so the poller and the batch job stay identical without sharing a loop body.

**Rationale:** The original design folded scheduling into `_automation_loop` via a `batch_size` flag, but timing was still `poll_interval` — so `schedule_cron` was a truthy flag that never actually honoured its cron value. Real cron scheduling (croniter) needs a different cadence than inbox polling, and two unrelated schedules (batch, grooming scan) now need it. `_cron_loop` re-reads the expression every tick, so a settings change applies within one check interval with no task restart — which is why the settings-update handler no longer starts/stops the scheduler task.

**Rule:** Don't reintroduce `batch_size` into `_automation_loop` or drive scheduled work off `poll_interval`. New periodic jobs go through `_cron_loop` with their own cron setting. Cron strings are validated at save time by the `validate_cron` field validator in `models.py` (invalid → 422); the loop also tolerates an invalid/None expression by idling.

---

## D-03 · `_fetch_entity_context` returns a 4-tuple

**Decision:** `DocumentAnalyzer._fetch_entity_context()` returns `tuple[str, list[str], list[str], list[str]]` — the formatted prompt string plus the three raw entity lists.

**Rationale:** The caller (`analyze()`) needs to pass the entity lists to `_apply_creation_policy` to check whether suggested values already exist. Without the tuple, `_apply_creation_policy` would need to re-fetch the same data from Paperless NGX that `_fetch_entity_context` just retrieved, doubling the API calls per document.

**Rule:** `_apply_creation_policy` accepts `all_tags`, `all_correspondents`, `all_document_types` as keyword-only arguments. When called from `analyze()` these are always passed. The fallback to fetching individually is a safety net for callers outside the normal pipeline (e.g. tests) and should not be relied on in production paths. If one of the three lists cannot be read, `_fetch_entity_context` raises instead of returning empty lists (D-73).

---

## D-04 · OCR text sourced from metadata response

**Decision:** In `ocr` analysis mode, `analyze()` reads `doc_meta.get("content", "")` instead of making a separate `GET /api/documents/{id}/content/` request.

**Rationale:** Paperless NGX includes the full OCR text in the standard metadata endpoint (`GET /api/documents/{id}/`). A second request is redundant. `full_document` mode still uses the content endpoint because it retrieves the original file content, not just the OCR text.

**Rule:** Do not re-introduce `get_document_ocr_text()` calls in `analyze()`. If Paperless NGX changes this behaviour in a future version, update the `content` field extraction here.

---

## D-05 · Session management — `Depends(get_session)` vs `AsyncSessionLocal()`

**Decision:**
- HTTP route handlers always use `session: AsyncSession = Depends(get_session)`
- Background tasks and lifespan code always use `async with AsyncSessionLocal() as db`

**Rationale:** `Depends(get_session)` ties the session lifetime to the HTTP request (auto-commit on success, auto-rollback on exception, auto-close after response). Background tasks and lifespan run outside a request context so they must manage their own session lifecycle explicitly.

**Rule:** Never mix the two patterns. A function that is both a route handler and called from a background task should be refactored into a shared helper that accepts a `session` argument.

---

## D-06 · `asyncio.get_running_loop()` not `get_event_loop()`

**Decision:** All `run_in_executor` calls use `asyncio.get_running_loop()`.

**Rationale:** `asyncio.get_event_loop()` is deprecated in Python 3.10+ and raises a `DeprecationWarning` in many contexts. In async code there is always a running loop available; `get_running_loop()` is both correct and raises immediately if accidentally called outside an async context (useful for catching bugs).

**Rule:** Never use `asyncio.get_event_loop()` anywhere in the codebase.

---

## D-07 · Bedrock boto3 client caching and token refresh

**Decision:** `BedrockProvider` caches the boto3 runtime client in `self._cached_runtime`. On `ExpiredTokenException`, it calls `_invalidate_runtime_client()` and retries exactly once. If the second attempt also fails, the exception propagates.

**Rationale:** Creating a boto3 client is cheap but not free. More importantly, STS temporary credentials can expire mid-session. One automatic retry covers the common case (token just expired, new client picks up fresh credentials from the environment or IAM role).

**Rule:** The retry count is fixed at 1. Do not turn this into a general-purpose retry loop — for genuine API errors (throttling, service errors) use exponential back-off at a higher level.

---

## D-08 · Ollama singleton `AsyncClient`

**Decision:** `OllamaProvider` creates its `AsyncClient` once (`_client_instance`) and reuses it across all calls.

**Rationale:** The Ollama Python SDK's `AsyncClient` manages its own `httpx.AsyncClient` connection pool. Creating a new instance per request would open and close connections on every call, negating the benefit of connection pooling and adding latency.

**Rule:** Never instantiate `ollama.AsyncClient` per-request. The single instance is sufficient for concurrent requests because the SDK handles multiplexing internally.

---

## D-09 · Memory deduplication via cosine similarity

**Decision:** Before inserting a new memory fact, `MemoryStore.find_similar()` queries the `piq_memories` ChromaDB collection for the nearest existing fact. If the cosine distance is ≤ 0.08 (i.e. similarity ≥ 0.92), the fact is considered a duplicate and the existing entry is updated instead.

**Rationale:** Without deduplication, the same fact extracted from multiple conversations would accumulate as separate rows, growing unboundedly and injecting redundant context. Semantic similarity catches paraphrases ("Telekom contract €30/mo ends Aug 2025" ≈ "Monthly Telekom plan expires 2025-08, costs 30 EUR") that exact-string matching would miss.

**Rule:** The threshold (0.08 distance) is intentionally conservative. If users report that distinct facts are being merged, raise the threshold — don't disable the check.

---

## D-10 · Settings: orchestrator + pure tab components

**Decision:** `SettingsPage.tsx` is the single owner of all settings state. The tab components (`settings/*Tab.tsx`) are pure display — they receive values and setters as props and emit no events directly to the server.

**Rationale:** Settings is a single form (one `<form>` element, one `onSubmit`). The form must capture values from all tabs in a single submit, which requires all state to live in one place. Co-locating state with the component that owns the submit also prevents the tab-switch footgun: with a multi-form approach, switching tabs before saving would silently lose data.

**Exceptions:**
- `MemoriesTab`: memory CRUD (`updateMemory`, `deleteMemory`, `clearMemories`); lifting it would require 4+ extra callback props for no architectural gain; does not feed into `handleSubmit`
- `AccessControlTab`: its own `/api/piq-users` CRUD, and the metadata backfill button, which calls `api.backfillPayload()` itself (its busy flag and message concern no one else and do not feed into `handleSubmit`; lifting them would add state and props to the already oversized `SettingsPage`). The other maintenance actions are callbacks from `SettingsPage`
- `FireflyTab`: queries the Firefly rule groups (`useQuery`)
- `PromptsFieldsTab`: calls the prompt translation; the result goes into `promptText` through the setter prop and is saved by `handleSubmit`
- `DiscoveryFields` (inside `AIProviderTab`): queries the amount fields (`useQuery`, D-77); the chosen IDs reach `handleSubmit` as a form field

**Rule:**
- Tab components must not import `useQuery` or `useMutation` (except `FireflyTab` and `DiscoveryFields`)
- Tab components must not call `api.*` directly (except `MemoriesTab`, `AccessControlTab`, `FireflyTab`, `PromptsFieldsTab` and `DiscoveryFields`, for the calls above)
- Do not add `settingsTab`-awareness to tab components — the orchestrator controls which tab is visible
- Any constant needed by both a tab component and `SettingsPage.tsx` belongs in `settings/constants.ts`

---

## D-11 · Shared constants in `settings/constants.ts`

**Decision:** `METADATA_FIELDS`, `LLM_MODEL_DEFAULTS`, and `EMBED_MODEL_DEFAULTS` are defined once in `frontend/src/pages/settings/constants.ts` and imported wherever needed.

**Rationale:** `METADATA_FIELDS` is used in `PromptsFieldsTab` (rendering) and `SettingsPage` (assembling `field_descriptions` in `handleSubmit`). `LLM_MODEL_DEFAULTS` / `EMBED_MODEL_DEFAULTS` are used in `AIProviderTab` (provider-switch handler) and `SettingsPage` (useEffect initialisation). Defining them in two places guarantees they will diverge.

**Rule:** Never copy these definitions into a component file. Add new shared lookup tables here.

---

## D-12 · `MarkdownText` is a standalone component

**Decision:** `MarkdownText` (including `renderInline`, the `Source` type, and the citation badge logic) lives in `frontend/src/components/MarkdownText.tsx`, not inline in `DiscoveryPage`.

**Rationale:** The markdown renderer is ~200 lines of logic that is conceptually independent of the Discovery page. Inlining it made `DiscoveryPage.tsx` unwieldy and prevented the renderer from being reused elsewhere (e.g. future audit log formatting).

**Rule:** Changes to markdown rendering go in `components/MarkdownText.tsx`. Do not duplicate the renderer logic in any other page.

---

## D-13 · Full-replacement settings saves (not PATCH)

**Decision:** `PUT /api/settings` always receives and stores the complete configuration. The frontend's `handleSubmit` assembles the full config by merging: existing server state → DOM form fields → React-state-owned fields.

**Rationale:** A partial-update (PATCH) approach requires the frontend to track which fields have changed, which introduces complex dirty-state logic. Full replacement is simpler and more predictable: what you see in the UI is exactly what gets saved. The merge strategy (start from server state, overlay active tab's form fields) ensures values from inactive tabs are never silently dropped.

**Rule:** The merge order in `handleSubmit` is intentional:
1. Spread `{...s}` (current server state as baseline)
2. `fd.forEach((v, k) => { values[k] = v; })` — overlay active tab DOM fields
3. Explicit React-state assignments at the bottom — these always win

Do not reorder steps 2 and 3. React-state fields (theme colours, prompt text, Bedrock credentials) must overwrite FormData in case the DOM and React state diverge.

---

## D-14 · Two-layer model approach (Pydantic + ORM)

**Decision:** Data in the DB is represented by `orm_models.py` (SQLAlchemy); data crossing the API boundary is represented by `models.py` (Pydantic). Mapping between them is explicit.

**Rationale:** ORM models are optimised for persistence (indexes, relationships, lazy loading). Pydantic models are optimised for serialisation and validation. Merging them (e.g. via SQLModel) couples the two concerns and makes it harder to evolve the API schema independently from the DB schema.

**Rule:** API route handlers return Pydantic models (or plain dicts for settings). DB writes use ORM models. There should be no `from_orm()` magic — mappings are explicit field assignments.

---

## D-15 · `paperless_client.py` is the one way to talk to Paperless

**Decision:** `PaperlessNGXClient` in `backend/paperless_client.py` owns the connection to Paperless: one `httpx.AsyncClient`, created in the lifespan and closed on shutdown. `list_all(entity, fields)` handles pagination of list endpoints; `_paperless_list` in `routers/documents.py` only maps its errors to HTTP responses. `entity_maps()` is cached for 60 s and dropped on writes through the client. A rename made elsewhere (Paperless UI) can therefore be up to 60 s old; bulk jobs (indexing, re-embed flush, drift reindexes) pass `refresh=True`, and per-document callers use `entity_maps_for(document)`, which reloads on an unknown ID. A list that Paperless refuses comes back empty, so a token without access to one entity type does not stop indexing. The login calls run with the user's credentials, not the service token, so `auth.py` uses the module functions `request_token` and `find_users_as`, which open a short-lived client of their own. `ApprovalQueueService` and `GroomingService` receive the client; without one (no `PAPERLESS_URL` / `PAPERLESS_TOKEN`) an approval is recorded but nothing is written to Paperless.

**Rationale:** Paperless NGX paginates list responses. Before it was centralised, the pagination loop was copy-pasted across three functions. Copy-paste pagination is a common source of subtle bugs (off-by-one page numbers, wrong `next` URL extraction).

**Rule:** Do not write a new pagination loop or a new `httpx.AsyncClient` for Paperless. Add a method to `PaperlessNGXClient` (or pass extra `fields` to `list_all`). Never pass user input as the `entity` of `list_all`, `entity_pages`, `create_entity` or `delete_entity`: it goes into the URL path. Ruff enforces the client part: `httpx.AsyncClient` is banned (`TID251`) outside `paperless_client.py`, `firefly/client.py`, `providers/` and `rerankers.py`; a non-Paperless call elsewhere needs a `# noqa: TID251` with a comment naming the target. Private member access is banned too (`SLF001`).

---

## D-16 · Bedrock uses the Converse API, not model-specific InvokeModel

**Decision:** `BedrockProvider.chat()` calls the Bedrock `converse()` API (unified request shape) rather than `invoke_model()` with a model-specific JSON body.

**Rationale:** The original implementation used `invoke_model()` with a Claude-specific body (`anthropic_version`, `messages`, `system`). This worked only for Claude models — switching to Nova, Llama, or Mistral would have required branching logic per model family. The Converse API accepts a single unified shape for all model families; Bedrock handles per-model translation internally.

**Rule:** Do not introduce `invoke_model()` calls or model-family branching in `BedrockProvider.chat()`. If a model is not supported by the Converse API, use a different provider adapter.

---

## D-17 · Permission system: middleware for base access, `Depends` for per-route checks

**Decision:** The `can_access` check runs in `auth_middleware` using `AsyncSessionLocal()`. All other per-route permission checks use `require_perm(*perms)` as a FastAPI `Depends`.

**Rationale:** FastAPI middleware cannot participate in the dependency injection graph (`Depends` is not available there). The base access check must be in middleware because it needs to run before any route handler sees the request. Per-route checks that need richer context (which specific permission, e.g. `can_approve` vs `can_settings`) use `Depends(require_perm(...))` so they get the request-scoped session from `Depends(get_session)` and don't need a separate session open.

The bootstrap problem (first admin has no permissions yet) is solved by `sync_ng_admins=True` (default): Paperless NGX superusers/staff automatically receive full PIQ access on first login, with no manual setup required.

**Rule:**
- Middleware uses `async with AsyncSessionLocal()` — never `Depends`.
- Route handlers use `dependencies=[Depends(require_perm("can_X"))]` — never `AsyncSessionLocal()`.
- Do not add a second base-access check inside route handlers; middleware already enforces it.
- `sync_ng_admins` must default to `True` so fresh installs are not locked out.

---

## D-18 · Metadata prefix prepended to chunks before embedding

**Decision:** `ChromaVectorStore.upsert()` prepends a structured metadata header (title, document type, correspondent, tags, custom fields) to each text chunk before computing its embedding.

**Rationale:** Without the prefix, a chunk of body text that merely *mentions* a topic (e.g. a salary slip mentioning "Lebensversicherung" in passing) can outscore a document that *is* about that topic, because the chunk's semantic content reflects its surrounding text rather than the document's identity. Prepending the metadata makes the embedding capture both the document's classification and its content, dramatically improving recall for queries like "show me my life insurance documents".

**Rule:** The prefix is prepended at embed time only — it is not stored in the `documents` column of ChromaDB (which still holds the raw chunk). Do not store the prefix as part of the passage returned in search results.

---

## D-19 · Session expiry via background loop, not startup hard-delete

**Decision:** Expired conversation sessions (older than 24 hours) are processed by a persistent `_session_expiry_loop` background task, not by a hard-delete in `lifespan()`. The loop runs immediately at startup and then every hour.

**Rationale:** The original startup prune ran before providers and the memory store were initialized, so it could only hard-delete sessions — memories were silently lost. The background loop runs after all providers are ready, so it calls `_extract_memories_from_session()` for each expired session before deleting it. Sessions that expire while the app is down are caught on the first loop iteration after restart.

**Rule:**
- Do not re-introduce a startup hard-delete of sessions in `lifespan()`.
- Memory extraction is always attempted before deletion; failures are logged but do not block deletion.
- The loop is always started (regardless of automation settings) and cancelled on shutdown alongside the automation tasks.

---

## D-20 · Vector backend selection via factory; embeddings are app-side and portable

**Decision:** The active vector store is built by `backend/vector_factory.make_vector_store(config, embed_provider, concurrency, providers)`. Embeddings are computed **inside the app** (not delegated to the store) and are therefore backend-portable. Switching backends auto-migrates existing vectors without re-embedding when the embedding model is unchanged; if the model changed the app sets `needs_reindex=True` in the save response and the user must trigger a full re-index.

**Rationale:** Before this, `main.py` hardcoded `ChromaVectorStore` and reached into its private attributes (`_collection`, `_llm`, `_embed_sem`). `BedrockKnowledgeBaseStore` was in the Protocol but never wired. The factory:
- enforces the `VectorStore` Protocol as the only interface the rest of the app touches
- centralises construction so every caller (lifespan, settings reload) gets identical configuration
- makes backend switches testable via the `:memory:` Qdrant client
- fixes the pre-existing bug that `bedrock_kb` was silently ignored at startup

**Rule:**
- Never construct `ChromaVectorStore`, `QdrantVectorStore`, or `BedrockKnowledgeBaseStore` directly in `main.py`. Always go through `make_vector_store`.
- Never access `vs._collection`, `vs._llm`, `vs._embed_sem`, or `vs._embed_concurrency` from outside `backend/vectors/`. Use the Protocol methods (`vs.count()`, `vs.set_embed_provider()`, `vs.embed_health_check()`, etc.).
- `migrate_embeddings(src, dst)` in `backend/vector_migrate.py` is the only code that reads raw vectors out of a store (via `dump_points`/`load_points`). No other code should enumerate raw vectors.

---

## D-21 · Schema changes go through Alembic; existing databases auto-adopt

**Decision:** The database schema is managed exclusively by Alembic migrations under `backend/alembic/versions/`. At startup the FastAPI lifespan calls `backend/db_migrate.run_migrations()`, which brings the schema to `head`. Databases created before Alembic was adopted (built by the former `create_all` + inline `ALTER TABLE` approach, so they have no `alembic_version` table) are detected and **stamped** at the baseline revision before upgrading — they adopt Alembic without re-creating tables or losing data. Migrations run off the event loop in a worker thread because Alembic's env uses `asyncio.run` internally (see D-06).

**Rationale:** Previously the lifespan ran `Base.metadata.create_all` plus a hand-maintained list of `ALTER TABLE` statements wrapped in `try/except pass`, while the Dockerfile separately ran `alembic upgrade head` against an empty `versions/` (a no-op). That meant: schema drift between fresh and upgraded DBs, silent failures, and no migration history. Consolidating on Alembic gives one source of truth, real up/down migrations, and a safe adoption path for existing deployments.

**Rule:**
- Never add `Base.metadata.create_all` or inline `ALTER TABLE` to runtime code. Generate a migration: `alembic revision --autogenerate -m "..."`, review it, commit it.
- Tests create their own schema via `Base.metadata.create_all` in fixtures — that is the **only** sanctioned use of `create_all`, and tests must not call `run_migrations()`.
- `backend/alembic/env.py` must `import backend.orm_models` so every model registers on `Base.metadata` before autogenerate runs.

---

## D-22 · Grooming merges queue re-embeds; chunk-payload staleness is bounded, not silent

**Decision:** Chunk embeddings carry a metadata prefix (D-18), so a document's vector reflects the entities it carried *at embed time*. After a grooming merge reassigns documents, those chunk payloads are stale until re-embedded. We do not re-embed synchronously inside the merge; instead the global `embed_refresh_mode` (immediate / daily / manual, `schedule_reembed()` chokepoint) governs when affected documents are re-embedded. The scan reads an entity's *current* document assignments from Paperless as ground truth (not from chunk payloads), so classification is correct even when payloads lag.

**Rationale:** Re-embedding every reassigned document inline would make a merge of a high-volume entity block for minutes. Deferring via the existing refresh mechanism lets the user pick the cost/freshness trade-off, and daily batching debounces repeated same-day edits. Grounding the scan in live Paperless assignments removes the correctness dependency on payload freshness — staleness costs a little recall, never correctness.

**Rule:** Don't re-embed inline in `merge_entities`. Route post-merge/post-approval re-embeds through `schedule_reembed()`, never a direct `vs.upsert`. Treat chunk-payload entity fields as a *hint*, never as the authority on what a document currently carries — fetch current assignments for ground truth.

**Embed bookkeeping (extends D-22):** every successful document embed is recorded once, centrally, via `_record_document_embed(doc_id, title, source, tag_ids=None)` — it (a) stamps `document_tracking.last_embedded_at` (a persistent "vector last refreshed at", distinct from the *transient* `reembed_dirty_since`, which marks a *pending* deferred re-embed and is cleared on flush), (b) stamps `document_tracking.last_tag_ids_json` (a sorted-JSON snapshot of the tag IDs embedded this time, when the caller passes `tag_ids`), and (c) writes an `embedded` audit event with the document title and a `source` label (`system:index` / `approval` / `webhook` / `system:flush` / `drift` / `tag_drift`). `last_embedded_at` powers the weekly **content-drift reindex** (`content_drift_reindex_days`, default 7, `0`=off): a safety net that re-embeds documents whose Paperless `modified` is newer than `last_embedded_at`, catching content/OCR edits the webhook missed. `last_tag_ids_json` powers the companion **tag-drift reindex**, run on the same schedule: Paperless NGX's bulk-edit `remove_tag`/`modify_tags` — and, by extension, deleting a tag outright, which cascades through every document that carried it — fires neither the `document_updated` webhook trigger (only the single-document edit path does) nor a `modified` bump (the tag M2M changes without a model `.save()`), so it's invisible to *both* the webhook and the `modified`-based content-drift check. The tag-drift reindex instead scans every document's *current* tags against its `last_tag_ids_json` snapshot and re-embeds on any mismatch — necessarily a full scan, not a `modified`-filtered one, since a tag-only bulk edit is exactly what "recently modified" misses. A document with no snapshot yet (pre-migration embeds) is skipped, not treated as changed. The webhook stays the primary, real-time path for everything it does see; the comparisons against `last_embedded_at`/`last_tag_ids_json` guarantee neither drift loop ever re-embeds an unchanged document. `last_embedded_at` also feeds **incremental grooming scans**: `_entity_needs_rescan` re-examines an entity when the newest `last_embedded_at` across the corpus (a single global watermark, since each entity is queried against the whole document set) is later than that entity's `last_scanned_at` — so a re-embedded (content- or tag-drifted) document re-triggers the entities whose mismatch scores could have shifted, not just entities whose own description changed. Rule: stamp `last_embedded_at`/`last_tag_ids_json` and emit the audit event at **every** `vs.upsert` of a document — call `_record_document_embed` (passing `tag_ids` whenever the current tags are known) rather than upserting bare; never reuse the transient `reembed_dirty_since` as an "embedded at" timestamp.

---

## D-23 · A rejected grooming suggestion is a permanent answer

**Decision:** Rejecting a grooming suggestion writes one `GroomingDismissalORM` row per action in its `evidence_json`; the scan then skips that (entity, document, action) forever — unless `grooming_resuggest_after_days > 0` (default 0 = never). A rejected `replace` also blocks a future `review` for the same (entity, document) and vice-versa (both mean "keep the incumbent, stop asking"). Clutter-clearing paths that aren't a judgment — Empty Queue and re-analyze swaps — pass `record_judgment=False` and write no memory.

**Rationale:** Without rejection memory the scan re-suggests the same correction every run and nags forever. With it, reject = "I disagree, don't ask again." Distinguishing deliberate rejection from bulk clutter-clearing prevents an Empty Queue from silently suppressing every pending suggestion for good.

**Rule:** Every new grooming rejection path must decide explicitly whether it records dismissals. Deliberate rejects (single or bulk-reject) record; Empty Queue and re-analyze swaps pass `record_judgment=False`. Dedup-pair dismissals use `action="dedup"` with `document_id=0` and are kept separate from scan-action dismissals.

---

## D-24 · Fail closed — refuse to start without `PAPERLESS_URL`

**Decision:** Authentication is enforced only when `PAPERLESS_URL` is set (login validates credentials against Paperless). The app **refuses to start** when it is unset: the lifespan logs a `CRITICAL` message and raises, so uvicorn aborts startup and the process exits. There is no OPEN mode in a running deployment.

**Rationale:** Previously an unset `PAPERLESS_URL` silently put the app in open mode — no login, every page reachable — which is indistinguishable from an auth bypass and is a classic "fails open" footgun. `PAPERLESS_TOKEN` missing is different: auth still works (login uses user credentials), but Paperless operations can't run, so that case starts with a loud warning rather than a hard stop.

**Rule:** Keep the startup guard. `_is_auth_required()` may still return False when `PAPERLESS_URL` is unset (route tests rely on it via ASGITransport, which doesn't run the lifespan) — security in production comes from the lifespan guard, which those tests bypass. Don't reintroduce a silent open mode; if a dev escape hatch is ever needed, gate it behind an explicit opt-in env var, never the absence of config.

---

## D-25 · Entity creation is gated per entity type, at approval time only

**Decision:** Creating a tag / correspondent / document type / storage path in Paperless happens in exactly one place — `_resolve_or_create_entity_ids`, reached only from `ApprovalQueueService.approve()`. Nothing creates entities at analyze time; `_apply_creation_policy` limits an `existing_only` suggestion to names that already exist, replacing a suggested value by the one it stands for (D-49). The `create_missing` argument threaded into `approve()` / `_patch_paperless()` is either a `bool` (one answer for every type — the human-approve routes, where an explicit edit is authority enough) or a `Mapping[str, bool]` keyed by Paperless endpoint name (`tags`, `correspondents`, `document_types`, `storage_paths`, `custom_fields`). Unattended runs (`auto_apply`) always pass the mapping built by `creation_policy_map(config)`, so each type is gated on its own policy. Custom fields have no policy and are never created unattended. Auto-applied approvals are audited as `change_source="automation"`, not `"human"`.

**Rationale:** `create_missing` used to be a single bool OR-ed across the three policies, so `allow_new` on tags alone silently granted permission to create correspondents, document types *and* storage paths — defeating an explicit `existing_only` on each. Storage paths were worse: they had no policy at all, so they were created unconditionally whenever any other type allowed it. Separately, `bulk_approve` omitted `create_missing` entirely and so silently dropped new entities that single-approve would have created — the same click producing different results depending on which button you used. Auto-apply logging itself as `"human"` made unattended writes indistinguishable from reviewed ones in the audit log, which is precisely the confusion that surfaced this bug.

**Rule:** `PaperlessNGXClient` deliberately has **no** entity-creation method — `create_entity()` existed as an unused second implementation and was removed. Don't re-add one: a creation path on the analyze-time client is how "created before the user approved" bugs get written. Analyze-time code may only read (`list_entities` / `list_entities_with_map`), never `patch_document`; the analyzer's mock is built with `spec=PaperlessNGXClient` and has `patch_document` deleted, so a write attempt raises rather than silently passing. Never widen `create_missing` to a bare truthy check — resolve it through `_may_create(create_missing, entity_type)` so an absent key means "don't create". Every new entity type that `_patch_paperless` learns to resolve needs its own key in `creation_policy_map` and its own `*_creation_policy` field on `PaperlessIQConfig`; a type with no policy defaults to False, never True. Any new approve() caller must decide explicitly between the bool (human authority) and the mapping (policy authority) — the default is `False`, which creates nothing.

---

## D-26 · The PR audit gate blocks *new* advisories; a scheduled sweep watches main

**Decision:** `npm audit --audit-level=low` no longer runs as a blocking PR step. The PR gate is `.github/scripts/check-npm-audit-delta.py`, which audits the base lockfile and the head lockfile and fails only on advisories present in head but absent in base. Advisories already affecting `main` are handled by `.github/workflows/audit-sweep.yml`, a daily job that runs the full `npm audit` plus `pip-audit` against `main` and opens (or comments on) a tracking issue. The audit step also moved to **last** in the frontend job, after `tsc`, `eslint` and `check:i18n`.

**Rationale:** A blanket `npm audit` in a PR job asks "does the world currently contain any advisory against our tree?" — a question whose answer changes without anyone touching the repo. When GHSA-2v37-7h3g-55p8 (`nanoid <3.3.17`) was published on 2026-08-08, all twelve open PRs went red simultaneously, including Python-only bumps that touch no JavaScript, and including #170 which carried the fix. Because the audit step ran *second*, before `tsc`/`eslint`/`check:i18n`, and the job is `-e`, those three gates never executed at all: for six days twelve PRs reported a security failure while their type and lint status was simply unknown. A gate that hides other gates is worse than it looks. The old setup was also *too quiet* in the other direction — an advisory published while no PR was open went unnoticed until someone happened to open one, which is exactly how nanoid sat for six days.

This is not a relaxation of the security bar. A PR that introduces a vulnerable dependency is still blocked immediately, at any severity — that path is verified by test. What changed is that pre-existing advisories became their own tracked work item instead of a tax on every unrelated PR, and they are now surfaced within a day rather than whenever a PR happens to be opened.

**Rule:** Do not restore a bare `npm audit` as a blocking PR step, and do not move the audit step earlier in the job — the ordering is load-bearing, not cosmetic. `check-npm-audit-delta.py` **fails closed**: if the base manifest/lockfile cannot be read, or either audit is unparseable, it exits non-zero rather than passing silently; keep that behaviour. Advisory identity is `(package, via.source)` — string entries in `via` are pointers to other packages, not advisories, and are skipped on purpose. If the sweep's tracking issue is closed while advisories remain, the next run opens a fresh one; fix `main` rather than muting the job.

---

## D-27 · Provider settings resolve per role, and an empty role field inherits

**Decision:** The LLM, embedding and reranker roles each carry their own `{provider, base_url, credentials, model}`. `build_providers()` returns a `ProviderRegistry` with `for_llm()` / `for_embed()` / `for_rerank()` accessors instead of a one-entry dict keyed by provider name. **Every per-role field defaults to empty, and empty means "inherit from the LLM section"** — `embed_base_url`, `embed_credentials`, `rerank_base_url` and `rerank_api_key` all follow this rule. A role builds its own provider instance only when it actually overrides something; otherwise it reuses the chat instance. Credentials only ever inherit from a *compatible* chat provider (an OpenAI-style embed role will not inherit Bedrock credentials), and a role that ends up with no usable credentials raises with an actionable message rather than failing at the first request.

**Rationale:** `build_providers` returned `{provider_name: provider}` — a single entry, holding only the chat provider. Every consumer then did `providers.get(config.llm_provider)`, so any other role wanting the same provider *type* was forced to share that one instance, and with it its base URL and its key. That is where `embed_provider='openai' requires llm_provider='openai' as well (credentials are shared)` came from: not a policy, just the registry's shape leaking into a user-facing restriction. It blocked the common self-hosted setup of a local chat model plus a separate GPU box for embeddings, and it left reranking with no endpoint of its own at all (issue #183). The providers themselves were never the problem — `OpenAIProvider.__init__` already accepted `base_url` and `embed_model` per instance.

Inheritance is what makes this safe to ship without a data migration. Settings persist as one JSON blob (`SettingsORM.config_json`), so Pydantic defaults cover existing rows; every install that predates these fields has them all empty and therefore resolves each role exactly where it resolved before.

**Rule:** A new per-role setting defaults to empty and inherits when empty — never copy the LLM value into the role field at save time, or you freeze what should track. Resolve roles through the registry accessors, not `providers.get(<name>)`; the registry still subclasses `dict` for older call sites, but new code must not rely on that. Any new role secret goes through all four `settings_service.py` touchpoints (`CREDENTIAL_FIELDS`, `_BYTES_CREDENTIAL_FIELDS`, `_ENV_MAP`, `*_stored`) and the UI must send `__REDACTED__` when the field is untouched — a blank field means "unchanged", never "erase".

Most important: **the effective embed endpoint is part of the index's identity.** `embed_changed` compares `effective_embed_endpoint()` alongside provider and model, because the same model name served by a different host produces incompatible vectors, and mixing two vector spaces in one collection degrades retrieval with no error and no warning. Credentials are deliberately excluded from that comparison — rotating a key against the same endpoint yields identical vectors and must not prompt a needless re-index. Any future per-role endpoint that feeds embeddings must be added to `effective_embed_endpoint()`.

---

## D-28 · Feature modules ship as an `APIRouter` package; `main.py` only includes it

**Decision:** New, optional feature areas live in their own package under `backend/<module>/` with a `router.py` exposing `make_router(get_config, require_perm) -> APIRouter`. `main.py` contains exactly one `app.include_router(...)` line per module and nothing else module-specific. `main.py` passes config access and `require_perm` into the factory; the module never imports `main.py` (that would be a cycle). The first module is Firefly III (`backend/firefly/`).

**Rationale:** `main.py` held every route, both automation loops and the background tasks in one file. An optional integration with its own client, data model and UI has no reason to grow it further, and keeping it in a package means it can be disabled, tested and reviewed on its own.

**Rule:** A module is **off by default** (`<module>_enabled = False`) and must not change behaviour for installs that don't enable it. Module routes use the same `require_perm` dependency and session rules (D-05) as core routes. Module settings stay on `PaperlessIQConfig` (one settings blob, D-13), and module secrets follow the four `settings_service.py` touchpoints from D-27. A module permission (`can_groom`, `can_firefly`) is registered in `_MODULE_PERMS` in `permissions.py` and is only effective while its module switch is on; module routes additionally return 404 while the module is off, so they stay closed in no-auth dev mode too. A credential that belongs to a URL is bound to that URL: changing the URL without re-entering the credential clears it. Note for debugging: since FastAPI 0.16x an included router appears in `app.routes` as a single `_IncludedRouter` entry, not as its individual paths.

---

## D-29 · Saving a rule or merging accounts categorises existing bookings only after confirmation

**Decision:** Saving a counterparty rule or merging accounts writes no category to existing bookings. Both return what could be categorised (`uncategorised` on the save response, `backfill` in the merge job stats), and `POST /firefly/counterparties/{id}/backfill` does the write once the user confirms. The request carries the confirmed category; if the account's rule has another one by then, it answers 409 and writes nothing. A merge offers it in its result box rather than through a tick box in the merge dialog.

**Rationale:** A Firefly rule only fires for new bookings, and the merge moves bookings with `apply_rules: false`. A merge is a background job; asking afterwards shows the real number of affected bookings before anything is written. Merges done by an automation run have no result box and make no offer.

**Rule:** Backfills go through `uncategorised.apply_categories`, which re-reads each split and skips it if it has a category by then. Saving a rule or merging accounts never sets a category on existing bookings without the user's confirmation. The exception is the automation's rule re-run (`firefly_rerun_mode`, `auto` by default): it triggers the active Firefly rule groups, including the counterparty group, over past days without asking.

---

## D-30 · Shared runtime objects are accessed through `get_app_state(app)`

**Decision:** The objects and background tasks kept on `app.state` are declared in the `AppState` dataclass in `backend/app_state.py`. `get_app_state(app)` returns a typed view that reads and writes the same storage as `app.state`; a field that was never set reads as `None`, a name that is not a field raises `AttributeError`.

**Rationale:** `getattr(request.app.state, "name", None)` repeats the name and the default at every use, and a typo silently reads as "not configured". A view instead of a separate object keeps one source of truth, so tests may keep setting `app.state.<name>` or pass a fake `app` with a plain `state` object.

**Rule:** Backend code never reads or writes `app.state` directly. A new shared object gets a field with a `None` default on `AppState` first. `request.state` (per request) is not affected.

---

## D-31 · No background loop in `main.py`

**Decision:** Background loops and cron jobs live in `backend/scheduler.py`; the indexing and re-embed functions they and the routes call live in `backend/indexing.py`. `lifespan()` in `main.py` only creates the tasks.

**Rationale:** `main.py` had grown to hold routes, loops and indexing together, so unrelated changes collided in one file.

**Rule:** A new loop goes into `scheduler.py`. Neither module imports `main.py` (that would be a cycle): shared code moves below them. Tests patch a name in the module that *uses* it (e.g. `backend.scheduler.AsyncSessionLocal`), not in `main.py`.

---

## D-32 · Spellings apply after the import and across directions

**Decision:** `aliases.plan_matches` treats an expense/revenue account named like a spelling (alias, card-prefix variant, pattern) of another account as a duplicate. In the same direction it is merged; in the other direction it is merged into the account that has the owner's name, or renamed to that name. Accounts of different types are never merged.

**Rationale:** The bank importer knows one account per bank string. For a refund it creates a new account of the other direction, named after the raw string, without any error.

**Rule:** Accounts with own spellings or patterns, and the user's own accounts, are never candidates. Same type beats other type, exact spelling beats pattern, a tie does nothing. The plan is applied to a copy of the accounts until nothing matches, so a second run is a no-op; keep that property. Similar names (`duplicate_groups`) are suggestions only and never merged automatically.

---

## D-33 · No routes or loops directly in `main.py`

**Decision:** `backend/main.py` holds only logging setup, `lifespan()`, the middleware and the router registrations. Routes live in `backend/routers/`, `backend/discovery/` or a feature package (D-28), loops in `backend/scheduler.py` (D-31). Permission checks live in `backend/permissions.py`, static frontend serving in `backend/frontend_static.py`.

**Rationale:** Every change to a route touched the same file, so unrelated branches collided in it.

**Rule:** A new route goes into a router module exposing a `make_router` factory, never onto `app` in `main.py`. Routers do not import `main.py`. `mount_frontend(app)` stays the last registration, because its route catches every path. Tests patch a name in the module that *uses* it.

---

## D-34 · One retrieval pipeline for the embedding-backed vector stores

**Decision:** `ChromaVectorStore` and `QdrantVectorStore` only fetch candidates (`_search`) and write. Reranking, the score threshold, grouping per document and metadata aggregation live in `_EmbeddingBackedStore` (`backend/vectors/base.py`). Chunk hits are typed `Candidate` objects, not dicts.

**Rationale:** The same post-processing existed once per backend, so every retrieval change had to be built twice and could drift.

**Rule:** A retrieval change goes into `base.py`. Backend modules hold only what depends on the database: the query itself, filters, and turning its raw score into [0,1].

---

## D-35 · Config defaults live only in `PaperlessIQConfig`

**Decision:** Code reads settings as `config.x`. `getattr(config, "x", default)` is banned; `scripts/check-config-getattr.sh` (part of `scripts/check.sh` and CI) and ruff `B009` enforce it.

**Rationale:** Defaults repeated at call sites drifted from the model (`embed_batch_size`, `content_drift_reindex_days`), and a misspelled field name silently returned the default.

**Rule:** A new setting gets its type and default in `PaperlessIQConfig` and nowhere else. A test double for the config is a real `PaperlessIQConfig` or sets every field the code under test reads.

---

## D-36 · Extended ruff rule set; legacy violations are ignored per file

**Decision:** `pyproject.toml` adds the groups `E F I B UP SIM C90 PL RUF SLF TID ARG ERA` with `extend-select`, so ruff's default rules stay on. Limits: line length 120, McCabe complexity 15, 60 statements per function. What existing files violated is listed in `per-file-ignores`.

**Rationale:** New code gets the full rule set without a large clean-up first. `select` would have switched off the default rules outside those groups.

**Rule:** The legacy entries only shrink. Do not add a file or a code to them, and do not add a global `ignore` for a new violation. A deliberate exception in new code (lazy optional import, unused protocol argument) takes a `# noqa: <code>` with a reason.

---

## D-37 · Pyright: basic for the backend, strict for the split-out modules

**Decision:** `uv run pyright` is a gate in `scripts/check.sh` and CI. `[tool.pyright]` checks `backend/` (without the Alembic files) in `basic` mode and, through `strict`, in strict mode: `paperless_client.py`, `app_state.py`, `vectors/`, `routers/`, `discovery/`. The dependency is the PyPI package `pyright`, a community wrapper (not by Microsoft) that ships the Microsoft npm package of the same version inside the wheel, so `uv.lock` pins and hashes it. It runs on the `node` from `PATH`, which the frontend needs anyway; the `[nodejs]` extra is left out.

**Rationale:** The modules split out of the large files are small enough to hold to strict typing now. The npm package would have put a Python tool into `frontend/`.

**Rule:** Fix the type. Where that is not possible (untyped third-party library, package-internal `_name` import), use `# pyright: ignore[<rule>]  # <reason>` on the line; no file-wide or config-wide rule switches.

**Known gaps** that an ignore only hides:
- `BedrockKnowledgeBaseStore` implements only part of the `VectorStore` protocol (no `count`, `query_chunks`, `reset`, health probes and more), so callers of those fail with this backend (`vector_factory.py`).
- With an LLM provider that cannot embed, `main.py` still builds the memory store, with `None` as its provider.

---

## D-38 · Duplicate and dead code are CI gates; the duplication level is frozen

**Decision:** `npm run jscpd` and `npm run knip` (both in `frontend/`) are gates in `scripts/check.sh` and in the CI frontend job. `frontend/.jscpd.json` scans `backend/` (without the Alembic revisions) and `frontend/src/` and fails when the share of duplicated lines exceeds `threshold`, which is set just above the level measured when the gate was added.

**Rationale:** Copy-pasted and leftover code is a typical drift of AI-written changes. The existing clones are not worth a refactor of their own, so the gate only stops the share from growing.

**Rule:** Do not raise `threshold`; merge the duplicate, and lower the value when clones are removed. The share is relative, so deleting a lot of unique code can also trip the gate — only then may it be re-measured, and the pull request has to say so.

---

## D-39 · Unused backend code is a CI gate (vulture)

**Decision:** `uv run vulture` is a gate in `scripts/check.sh` and in the CI backend job. `[tool.vulture]` in `pyproject.toml` scans `backend/` (without the Alembic revisions) and skips route and middleware decorators, Pydantic validators and `model_config`. Every other name that has to stay is listed, with the reason, in `vulture_allowlist.py`.

**Rationale:** Leftover code is a typical drift of AI-written changes. Tests are not scanned, so code that only a test calls is reported as well.

**Rule:** Delete what vulture reports. Add an allowlist entry only when a framework or `getattr()` reaches the name, or when keeping it is a deliberate choice — and write down which. An entry matches by name across `backend/`, so it can hide a second unused definition with the same name.

---

## D-40 · File size is a gate; legacy files may only shrink

**Decision:** `scripts/check-file-size.py` (stdlib only) runs in `scripts/check.sh` and in the CI backend job. It fails on a Python file over 600 lines or a TSX file over 400. Files that were already larger are listed with their exact size in `scripts/file-size-allowlist.txt`; a listed file fails when its size differs from the entry, is within the limit, or no longer exists.

**Rationale:** New code tends to be appended to the file that is already open. Requiring the exact size means a file that shrank cannot silently grow back.

**Rule:** Put new code in a new or neighbouring module. Lower an entry when its file shrinks; never raise one or add a file — the script cannot tell a raised number from an old one, so review must catch it. A moved or renamed legacy file takes its entry with it.

---

## D-41 · The backend module map is generated and checked for freshness

**Decision:** `scripts/gen-module-map.py` (stdlib only) writes `docs/MODULE_MAP.md`: per backend module the first docstring line, the line count and the public top-level functions and classes. Alembic revisions and empty files are left out. `--check` runs in `scripts/check.sh` and in the CI backend job and fails when the file is stale.

**Rationale:** Hand-kept module lists and counts in `docs/ARCHITECTURE.md` drifted from the code.

**Rule:** Never edit the map; regenerate it, also to resolve a merge conflict in it. `docs/ARCHITECTURE.md` may keep notes on the design and contracts of a module, but no hand-kept lists of backend modules or classes. The first docstring line of a module must say what the module is for in one line.

---

## D-42 · Grooming entity vectors live in SQLite, not a vector collection

**Decision:** Entity descriptions and their embedding vectors are stored as rows on `EntityDescriptionORM` (vector = JSON float list in `embedding_json`), not in a Chroma/Qdrant collection. Dedup similarity is computed app-side (numpy/pure-python cosine over a few hundred vectors); the scan reads an entity's vector straight from SQL and passes it to `VectorStore.query_chunks_by_vector`.

**Rationale:** A vector DB earns its keep through ANN top-k over large, growing sets. The entity set is bounded (hundreds) and dedup needs *all-pairs* similarity — you'd pull every vector into numpy anyway. SQL storage avoids a third per-backend collection (no Chroma/Qdrant/Bedrock variants, no `vector_migrate` wiring, no reset-on-model-switch plumbing), keeps the vector transactionally glued to its description row, and — decisively — keeps embedding-based dedup working on `bedrock_kb`, where there is no app-managed collection to put entity vectors in.

**Rule:** Do not move entity vectors into a vector-store collection. Entity↔document similarity uses `query_chunks_by_vector` and `best_chunks_by_vector` (both take a precomputed vector, no embed); entity↔entity similarity stays app-side. Each row records `embed_model`/`embed_dim` so a model switch invalidates entity vectors alongside document vectors (lazy re-embed on next scan/page load). Revisit only if entities ever need ANN search (they won't at library scale).

---

## D-43 · The retrieval eval measures the `/api/discover` route

**Decision:** `backend/eval/` mounts the Discovery router on its own FastAPI app and sends each case to `POST /api/discover` in process. It reads the context from a wrapper around the chat provider, switches long-term memory off and deletes the session each case creates.

**Rationale:** Retrieval, context building and the prompt live in that route and are about to change. Measuring through its request and response keeps the figures comparable across those changes and needs no second copy of the logic.

**Rule:** Never reimplement retrieval in `backend/eval/`. A change to the request, to `sources` or to how the context reaches the LLM updates the harness in the same branch.

---

## D-44 · The suggestion eval analyzes through the application's service, blind and read-only

**Decision:** `python -m backend.eval suggestions` runs `ManualAnalysisService` on documents without the inbox tag. Its Paperless client returns only ID and OCR text for a document and refuses every request but `GET`. A wrapper around the vector store passes the document's own ID as `exclude_doc_id` to `query_similar_metadata`. Per confidence level (D-53) it counts right, wrong and "no reference" (the document has no value) values; the tag list is one value. How many documents auto-apply would write comes from `auto_apply.reason_to_wait` on the unchanged suggestion (D-76).

**Rationale:** The current metadata of a curated document is the expected answer. If it reaches the prompt, directly or because the indexed document is its own nearest neighbour, the figures measure copying.

**Rule:** The client hands out an allow list of document keys. Add a key only if a new, not yet reviewed document would have it too. Never copy analysis or auto-apply logic into `backend/eval/`.

---

## D-45 · Similar documents are searched with the head of a document

**Decision:** `query_similar_metadata` splits the text with the indexing chunk settings, searches the first three chunks one by one and ranks each document by its best hit.

**Rationale:** The whole OCR text (up to the context window) went into one embedding call. Models cut it off silently or reject it, and the analyzer then falls back to the full entity lists. Sender and subject are at the top of a document.

**Rule:** Never embed a whole document as a search query. The number of head chunks is a constant in `vectors/base.py`, not a setting.

---

## D-46 · Chunk metadata is built in one place and can be updated in place

**Decision:** `document_meta()` turns a Paperless document into the `upsert()` metadata; `_build_base_meta` shapes the stored per-chunk fields. `storage_path`, `created` and `created_ts` are stored but not part of the embedded prefix (D-18). Chroma and Qdrant can overwrite them with `set_document_payload()`, and a manual backfill job does so for documents indexed earlier.

**Rationale:** The same metadata was assembled in several places, so a new field had to be added to each. A path that omits a field erases it on the next re-embed. Keeping the new fields out of the prefix leaves the vectors unchanged, so no re-index is needed.

**Rule:** Every path that upserts a Paperless document takes its metadata from `document_meta()`. The approval path keeps the approved values and takes only `storage_path` and `created` from it. A field that is only stored goes through `_build_base_meta` and the backfill, not through a forced re-index.

---

## D-47 · Similar documents reach the prompt as ranked examples

**Decision:** `query_similar_metadata` returns one `SimilarDocument` per neighbour, best first. `similar_examples.py` writes them into the prompt as examples with vote counts, and offers their entities ahead of the frequency fallback. Neighbours below `similar_docs_min_score` are dropped. A threshold above 0 searches by dense vector only; at 0 (default) the search stays as configured.

**Rationale:** A flat alphabetical set of names lost rank, frequency and which values belong together. Hybrid (RRF) scores are relative to one result set, so a fixed threshold on them would mean nothing. No default threshold is set because the useful value depends on the embedding model and has not been measured.

**Rule:** Never merge neighbours into name sets before the prompt. Never compare a score threshold with fused scores.

---

## D-48 · Grooming knowledge reaches the analysis prompt

**Decision:** While `grooming_enabled` is on, `entity_hints.py` loads `EntityDescriptionORM` for each analysis. Tags, correspondents and document types in the "Available:" lists carry their description, cut to 120 characters. Excluded entities (and the inbox tag, which the Library shows as excluded) are left out of those lists, of the frequency fallback and of the similar-document examples.

**Rationale:** A description tells similarly named entities apart. The current metadata of the document and the lists of `_apply_creation_policy` stay complete: the model is told that omitted tags are removed, so hiding an assigned tag would delete it on approval. With grooming off the Library is hidden, so nothing from it may act where the user cannot see it. Entries are matched by ID, because the stored name can be outdated.

**Rule:** Exclusions limit what is offered, never the current state or the policy check. Names are never cut, only descriptions.

---

## D-49 · Suggested names are matched to existing ones before they are dropped

**Decision:** Under `existing_only`, `_apply_creation_policy` replaces each suggested value by the Paperless name it stands for (`name_matching.resolve_to_existing`) and drops it only if there is none. In this order: same name ignoring case; same after `normalise_name` (also diacritics) or with umlauts written as ae/oe/ue; near spelling (same numbers, and the names match word for word; words are divided at spaces, hyphens, slashes and similar separators, and if the number of words differs the letters must be identical). A word matches only if it is equal, has one letter added after the first one (shorter word of at least 7 letters) or has an ending of two letters added (at least 14); a changed letter never matches. Then, for correspondents also short versus full name, where the shorter one is the leading whole words of the longer. Two candidates on the same step mean no match. Grooming dedup uses the same function to pair short and full correspondent names, and only if each resolves to the other.

**Rationale:** A case-insensitive exact match dropped plurals, missing umlauts and short company names. The match is applied without review when `auto_apply` is on, so it errs towards an empty field. One different or extra word can reverse a name ("deductible" / "not deductible"), so a ratio over the whole name is not used. Short forms are limited to correspondents: "Tax" and "Tax return" are different tags. Entity vectors are not compared: they embed type, name and description, so a threshold against a bare name has no measured meaning.

**Known limit:** One added letter or a two-letter ending is usually a plural or a spelling variant, but can name something else ("Christian" / "Christiane"). `normalise_name` drops the dots of umlauts, so "Förderung" also matches an existing "Forderung". The short-form step cannot tell an abbreviation from another organisation that starts with the same words ("Example" / "Example Bank", if only one of them exists).

**Rule:** Compare entity names only through `name_matching.py`. Never pick one of several matches.

---

## D-50 · Corrections to suggestions are stored per field

**Decision:** Approving or rejecting a suggestion writes one `suggestion_feedback` row per field that had a value (`suggestion_feedback.record_approval` / `record_rejection`, same commit as the status change): the suggested value, the applied value and whether they differ. `/api/tracking/stats` returns `field_acceptance`: per field, `unchanged / reviewed` over **approvals**. Order of tags, duplicate tags and the kind of "empty" do not count as a change. Custom fields count as one field.

**Limits:** `applied` is the approved value, not a confirmed one (if Paperless refuses to create a missing entity, it is only logged). A vision analysis run on a queue card replaces its values, so approving it counts the differences as corrections.

**Rationale:** The audit log only holds what changed and is purged after `audit_retention_days`, so it cannot say what was kept as suggested. A rejection does not say which field was wrong, so it is stored but left out of the rate.

**Not recorded:** auto-apply (`change_source="automation"`), pending siblings superseded by an approval, Empty Queue, re-analyze swaps and grooming suggestions (D-23). Suggestions decided before this table existed are not backfilled. The rows are not purged and outlive their suggestion.

**Rule:** A new approve or reject path must say whether a user judged the suggestion. Unattended and bulk-cleanup paths record nothing.

---

## D-51 · Earlier corrections reach the analysis prompt

**Decision:** `past_corrections.py` adds up to five changed `suggestion_feedback` rows to the prompt, newest first and without repeated lines, after the similar documents and before the current metadata. A row is related if it belongs to a neighbour document, or to a suggestion whose suggested or applied correspondent or document type equals the top vote among the neighbours or the current value of the document. Rows of the analyzed document are never used.

**Rationale:** The model tends to repeat a mistake on documents of the same kind. It has not suggested anything yet, so the neighbours' vote and the current value stand in for "same correspondent or type". The analyzed document's own feedback holds the values the suggestion eval expects (D-44). Ordering by row ID gives the same prompt for the same rows, which keeps it cacheable.

**Limits:** Without smart entity selection there are no neighbours, so only the current correspondent or type relates a row. Titles and custom field values of other documents reach the prompt, as with the similar-document examples (D-47). Rejections are left out (D-50). The effect on suggestion quality is not measured.

**Names:** Stored values keep what was typed in the queue. Before the exclusion check they are read as the Paperless name that differs at most in case (`name_matching.same_ignoring_case`), against the complete list, because approval files a typed name that way. Looser D-49 matches are not applied: a variant the user replaced is the correction. The database lookup for related rows ignores the case of ASCII letters only. A suggested or removed name that no longer exists is still shown.

**Rule:** Never offer an entity from a correction (the value the user set) that is excluded or no longer exists in Paperless, or it comes back after a merge.

---

## D-52 · The analysis suggests the document date

**Decision:** The output schema has an optional `created`. It is stored in `suggestions.created`, editable in the queue and written to Paperless on approval, including auto-apply, like every other field. `models.iso_date` accepts exactly `YYYY-MM-DD`: anything else from the model is dropped, an invalid edit refuses the approval. No date, or an emptied field, leaves the date in Paperless alone.

**Rationale:** Since API version 9 `created` is a date in Paperless. Guessing the order of day and month in another format would write wrong dates.

**Not done:** The model does not see the date Paperless has, so it reads it from the text instead of repeating it. Date corrections are recorded (D-50) but not listed in the prompt (D-51): a date belongs to one document. The suggestion eval does not score dates.

A date the model put into an invented custom field can fill a missing `created` (D-75).

**Rule:** Accept only `YYYY-MM-DD`; no date means Paperless keeps its own.

---

## D-53 · Confidence and evidence per suggested field

**Decision:** The output schema ends with an optional `field_notes` list: field (`title`, `tags`, `correspondent`, `document_type`, `storage_path`, `created` or `cf:<name>`), `confidence` (`high|medium|low`) and `evidence` (a short quote). `llm_output.add_field_notes` turns it into `suggestions.confidence_json` and `evidence_json`, both `{field: value}` as JSON strings, returned by the queue API. Only fields that still have a value after the creation policy get an entry. A quote is stored only if it occurs in the document text the model was given (whitespace, case and Unicode compatibility variants ignored (NFKC), so `m2` matches `m²`), cut to 200 characters. With several notes for one field (for example one per tag), the lowest confidence and the first quote found in the document count. Approving with edits leaves both columns as they were, so they describe the suggested value, not the edited one. `evidence_json` is shared with grooming, which stores another shape; `analysis_mode` tells them apart.

**Rationale:** One list instead of an object per field keeps the schema within Anthropic's limits on optional parameters and union types. Listed last, the notes are written after the values they judge. The instruction is also in the prompt text because Ollama does not show the schema to the model. The analysis gets a larger output budget: a reply cut off inside the notes would lose the whole suggestion.

**Not done:** Confidence is the model's own judgement and is not verified at analysis time; `python -m backend.eval suggestions` measures how often each level is right (D-44), and nothing adjusts the rating from that. A dropped quote does not lower it. A quote that occurs in the document need not support the value.

**Rule:** Never store a quote that is not in the document text. Treat a field without a confidence as not assessed, never as `high`.

---

## D-54 · Bulk approve in the queue

**Decision:** The Queue page approves in bulk by calling the single-approve route once per document, with the same request as the card's Approve button (`components/queueApproval.ts`). Per document it takes the open tab. By default it includes a suggestion only if every field with a value is rated `high`, the card is unchanged, no document text would be written, the tags would not all be removed and it has no custom fields. Everything else needs an opt-in that starts off each time.

**Rationale:** The single route applies the user's edits and tag choices, re-indexes the document and supersedes the other suggestions; `POST /api/queue/bulk-approve` does none of the three. Ratings describe the suggested values only, not changed ones, the transcribed text or an empty tag list. Custom fields are excluded even when rated `high`: an approval overwrites the values of the fields the suggestion names, an empty value clears the field, and the card does not show what the document holds now. Fields the suggestion does not name are kept: Paperless-NGX takes `custom_fields` in a PATCH as the complete list, so `custom_field_values.merge_with_document_fields` re-reads the document first and a failed read fails the approval.

**Not done:** New entities are created on approval as with a single approve, also in the default selection. Only the loaded page (20 suggestions) is covered, by the filter too. The rating is the model's own estimate.

**Rule:** Anything an approval writes or removes that has no `high` rating stays out of the default selection.

---

## D-55 · The analysis prompt has a fixed order

**Decision:** `analysis_prompt.py` writes instruction, field rules, available entries, similar documents, earlier corrections, current metadata and document text, in that order. A template with `{content}` gets everything but itself at that place. The built-in template names the fields in prose and carries no JSON example. The available entries list every option of a select field, as written in Paperless; with a target language set, the language rule excepts them. Document text over `context_window_chars` keeps 70 % head and 30 % tail. A stored template that equals an earlier built-in one is replaced by the current one (`PaperlessIQConfig`).

**Rationale:** Providers can only cache an unchanged prefix, so what differs per document comes late. The example contradicted the schema (`storage_path`: "or null" against "omit"). Field names and "one JSON object" stay in the text because not every model or compatible server applies the schema: Ollama does not show it to the model, and Bedrock falls back to unstructured output for some models. Totals, signatures and notice periods are often at the end of a document. The options are in the schema's `enum` too, but a model that does not see the schema would guess, and its answer would be set to null; a translated option would be too. Saving the settings stores every value, so most installations hold the old built-in text.

**Limits:** No provider sets explicit cache breakpoints, and with smart entity selection the entry lists differ per document. The effect on suggestion quality and on cost is not measured.

**Rule:** Put a new prompt section by how often it changes, never after the document text. When the built-in template changes, add the previous one to `OLD_DEFAULT_PROMPT_TEMPLATES`.

---

## D-56 · Follow-up questions are always rewritten before retrieval

**Decision:** When a Discovery question has history (stored session or inline `history`), `rewrite_question` turns it into a standalone search query with one call; memory retrieval and vector search use that query, the answer call keeps the question as typed. Without history the same call runs only if `discovery_question_analysis` is on (the default, also for existing installations): search and memories keep the question as typed, only the filters of the reply count, and it waits at most 30 s (`llm_timeout_seconds` if lower; `0` counts as 30). The call goes to the utility role (`ProviderRegistry.for_utility()`): `utility_model` on the LLM provider's endpoint and credentials, or the LLM model when empty (D-27). The reply is structured (`search_query` plus the filters of D-57); on any failure the question is searched as typed, without filters.

**Rationale:** The rewrite used to run only when the search found nothing, which almost never happens: unrelated text scores about 0.5 in dense mode and the best hybrid hit is always 1.0. So "when does it expire?" was searched as is. A first question such as "all invoices from company X in 2025" had no filters. A first question is not reworded: it has nothing to resolve. The call costs money and time, hence the switch. The effect on retrieval quality is not measured.

**Rule:** Don't make the call depend on search scores. Off means no call at all for a first question and leaves follow-ups untouched. Other short helper calls use `for_utility()`, not a second model setting.

---

## D-57 · Self-query filters rank first and never empty the result

**Decision:** The call of D-56 (for follow-ups and, if switched on, first questions) also returns `keywords`, `correspondent`, `document_type`, `tags`, `date_from` and `date_to`. Names are mapped to existing entities with `resolve_to_existing` (D-49); unresolved names and invalid or reversed dates are dropped. The result is the `entity_filter` of `query_chunks`: matching chunks first, then unfiltered ones until the requested number is reached; a filtered search that fails counts as no hit. `search_min_score` is applied by the store only, to filter matches like to any other (D-59). Several tags mean any of them. Qdrant applies all filters, Chroma all but the tags (it cannot filter on the stored tag list). All reply fields are required strings or lists (`""`/`[]` = not set), which strict structured output of every provider accepts. Nothing reads `keywords` yet.

**Rationale:** The filters are a model's guess. A hard filter would turn one wrong guess into "no documents found", and a document whose metadata is missing or stale would be unreachable. The effect on retrieval quality is not measured.

**Rule:** Self-query filters only reorder what is found; don't make them exclusive. Don't apply a score threshold again in a caller of `query_chunks`. A new filter key is ignored by stores that cannot apply it.

---

## D-58 · The BM25 language follows the documents

**Decision:** The sparse encoder of Qdrant hybrid search gets a Snowball language. `qdrant_sparse_language` sets it; `auto` (default) derives it from the free-text `target_language` and falls back to English. The index does not record its language: saving settings asks for a re-index when the effective value changes, and an upgrade does not.

**Rationale:** fastembed defaults to English stop words and stemming, which is wrong for other documents. `target_language` is the only language the installation already knows, although it describes the output, so it can be overridden. The effect on retrieval quality is not measured.

**Rule:** Get the language from `vectors/sparse_language.sparse_language(config)`, never from the two settings directly.

---

## D-59 · Min score is absolute; a reranker gets an over-fetched pool

**Decision:** Without a reranker, Qdrant hybrid search sets `Candidate.dense_score` (the `(cosine + 1) / 2` of the same point, fetched with a second query when `search_min_score > 0`), and the threshold applies to it; `score` and the order stay the fused ones. With a reranker the store fetches `max(rerank_top_k, top_n × search_overfetch_multiplier)` candidates and cuts after reranking; `query_chunks` callers pass their document count as `top_n_documents`, and it never fetches fewer than the chunks asked for. TEI requests are split into batches of 32.

**Rationale:** The fused score is min-max normalised per query, so any threshold dropped the weakest candidate however good it was, and never the best one however bad. A reranker can only choose among what it is given, and Discovery used to give it `4 × top_n` whatever the settings said. TEI rejects more than 32 texts per request by default. The effect on retrieval quality is not measured on real data.

**Rule:** A score threshold needs an absolute score: the rerank score or a similarity, never a fused one.

---

## D-60 · Discovery reads each chunk with its neighbours (Qdrant)

**Decision:** Discovery passes the chunks it selected to `VectorStore.with_neighbours`. Qdrant loads `chunk_index ± 1` of each by point id and merges every run of consecutive chunks of a document into one passage, ranked like its best hit; the overlap is removed by matching text, and only in a shape the chunker can produce with the configured `chunk_size`, `chunk_overlap` and `chunk_strategy`: the full overlap or a whole short last piece of a character split, or whole sentences. Chroma returns the chunks unchanged. Search, rerank and min score still work on the single chunk; the sources show the passage the model read (D-62).

**Rationale:** A chunk boundary cuts tables and paragraphs. Point ids follow from document and chunk index, so the load works on existing collections and needs no payload index, unlike a filtered scroll. The context grows to at most three chunks per selected one. The effect on answer quality is not measured on real data.

**Rule:** Widen passages only after the chunks are selected and only for the LLM context; never feed merged passages back into scoring. When joining chunks, prefer showing text twice over removing it: a chance match that is dropped can change an amount.

---

## D-61 · The Discovery context is bounded in tokens, three chunks per document

**Decision:** Of the `4 × discovery_top_n` chunks of `query_chunks`, Discovery keeps at most 3 per document, widens them (D-60) and adds the passages best first until `discovery_context_tokens` (default 8000) is full. A passage that does not fit loses its neighbours: each matched chunk in it (a merged passage can hold several) is tried alone, best first, and left out if it does not fit; the best match is always sent. Tokens are estimated as characters / 3. The sources are the documents of the passages sent.

**Rationale:** A fixed number of chunks let one long document take the whole context, and its size in tokens depended on chunk size and neighbours. A setting, not a constant, because context windows differ by orders of magnitude between a small local model and a hosted one. 8000 lies between the former default context with ChromaDB and the worst case with Qdrant neighbours. No tokenizer: each provider has its own, and an estimate that is high for German and English only costs a few passages. The cap works on the candidates the store returned, so if one document fills nearly all of them, few others are left. The effect on answer quality is not measured on real data.

**Rule:** Put passages into the context only through `discovery/context.fill_token_budget`, and list as sources only what it kept.

---

## D-62 · Discovery cites passages, checked server-side

**Decision:** Each passage in the context is labelled with its document's number and a letter (`[1a]`). `sources` holds one entry per document, in that order, with the passages the model read and a `cited` flag on both. `resolve_citations` sets the flags from the answer and rewrites it: a number without a source is removed, a letter without a passage is dropped, a grouped citation is split (`[1a, b]` counts as `[1a][1b]`), upper-case letters and non-ASCII digits are normalised. A citation has at most three digits, and code is skipped.

**Rationale:** The best chunk per document did not show where a statement came from. The passage as read, not the matched chunk, because the cited fact may stand in a neighbour (D-60). Checked in the backend so that the stored turns, the API and the UI agree. The limit on digits keeps years; a footnote number quoted from a document can still be taken for a citation. Whether a passage supports the sentence is not checked, and how well real models follow the labels is not measured.

**Rule:** Label and check citations only in `discovery/citations.py`; the answer that is returned and stored is the checked one.

---

## D-63 · New installations chunk by sentences and lines

**Decision:** `chunk_strategy` defaults to `sentence`, and that strategy ends a sentence at punctuation or at a line break. Line breaks stay in the chunk text. A saved settings row without the key gets `char` in `load_from_db`.

**Rationale:** OCR text often has no punctuation, so whole pages counted as one sentence and were cut by characters. The strategy of an existing index is left alone because changing it only takes effect with a re-index. The effect on retrieval quality is not measured.

**Rule:** A new default for a setting that shapes the index must not reach saved settings: supply the old value in `load_from_db`.

---

## D-64 · Answer feedback appends eval cases to a file

**Decision:** A rating on the Discovery page is stored as a line of the retrieval eval's cases file (D-43), `eval/discovery_cases.jsonl` beside the SQLite database (`database.DATA_DIR`). Thumbs up expects the cited documents, thumbs down the document the user picks; without a pick nothing is stored. The browser sends the question, the IDs and the earlier turns; the server validates them as an `EvalCase` and checks each ID in Paperless.

**Rationale:** The set should grow with use, without a second store to export from. A file beside the database survives container updates, which the former default relative to the working directory did not. A thumbs down without the right document has nothing to measure against. The turns come from the browser because the stored session is compressed and does not say which turn was rated.

**Rule:** Write the cases file only through `eval/cases.append_case`; store a case only with expected documents the user confirmed.

---

## D-65 · Discovery's debug view comes with the answer, for Paperless admins

**Decision:** `POST /api/discover` with `debug: true` also returns the searched query, the filters the store applied and every fetched chunk with its dense, sparse and rerank score (`query_chunks(trace=)`, `discovery/debug.py`). After a failed filtered search no filter is listed. The view never changes the search: a failing score lookup is logged and leaves those scores empty. Only Paperless NGX admins (`ng_admin`, or anyone when login is off) may ask; others get a 403. It replaces the former per-chunk log lines.

**Rationale:** The rewrite is an LLM call, so a second request would not show the search behind the answer on screen. The scores were only in the server log, with document titles in it. No permission flag means "admin" (`can_settings` can be granted to anyone), so the flag of Paperless is used, whether or not `sync_ng_admins` turns it into permissions. Qdrant's hybrid fusion returns no per-signal scores, so they are asked for by point ID, only when debugging.

**Rule:** Scores for diagnosis go into the debug reply, not into the log. Nothing but the debug view may depend on `sparse_score`, `rerank_score` or `matches_filter` of a `Candidate`.

---

## D-66 · The grooming scan flags only scored documents that clearly stand out

**Decision:** Every document that carries a scanned entity (the IDs Paperless lists) is scored by its best chunk (`VectorStore.best_chunks_by_vector`, exact). A document without chunks has no score: it is neither flagged nor part of the cohort. A removal (for correspondent and document type: replace or review) needs a score below `grooming_remove_threshold`, or all of: at least 10 scored documents, a percentile rank up to `grooming_remove_percentile` (0 switches this off; equal scores share the lowest rank), and a score more than `max(3.5 × 1.4826 × MAD, 0.05)` below the cohort median. No tag is removed from a document whose correspondent name contains the tag name as whole words (`name_matching.is_whole_word_of`). On ChromaDB, tags use the absolute threshold only.

**Rationale:** The cohort used to be read as a fixed number of chunks, so long documents hid others; those were scored 0.0 and flagged on every scan. A bottom N % alone flags something in every cohort, however well it fits. Median and MAD, because mean and standard deviation are pulled by the very outliers looked for; 3.5 is the usual cut-off of the modified z-score (Iglewicz & Hoaglin). The floor of 0.05 (0.1 in cosine) stops a nearly identical cohort (MAD ≈ 0) from flagging tiny differences. Neither number is tuned: no eval harness covers grooming. Qdrant's `query_points_groups` refills groups only a few times, and a filtered HNSW query on ChromaDB misses documents too, so Qdrant searches all chunks of the documents exactly and ChromaDB compares the stored embeddings. Per entity that is one top-k query plus, per 200 assigned documents, three requests on Qdrant and one on ChromaDB. The former "absent from the top-k" rule is gone: with real scores there is nothing to infer.

**Rule:** No score, no suggestion: never put a number in place of a missing score.

---

## D-67 · Code, not the model, decides whether a contract term is certain

**Decision:** `backend/contracts/` reads contract terms in its own LLM call with its own schema, not as part of the metadata analysis. Per field the model returns value, confidence and a verbatim quote. `terms.decide` turns that into `value`, `absent` or `uncertain`: a value needs confidence `high`, a quote that stands as a whole in the text the model was given, and a value and quote that map to the same single option. The sentence around the quote must not say otherwise (always checked for end dates and `endet automatisch`, for periods when it offers an alternative). A negated date or period is `uncertain`; a negated termination ("sofern er nicht gekündigt wird") is not one. `Vertragsstatus` has no option to read from the text: its quote must name the contract (`aktiv`) or its cancellation or end (`inaktiv`), and the value must agree with the model's cancellation-confirmation flag. The mappings read German wording and are strict. The user guide is `docs/Contracts.md`.

**Rationale:** A wrong end date or notice period can cost a missed cancellation, and a model's confidence alone is not checked against anything (D-53). A flagged document costs one look. `analyzer.py` is close to its size limit (D-40), and a separate small schema keeps within the providers' schema limits.

**Not done:** The checks do not prove that the quoted passage is about the field. Other languages end up uncertain. The extraction quality of real models is not measured; `python -m backend.eval contracts` measures it.

**Rule:** A contract value needs a quote that proves it; whatever is not fully understood is `uncertain`, never the nearest option. The one exception is `Vertragsstatus`, whose quote can only support the status, not prove it.

---

## D-68 · Contract terms go on one document per contract

**Decision:** `ManualAnalysisService` runs `contracts.enrich.ContractEnricher` after the analyzer. It only changes the suggestion, so review and auto-apply are the one write path. While the module is on, the five contract fields of the general analysis are dropped for every document. A contract is correspondent ID plus normalised Vertragsnummer; a document's number is its Vertragsnummer field, and the text's only while that is empty. Its terms go on the newest non-cancellation document (document date, then ID) that states a certain end or is open-ended: the end only from that document, notice period, renewal and number from the newest document stating them. Without a number the document is its own contract, and unclear if the correspondent has another contract document. Candidates come from `contract_documents` and a Paperless search on the number, and are re-read from Paperless before they count. Which values already on the document may be replaced: D-69.

**Rationale:** Terms repeated on every document of a contract would give several, partly outdated deadlines. An invoice often states only the new end date, so the other terms come from older documents. A wrong grouping would fill in another contract's terms, hence uncertain rather than guessed.

**Limits:** Analyzing a newer document does not remove the values of the older one. A document without a correspondent is its own contract. `Vertragsstatus` is set from the dates and known cancellations, not from the model's answer, which can only withhold it.

**Rule:** Analyzing a document writes to no other document: it changes only its own suggestion, and a cancellation confirmation adds a proposal (D-72). Contract values are rated `high` and quoted only from the analyzed text (D-53).

---

## D-69 · PIQ overwrites only the contract values it wrote

**Decision:** `contract_field_writes` keeps per document and contract field the value PIQ wrote last (a select field's label), when and by whom. `contracts.ownership.may_write` compares it with the value Paperless holds: empty without a record is free; empty with a record was cleared by a human; a value equal to the record is PIQ's; anything else is a human's. `record_approval` writes the record after the Paperless write, in the approval's transaction, for manual and auto-apply alike, and only while the module is on. Only a value the write really contained is recorded (`sent` from `merge_with_document_fields`): a field or option that could not be resolved, or a missing client, records nothing new. A value that could not be written keeps the field's earlier record, because Paperless still holds that value; one sent as null because its option is missing loses it. A contract field changed, added or removed in review loses its record. One emptied in review keeps it, so the empty field reads as cleared by a human.

**Rationale:** Re-analysis, backfill and cancellations have to update earlier values, but a value a human set must survive. Paperless does not say who set a field, so only comparing with PIQ's own last write tells them apart, also for changes made directly in Paperless.

**Limits:** Values written before this table existed count as a human's. A human who sets exactly the value PIQ wrote cannot be told apart. A value the reviewer empties that PIQ had never written leaves an empty field without a record, which is free again. A suggestion made while the module was off counts as PIQ's if approved unchanged while it is on. The check runs at analysis: approving an older pending suggestion still overwrites what was changed since.

**Rule:** Ask `ownership.may_write` with the value Paperless holds now before writing a contract field.

---

## D-70 · A backfill run proposes, one proposal per contract

**Decision:** At the end of a backfill, `contracts.proposals.generate` groups `contract_documents` by contract and keeps one row per contract in `contract_proposals` (unique contract key). Grouping, target and value sources are those of D-68 (`selection.py`), with one addition: an end date that has passed counts as a stated term, so the contract is shown, with the date and without a value. `Vertragsstatus` is `inaktiv` if a cancellation confirmation is newer than the target, `aktiv` while the contract is open-ended or ends today or later, else uncertain. A proposal exists only while it would change something: an empty field to fill (also by the reviewer) or a value to replace that PIQ may overwrite (D-69). Reruns: the fingerprint is the target document plus the proposed values. A pending or failed proposal is updated in place, and removed once nothing is left to propose; a rejected one becomes pending again only if the fingerprint changed, an accepted one only for another target document or a proposed value it did not have (as D-23: a decision is an answer). The fingerprint alone would reopen an accepted proposal the reviewer edited, because an edited field is a human's and drops out of the next draft.

**Rationale:** Reviewing per document would show the same contract many times. Without the fingerprint every run would ask the same question again.

**Limits:** The fingerprint covers what is proposed, so a rejected proposal also returns when a value drops out of it: a field a human has since set, or an end date that has passed. Without a term there is no proposal, also if the end date is mentioned but unclear; the run counts these contracts. A contract whose key changes (number or correspondent corrected) is a new proposal. Uncertain fields are not part of the fingerprint.

**Rule:** A decided proposal is reopened only by a changed fingerprint, an accepted one only by another target or a new value.

---

## D-71 · Accepting a proposal is the only backfill write

**Decision:** Accept and reject name the version the reviewer saw (`updated_at`, required); a row that changed since is refused (`proposal_changed`) before anything else is read or written. `contracts.apply.accept` reads the target document again, then sends one PATCH (custom fields merged with the existing ones, plus the tag `Fristen prüfen` for fields left uncertain). What the reviewer put in `edits` is a human's value (record dropped; kept for an emptied field, as in D-69); what was accepted unchanged is recorded as PIQ's. A field that already holds the value to be written is left alone: no conflict, nothing written, nothing recorded as PIQ's. Otherwise a value that is not PIQ's to overwrite is a conflict, unless the reviewer edited the field and saw exactly that value on the proposal. A field or option Paperless does not offer, or a missing tag, refuses the whole proposal. Accept, reject, the scan and a cancellation (D-72) share one lock (`proposals.deciding`): rows are read, drafted and saved, or removed, only between decisions.

**Rationale:** The proposal can be weeks old, and a scan can change its target document or values while a page shows it. A half-written proposal or a silently dropped value would look reviewed. The equal-value case lets a write that succeeded but timed out be retried. Without the lock, a scan during the PATCH could store a newer draft that accept then marked as accepted, or remove the row being decided.

**Limits:** Paperless has no conditional write, so a change between the check and the PATCH is lost. A proposal is not checked against today's date: an end date that has passed since the scan is written as proposed. If Paperless applied a write but answered with an error or timed out, the change gets no provenance record and no audit entry, also after a retry, which finds nothing to change: those values count as a human's. A scan before the retry treats them so too, and removes the `failed` proposal if nothing else is left to change.

**Rule:** Check against Paperless right before the PATCH; on any doubt write nothing. Whatever else writes `contract_proposals` takes the same lock.

---

## D-72 · A cancellation confirmation only proposes

**Decision:** When the analyzed document is a provider's cancellation confirmation, `ContractEnricher` calls `proposals.propose_cancellation`, which creates or updates the contract's row in `contract_proposals` (source `cancellation`) with `Vertragsstatus = inaktiv` for the target of D-68 (a passed end counts). Nothing goes into any suggestion for that document. It needs a certain cancellation, correspondent, Vertragsnummer and a target; otherwise the confirmation's own suggestion gets the tag `Fristen prüfen`. No proposal for a status a human owns (D-69), one already `inaktiv`, or a target newer than the confirmation. An open proposal for the same target keeps its other fields; one for another target is replaced by the status alone. A decided row is reopened unless it already asked for `inaktiv` on this target; a rejected one then tags a different confirmation `Fristen prüfen`. A later scan keeps the status of a cancellation row for the same target, open or decided, even if it no longer sees the confirmation, and reopens a decided one only for another target or a change besides what the document holds.

**Rationale:** The write goes to a document nobody is looking at, so a person decides it, whatever auto-apply says. The confirmation's own contract type is often only suggested, and a scan then drops it from `contract_documents`: without the carry-over it would turn the pending `inaktiv` back into `aktiv`.

**Limits:** A later scan that would fill other fields reopens a rejected proposal, `inaktiv` included. A rejection also covers later, different confirmations for the same target (a cancellation withdrawn and given again): they get the tag, no proposal. A status proposal stays open after a newer contract document arrives, until a scan or the reviewer settles it, and also after the confirmation is deleted: reject it. If creating the proposal fails, the analysis returns without contract values and only the log says so; analyze the confirmation again.

**Rule:** A change to another document than the analyzed one is a proposal, also with auto-apply on.

---

## D-73 · A failed analysis is an error, auto-apply never empties the tags

**Decision:** The analysis raises `llm_output.AnalysisError` if the parsed reply is not a JSON object, is empty, has a value for no suggestion field or has a field of the wrong type, and if tags, correspondents or document types cannot be read from Paperless, under every creation policy. Its message never contains the reply or document text. `parse_llm_response` still returns `{}`, because Discovery has its own fallback. Auto-apply asks `auto_apply.reason_to_wait` before approving: a suggestion with no tags, or only the contracts review tag, stays `pending`. An approval with `change_source="automation"` also raises before the PATCH if none of the tag names resolves to an ID. A manual approval may still remove all tags.

**Rationale:** Both failures looked like a suggestion without tags, and auto-apply sent `tags: []`, which removes every tag of the document. Without the entity lists the model does not see the current tags either, so a partial result would be wrong too.

**Limits:** If only some tags resolve, the others are still dropped. Retries of a failed analysis: D-74. Custom fields that Paperless does not have are removed before the reply is judged, so they are no value (D-75).

**Rule:** No usable reply or no entity lists: raise, store nothing. An automated write never sends `tags: []`. New conditions for waiting go into `reason_to_wait`.

---

## D-74 · Automation records the outcome of each analysis and retries failures

**Decision:** `analysis_state.py` alone decides which inbox documents the poller and the batch job analyze. `document_tracking.analysis_status` is NULL (never analyzed; the row may come from an embed), `seen` (tracked before outcomes were recorded: batch job only), `retry`, `failed` or `done`. Before a run, `retry` is committed with the attempt counted and the next time set, so a crash counts as a failed attempt. 5 attempts, with pauses of 5 minutes, 30 minutes, 2 hours and 12 hours; constants, no setting. `done` as soon as the suggestion is queued: a failed auto-apply leaves it `pending`, because a retry would create a second one. A 404 for the document itself removes the row. An in-process set keeps poller, batch job and manual retry off the same document. Migration 016 marks old rows `done` if an analysis is known, otherwise `seen`.

A `failed` document can be retried by hand: one attempt each through the poller's analysis function, also without inbox tag or automation; the row stays `failed` until it succeeds. The documents are reserved in the in-process set when the request arrives, so a second request starts none of them again. A queued manual analysis turns a `retry` or `failed` row into `done`, and a failure reported after that is ignored. `last_attempt_at` (migration 017) dates the last automated or retried attempt.

**Rationale:** A row meant "never again" to the poller, whether the analysis had failed or only an embed had written the row, and the batch job analyzed the poller's documents a second time.

**Limits:** The in-process set assumes one process. `last_analysis_error` keeps the message only of errors known not to quote the reply or the document; of others the type and HTTP status.

**Rule:** A tracking row says nothing about an analysis; `analysis_status` does. Don't select documents for automated analysis anywhere else.

---

## D-75 · The model fills custom fields, it never invents them

**Decision:** `llm_output.keep_existing_custom_fields` cleans the parsed reply before it is judged (D-73): only custom fields that exist in Paperless stay, matched ignoring case and surrounding spaces and stored in Paperless' spelling; `field_notes` follow. Without definitions (none, or the list could not be read) none stay. A dropped `created` or `Date / Created` with a valid date becomes the document date, unrated, if the reply has no valid `created`. On approval, `custom_field_values` never creates a field named like a built-in one (title, tags, correspondent, document type, storage path, created, `Date / Created`, content), which also covers suggestions queued earlier.

**Rationale:** A reply with a custom field `created` became a new text field on approval, and the document date stayed unchanged.

**Limits:** A user can still rename a row in the queue to create a field of any other name. An existing field with a built-in name works as everywhere. If the definitions cannot be read, an existing field called `created` is not seen, and its date can become the document date.

**Rule:** Keep only custom field names Paperless has. Approval never creates a custom field named like a built-in field.

---

## D-76 · Auto-apply writes only what the model is sure of

**Decision:** `auto_apply_scope` is `confident` (default, also for existing installations) or `all`. With `confident`, `auto_apply.reason_to_wait` lets a suggestion through only if every field with a value (title, tags, correspondent, document type, storage path, created, each `cf:<name>`) is rated `high` in `confidence_json`; a missing rating is not `high` (D-53). One doubtful field keeps the whole suggestion `pending`. With either scope it waits without tags (D-73) or with transcribed document text, and empty custom fields are removed before an applied suggestion is queued. A waiting one keeps them. The contracts enricher rates its values `high`, because they passed its certainty gate (D-68). Bulk approve (D-54) is unchanged.

**Rationale:** A correspondent rated `low` was written like one rated `high`, and an empty custom field cleared a value a person had set. A partly written suggestion would leave the rest without a card in the queue. Transcribed text has no rating.

**Limits:** The rating is the model's own judgement and is not calibrated (measure it with the suggestion eval, D-44). A document date rescued from an invented field (D-75) is unrated, so it waits.

**Rule:** An automated write is all of a suggestion or nothing. New conditions for waiting go into `reason_to_wait`, which names fields and never values. Code that adds a value to a suggestion rates it, or the suggestion waits.

---

## D-77 · One amount per document, detection never guesses

**Decision:** `backend/amounts/` says which custom fields hold amounts and reads them. `discovery_amount_fields` lists them in order of priority; empty means detection: total-named fields (`monetary` first, then `float`/`integer`/`string`), else the only `monetary` field. A name counts only if every word of it (`normalise_name`, D-49) is a known total word or qualifier. Names of parts (tax, net, discount …) never count, also not in the fallback. To exclude a part, some stems are also found inside a word ("Versandgebühr", "消費税額"); total words stay whole words. A tax word is allowed only as "total … incl. VAT" or "total VAT included", so that "Included VAT amount" is the tax. The only-`monetary`-field fallback is also off when a left-out `monetary` name says that something is included (incl., with, after, 込, 内税 …): "Total incl. 20% VAT" may be the real total, so the other field would be a guess. That also makes "Included VAT amount" next to one other field `ambiguous`. A document has one amount, from the first filled field; if that one is unreadable, so is the document. Values are `Decimal`, sums are per currency, an unknown currency is a group of its own.

**Rationale:** Net and gross added together count twice, and a wrong field or a guessed `1.234` gives a sum that looks right. A missing field shows on the settings page and can be chosen.

**Limits:** The word lists are closed, so an unusual name (also a total with an extra word) is not detected. In the fallback that cuts both ways: if a real total is left out as a part, in a wording the lists do not know, the other `monetary` field is detected. Thousands separators without a decimal part (`1,000`) are unreadable in text fields, also for currencies without decimals.

**Rule:** Read amounts only through `backend/amounts/`. In doubt: no field, unreadable value. Don't fall through to the next field and don't switch from a stale choice to detection.
