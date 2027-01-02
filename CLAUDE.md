# Paperless IQ — Claude Context

Read at the start of every session: where the documentation is and which rules keep the
codebase consistent.

## Documentation

| File | What it covers |
|------|---------------|
| `docs/ARCHITECTURE.md` | System diagram, backend module notes, frontend tree, key data flows, async patterns, security |
| `docs/MODULE_MAP.md` | Generated: every backend module with summary, size and public names |
| `docs/DECISIONS.md` | Design decisions — each has Decision, Rationale and an explicit Rule |
| `docs/SETTINGS.md` | User-facing reference for every setting and its caveats; mirrored to the GitHub Wiki |
| `docs/RELEASING.md` | How to cut a release, where the version lives |

**Before a refactor, read the index at the top of `docs/DECISIONS.md` and every section that
applies.** Its rules fix real bugs.

Three directories have their own `CLAUDE.md` with local rules. It is only loaded when you
work there, so **read it before you change anything in that directory**:
`backend/discovery/`, `backend/firefly/`, `frontend/src/`.

Shared slash commands are in `.claude/commands/`. `.claude/settings.json` holds only `deny`
rules: a committed `allow` rule would pre-approve code from whatever branch is checked out.
Personal rules go in `.claude/settings.local.json` (ignored).

## Non-negotiable Rules

Violating these causes data loss, security issues or silent breakage.

- **Sessions (D-05):** route handlers use `session: AsyncSession = Depends(get_session)`;
  background tasks and lifespan use `async with AsyncSessionLocal() as db`.
- **Credentials** are Fernet-encrypted (`backend/providers/encryption.py`). Never log or
  return plaintext. The `__KEEP__` sentinel in Bedrock payloads means "keep the stored
  value". `PAPERLESS_TOKEN` lives in the environment only, never in the settings DB.
- **Settings save (D-13):** `handleSubmit` in `SettingsPage.tsx` merges `{...s}` (server),
  then `fd.forEach` (form fields), then explicit React state, which always wins. Never
  reorder the last two.
- **Schema changes** need an Alembic migration (`alembic revision --autogenerate`), never
  inline `ALTER`/`create_all` (D-21).
- **The repository is public.** Invent test data; never derive it from real documents.

## Module Map (`backend/`)

```
main.py             logging, lifespan, middleware, include_router; no routes or loops (D-33)
app_state.py        get_app_state(app): the only way to reach app.state (D-30)
permissions.py      require_perm, base access check, module permission gates
background.py       spawn(coro): the way to start fire-and-forget work
scheduler.py        every background and cron loop (D-02, D-31)
analysis_state.py   which inbox documents are analyzed, outcome and retries (D-74)
indexing.py         vector indexing, schedule_reembed(), drift re-index (D-22)
analyzer.py         DocumentAnalyzer: fetch → prompt → LLM → persist
paperless_client.py the one way to talk to Paperless (D-15)
grooming.py         dedup, descriptions, entity embedding, mismatch scan
protocols.py        LLMProvider, VectorStore, Reranker as typing.Protocol
vector_factory.py   make_vector_store(): single construction point (D-20)
vectors/            vector stores and their shared retrieval pipeline (D-34)
routers/            API routes by area, each with make_router(require_perm, …)
providers/          LLM adapters
discovery/          semantic search, chat, sessions, memories
amounts/            which custom fields hold a document's amount; reading and adding them (D-77)
eval/               eval CLI: retrieval via the Discovery route (D-43), suggestions (D-44), contracts
contracts/          optional contracts module (D-28): certainty gate (D-67), analysis (D-68), proposals (D-70), setup
firefly/            optional Firefly III module (D-28)
```

`orm_models.py` (SQLAlchemy) and `models.py` (Pydantic API models) stay separate (D-14).
`frontend/` is the React app. All other modules: `docs/MODULE_MAP.md`.

## Backend Invariants

- `_fetch_entity_context()` returns the prompt string plus three raw entity lists. Always
  pass `doc_meta`, and hand the lists to `_apply_creation_policy` (no second API calls).
- Compare entity names only through `name_matching.py` (D-49).
- Need `id → name`? Use `list_entities_with_map()`, not `list_entities()`.
- In `analyze()`, OCR text is `doc_meta.get("content", "")`; no `get_document_ocr_text()`.
- One Ollama `AsyncClient` per `OllamaProvider`, never one per request. The Bedrock client
  is cached and rebuilt once on `ExpiredTokenException`.
- Provider adapters implement the `LLMProvider` protocol structurally; no inheritance.
- Scheduled work is a cron job via `_cron_loop(name, get_expr, run_job)` (D-02).
- Re-embed through `schedule_reembed()`, never inline in a route or merge (D-22).
- Grooming entity vectors are JSON on `EntityDescriptionORM`, not a vector collection;
  entity → document uses `query_chunks_by_vector` and `best_chunks_by_vector`.

## Before You Commit / Push

Run `make check` (or `scripts/check.sh`) and fix every `FAIL` before pushing. It needs
`uv`, `node`, `npm` and one `npm ci` in `frontend/`. It prints one line per gate and names
the log of a failed one. CI (`.github/workflows/test.yml`) additionally audits
dependencies (that step stays last, D-26), builds and smoke-tests the frontend, and
smoke-tests the optional extras when Python dependencies change.

- Ruff `per-file-ignores` only shrink (D-36): fix, or `# noqa` with a reason.
- Pyright errors: fix the type, or `# pyright: ignore[rule]` with a reason (D-37).
- ESLint fails on any warning; disable a false positive per line, with the reason.
- A red test is a defect, not a flake. New module-level state must be restored by the
  autouse fixture in `tests/conftest.py`.
- Update `docs/DECISIONS.md` for changed decisions, `docs/ARCHITECTURE.md` for changed
  module structure.
- After any backend `.py` change run `python3 scripts/gen-module-map.py` and commit
  `docs/MODULE_MAP.md` (D-41). On a merge conflict there, regenerate it.

`scripts/check-outgoing.sh` (part of the check, and run on every PR) rejects non-noreply
commit addresses, Claude session links, private IPv4 addresses and IBANs, **per commit**:
rewrite the offending commit. Placeholders: `192.0.2.x`, `192.168.1.x`, `10.0.0.x`,
`DE00…`. It does not check IPv6, binaries, branch or tag names or PR text. Enable it as git
hooks once per clone: `git config core.hooksPath .githooks`.

## Releasing

Follow `docs/RELEASING.md`.
