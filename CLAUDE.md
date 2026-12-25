# Paperless IQ — Claude Context

This file is read automatically by Claude Code at the start of every session.
It provides orientation, points to the full documentation, and lists the rules
that keep the codebase consistent.

---

## Documentation

| File | What it covers |
|------|---------------|
| `docs/ARCHITECTURE.md` | System diagram, all backend modules, frontend tree, three key data flows, async patterns, security |
| `docs/DECISIONS.md` | Design decisions — each has Decision, Rationale, and an explicit Rule |
| `docs/SETTINGS.md` | User-facing reference for every setting + its caveats (score semantics, re-index triggers, reranker cost). Mirrored to the GitHub Wiki by `.github/workflows/wiki-sync.yml`. |


**Always read `docs/DECISIONS.md` before starting a refactor.** The decisions there are not optional style preferences — they reflect real bugs that were fixed by establishing the rule.

---

## Non-negotiable Rules

These are the highest-risk rules; violating them causes data loss, security issues, or silent breakage.

### Session management (D-05)
- Route handlers: `session: AsyncSession = Depends(get_session)` — always
- Background tasks / lifespan: `async with AsyncSessionLocal() as db` — always
- Never mix the two. Never use `AsyncSessionLocal()` in a route handler.

### Async event loop (D-06)
- Use `asyncio.get_running_loop()` for `run_in_executor` calls
- `asyncio.get_event_loop()` is banned — it is deprecated and raises in Python 3.12+

### Credentials
- Credentials are Fernet-encrypted via `backend/providers/encryption.py`. Never log or return plaintext.
- The `__KEEP__` sentinel in Bedrock payloads means "don't overwrite the stored value" — the backend must honour it.
- `PAPERLESS_TOKEN` lives in the environment only; it must never appear in the settings DB.

### Settings save (D-13)
The `handleSubmit` merge order in `SettingsPage.tsx` is intentional:
1. `{...s}` — baseline from server
2. `fd.forEach` — active tab DOM fields
3. Explicit React-state assignments — always win

Do not reorder steps 2 and 3.

---

## Architecture Quick-Reference

```
backend/
  main.py            — logging setup, lifespan (starts the background tasks), middleware, include_router (D-33)
  permissions.py     — require_perm, base access check, module permission gates
  frontend_static.py — mount_frontend(app): serves the built SPA, registered last
  version.py         — _get_app_version(): installed package version
  background.py      — spawn(coro): the way to start fire-and-forget work
  indexing.py        — vector indexing, schedule_reembed(), drift re-index (D-22)
  scheduler.py       — every background loop + cron loop (D-02, D-31)
  discovery/         — router.py (make_router: search, chat, sessions, memories), service.py, prompts.py
  routers/           — documents.py (document proxy, Paperless lists, analyze), queue.py (queue, tracking, re-analyze), grooming.py, settings.py (settings, config export/import, translate, theme), users.py (auth, PIQ users), audit.py (audit log), system.py (health, version, status, reindex, migration, webhook, embeddings); each has make_router(require_perm, …)
  app_state.py       — AppState + get_app_state(app): the only way to reach app.state (D-30)
  analyzer.py        — DocumentAnalyzer pipeline (fetch → prompt → LLM → persist)
  paperless_client.py — PaperlessNGXClient: the one way to talk to Paperless (D-15)
  grooming.py        — GroomingService: dedup, descriptions, entity embedding, mismatch scan
  providers/         — 4 LLM adapters (ollama, bedrock, anthropic, openai)
  protocols.py       — LLMProvider + VectorStore + Reranker as typing.Protocol
  orm_models.py      — SQLAlchemy 2 ORM (9 tables; + entity_descriptions, grooming_dismissals)
  models.py          — Pydantic v2 API models (separate from ORM)
  vectors/           — vector stores: chroma.py, qdrant.py, bedrock_kb.py; base.py (Candidate + shared retrieval pipeline, D-34), chunking.py; import the store classes from backend.vectors
  vector_factory.py  — make_vector_store() — single construction point (see D-20)
  vector_migrate.py  — migrate_embeddings/memories without re-embedding
  db_migrate.py      — run_migrations() at startup: Alembic upgrade + auto-adopt pre-Alembic DBs (see D-21)
  rerankers.py       — LLMReranker + LocalCrossEncoderReranker + BedrockReranker (off by default)
  memory_store.py    — ChromaMemoryStore + QdrantMemoryStore + make_memory_store() factory
  alembic/           — schema migrations (env.py + versions/); run at startup (D-02 sibling)
  firefly/           — optional Firefly III module (D-28): client.py, router.py (make_router, composition only),
                       routes/ (one module per area; context.py = shared state + client_from_config)

frontend/src/
  pages/SettingsPage.tsx          — ~510-line orchestrator (all state + handleSubmit)
  pages/settings/constants.ts     — METADATA_FIELDS, LLM_MODEL_DEFAULTS, EMBED_MODEL_DEFAULTS, VECTOR_STORE_BACKENDS, CHUNK_STRATEGIES, RERANK_METHODS, QDRANT_MODES, QDRANT_QUANTIZATIONS
  pages/settings/*.tsx            — 8 tab components (pure display; exceptions: MemoriesTab + AccessControlTab own their CRUD)
  components/MarkdownText.tsx     — markdown + citation renderer (used by DiscoveryPage)
  components/InfoLabel.tsx        — label + Tooltip info icon (§9.5 pattern); use for every settings field that has a tip
  locales/{en,de,fr,es,it}/translation.json — i18n strings (react-i18next)
```

