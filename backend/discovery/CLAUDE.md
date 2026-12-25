# Discovery — local rules

Semantic search, chat over the archive, sessions and long-term memories.
General rules: root `CLAUDE.md`.

- `router.py` holds the routes (`make_router(require_perm)`), `service.py` the logic that
  is also used outside HTTP (the scheduler's session expiry), `prompts.py` the prompts.
- Every route depends on `require_perm("can_discover")`.
- CRUD routes take `Depends(get_session)`. `discover` and `delete_discover_session` use
  `AsyncSessionLocal()`, a known exception to D-05; don't copy it.
- `sources` is built in citation order: `[1]` in the answer is `sources[0]`. The frontend
  (`MarkdownText`) relies on it.
- Memory retrieval, summarising and saving the session are best effort: log a warning and
  still answer.
- Pyright is strict here (D-37).
