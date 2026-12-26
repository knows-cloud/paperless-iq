# Firefly III module — local rules

Optional, off by default (D-28). General rules: root `CLAUDE.md`; module overview:
`docs/ARCHITECTURE.md`.

- Routes live in `routes/`, one module per area with a `register(router, ctx)`.
  `router.py` only composes them; the call order is the route and OpenAPI order.
- Routes use `ctx.module_deps` (404 while the module is off, then `can_firefly`). The one
  exception is the connection test, which needs `can_settings` and works while off.
- Get clients with `context.client_from_config(...)` (module attribute, not a `from`
  import) so tests patch one place; `await client.aclose()` when done.
- Long runs go through the single job slot `ctx.runner`; answer `busy()` (409) while taken.
- HTTP errors carry `FireflyError.generic`, never `str(exc)`: the response body of a
  user-supplied URL must not reach the caller.
- Parse and split money as `Decimal`, never `float` (`planning.py` uses floats only for
  statistics and suggestions).
- Writes to Firefly: re-read the object first and add an audit event. A transaction
  update must list every journal of the group — Firefly deletes the ones left out.