### Key invariants
- `_fetch_entity_context(document_content="", doc_meta=None)` returns `tuple[str, list[str], list[str], list[str]]` — the prompt string plus the three raw entity lists. Always pass `doc_meta` so the LLM sees current state. Pass the raw lists to `_apply_creation_policy` to avoid double API calls.
- `list_entities_with_map(entity_type)` returns `(list[str], dict[int, str])` — names plus `id→name` map for resolving document metadata integer IDs. Use this instead of `list_entities()` when you need ID resolution.
- OCR text comes from `doc_meta["content"]` (already in the metadata response). Do not call `get_document_ocr_text()` from `analyze()`.
- The Ollama `AsyncClient` is a singleton per `OllamaProvider` instance. Never create one per request.
- The Bedrock boto3 runtime client is cached and auto-invalidated on `ExpiredTokenException` with one retry.
- Any constant shared between `SettingsPage.tsx` and a tab component must live in `settings/constants.ts`, never duplicated.

---

## What NOT to Do

| Don't | Do instead |
|-------|-----------|
| `asyncio.get_event_loop()` | `asyncio.get_running_loop()` |
| `AsyncSessionLocal()` in a route handler | `Depends(get_session)` |
| Define `METADATA_FIELDS` in a tab component | Import from `settings/constants.ts` |
| `useQuery` / `useMutation` in a tab component | Lift to `SettingsPage.tsx` (except MemoriesTab and AccessControlTab CRUD) |
| `import { t } from "../i18n"` | `const { t } = useTranslation()` (react-i18next hook) |
| Add a new UI string in one language | Add to **all 5** `locales/<lang>/translation.json` files; run `npm run check:i18n` |
| Drive scheduled work off `poll_interval` / a `batch_size` flag | Cron job via `_cron_loop(name, get_expr, run_job)` (see D-02) |
| Re-embed inline in a route/merge | `schedule_reembed()` chokepoint (D-22) |
| Put grooming entity vectors in a vector collection | JSON on `EntityDescriptionORM`; `query_chunks_by_vector` for entity→doc (D-21) |
| `get_document_ocr_text()` inside `analyze()` | `doc_meta.get("content", "")` |
| `getattr(config, "x", default)` | `config.x`; the default lives in `PaperlessIQConfig` (D-35) |
| Inherit from `LLMProvider` in a provider adapter | Implement the `typing.Protocol` structurally |
| Construct `ChromaVectorStore` / `QdrantVectorStore` in `main.py` | `make_vector_store(config, provider, concurrency, providers)` |
| `vs._collection`, `vs._llm`, `vs._embed_sem` from outside `backend/vectors/` | Use Protocol methods: `vs.count()`, `vs.set_embed_provider()`, `vs.embed_health_check()`, `vs.get_indexed_chunk_counts()` |

---

## Before You Commit / Push

Run `make check` (without `make`: `scripts/check.sh`) **before pushing to GitHub** and
fix every `FAIL` — do not rely on CI to catch it. It checks that `uv.lock` matches
`pyproject.toml` (fix: `uv lock`), runs ruff, pyright, the config-access check
(`scripts/check-config-getattr.sh`, D-35), vulture (unused backend code, D-39), bandit, pytest, the outgoing-data check,
`tsc`, ESLint, knip (unused frontend code), the i18n check, the frontend tests (`npm test`),
jscpd (duplicate code in
`backend/` and `frontend/src/`, D-38) and the file-size guard (Python max. 600 lines, TSX
max. 400, D-40). `check-backend` / `check-frontend` run one side; the
outgoing-data check, the file-size guard and jscpd run for both. It prints one line per gate and names the log of
a failed one. It needs `uv`, `node` and `npm` on PATH and `npm ci` run once in `frontend/`.
A green run does not guarantee a green CI: CI also runs the dependency audits, the frontend
build with a browser smoke test (`npm run build`, `npm run smoke`) and, when Python
dependencies change, a smoke test of the optional extras.

Frontend tests (vitest + Testing Library, jsdom) sit next to the code as `*.test.tsx` and
cover logic, not looks (no snapshots). Render pages with `src/test/render.tsx` and mock
`../api`. Do not use `MantineProvider env="test"`: it unmounts inactive tabs. The app
mounts all tabs shortly after load, visited or not, so their fields are part of every
settings save (D-13).

Ruff runs an extended rule set (D-36): the legacy `per-file-ignores` in `pyproject.toml`
only shrink — fix a finding or add a `# noqa` with a reason, never a new entry.
Pyright is `basic` for `backend/` and strict for `paperless_client.py`, `app_state.py`,
`vectors/`, `routers/` and `discovery/` (D-37): fix the type, or add
`# pyright: ignore[rule]` with a reason on that line.

