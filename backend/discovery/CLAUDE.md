# Discovery — local rules

Semantic search, chat over the archive, sessions and long-term memories.
General rules: root `CLAUDE.md`.

- `router.py` holds the routes (`make_router(require_perm)`), `service.py` the LLM steps
  behind them (question rewrite with its filter wishes, memory extraction; the scheduler's
  session expiry uses the latter), `filters.py` resolves those wishes against Paperless
  (`resolve_filters`; `unmatched` lists what it could not), `sessions.py` saves a turn and
  compresses old ones, `context.py` picks the passages of an answer (D-61), `citations.py`
  labels them, checks the answer's citations (D-62) and builds browser links
  (`public_deeplink`), `prompts.py` the prompts.
- Every route depends on `require_perm("can_discover")`.
- `debug: true` on `POST /api/discover` is for Paperless admins (`permissions.is_admin`);
  `debug.py` builds the reply from the store's `trace` (D-65). Don't log per chunk.
- `POST /api/discover/feedback` writes retrieval eval cases through `eval/cases.py` (D-64).
- CRUD routes take `Depends(get_session)`. `discover` and `delete_discover_session` use
  `AsyncSessionLocal()` (`discover` also through `sessions.save_turn`), a known exception to
  D-05; don't copy it.
- `sources` is built in citation order: `[1a]` in the answer is passage `a` of `sources[0]`.
  The frontend (`MarkdownText`, `SourceCard`) relies on it.
- Memory retrieval, summarising and saving the session are best effort: log a warning and
  still answer.
- Pyright is strict here (D-37).