What the script cannot check:

1. ESLint fails on any warning. If one is a false positive, use a targeted `// eslint-disable-next-line` **plus a comment saying why** — don't relax the gate
2. A red test is a real defect, not a flake: an autouse fixture in `tests/conftest.py` restores process-wide state (settings singleton, `app.state`, module caches) after every test — add new module-level state there
3. If you changed the DB schema, generate an Alembic migration (`alembic revision --autogenerate`) — never inline `ALTER`/`create_all` (see D-21)
4. If you changed a design decision, update `docs/DECISIONS.md`
5. If you changed the module structure, update `docs/ARCHITECTURE.md`
6. Invent test data; never derive it from real bookings/documents

The repository is public. `scripts/check-outgoing.sh [range]` (default `origin/main..HEAD`)
fails on a commit e-mail or `Co-authored-by` address that is not a GitHub noreply address
(also accepted: `noreply@anthropic.com` in the trailer, `noreply@github.com` as committer
only), a Claude session link in a commit message, or a private IPv4 address or IBAN in
added lines. Each commit is checked on its own, so removing the value in a later commit is
not enough — rewrite the commit that added it. Allowed placeholders: `192.168.1.x`,
`10.0.0.x`, `192.0.2.x`, `DE00…` IBANs. It does not check IPv6 addresses, binary files,
branch names, tag metadata or PR text — review those yourself. CI runs it on every pull
request; enable the same check as `commit-msg` and `pre-push` hooks once per clone:

```bash
git config core.hooksPath .githooks
```

---

## Release Process

Releases produce a versioned Docker image published to `ghcr.io/knows-cloud/paperless-iq`
**and** an entry on the GitHub Releases page. The GitHub Actions workflow
(`.github/workflows/release.yml`) fires automatically on a `vX.Y.Z` tag: it pushes three
image tags (full semver, minor-pinned alias, `latest`) and then creates the GitHub Release.
Both come from the same tag — there is no such thing as a release with images but no
Releases entry.

### Steps to cut a release

1. **Bump the version** — update `version` in **both** files to the same value:
   - `pyproject.toml` → `version = "X.Y.Z"`
   - `frontend/package.json` → `"version": "X.Y.Z"`

2. **Run all pre-commit gates** (see above) and fix anything they surface.

3. **Get the bump onto main** — via PR (preferred; CI runs on it) or directly:
   ```bash
   git add pyproject.toml frontend/package.json
   git commit -m "chore: bump version to X.Y.Z"
   ```

4. **Tag the commit *on main*, then push the tag** — this triggers the release workflow:
   ```bash
   git fetch origin
   git tag -a vX.Y.Z origin/main -m "vX.Y.Z"   # NOT a PR-branch commit
   git push origin vX.Y.Z
   ```
   **Tag `origin/main`, never a pre-squash branch commit.** Squash-merging rewrites the
   commit, so a tag cut from the PR branch points at a SHA that isn't in main's history —
   it dangles, and every `git log <tag>..HEAD` and auto-generated changelog against it is
   wrong. `v1.0.0` was tagged this way (`a2076f9`, not on main); check with
   `git merge-base --is-ancestor vX.Y.Z^{commit} origin/main` before pushing.

5. **Verify and curate** — the Actions tab shows the `Release` workflow building the
   multi-arch image, then creating the Release. Once green, `:X.Y.Z` and `:latest` are
   live and the Releases page has an entry. The version banner shows "Update available"
   to anyone on an older image within an hour.

   The workflow's notes are **auto-generated from merged PRs** — a bare list. For any
   release with behaviour changes, edit the notes afterwards
   (`gh release edit vX.Y.Z --notes-file notes.md`) to lead with what upgraders must know.
   `v1.1.0` is the worked example of the shape to aim for.

### Version source of truth

`pyproject.toml` is the canonical version. `importlib.metadata.version("paperless-iq")`
reads it at runtime via the installed package dist-info. `frontend/package.json` must
be kept in sync manually — never bump one without the other.
CI mirrors the lint/test gates (`.github/workflows/test.yml`): on pull requests the
`outgoing` job runs `scripts/check-outgoing.sh` over the PR's commits; the backend job runs
`pip-audit`, `ruff check backend`, `pyright`, `scripts/check-config-getattr.sh`,
`vulture`, `scripts/check-file-size.py`, `bandit -rq backend --severity-level medium`, then pytest; the `extras` job smoke-tests the optional extras when Python dependencies change;
the frontend job runs `tsc`, `eslint`, `npm run check:i18n`, `npm test`, `npm run build`,
`npm run smoke` (the built app in headless Chrome), `npm run knip`, `npm run jscpd`, and **last** a delta audit
(`.github/scripts/check-npm-audit-delta.py`) that fails only on advisories the PR
*introduces*. Advisories already on `main` are caught by the daily
`.github/workflows/audit-sweep.yml`, which opens a tracking issue instead of blocking
PRs. The audit step must stay last — see D-26 for why the ordering is load-bearing.
