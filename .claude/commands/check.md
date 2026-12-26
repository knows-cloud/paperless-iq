---
description: Run the pre-push gates (make check) and report the result
argument-hint: "[backend|frontend]"
---

Run the pre-push gates from the repository root. Requested target: "$ARGUMENTS".

- Empty: `make check`
- `backend` or `frontend`: `make check-backend` / `make check-frontend`
- No `make` available: `scripts/check.sh` (same optional target argument)

Needs `uv`, `node`, `npm` and one `npm ci` in `frontend/`.

Each gate prints `PASS` or `FAIL (log: …)`. For every `FAIL`, read the named log and report
the cause. Report the exit code. Don't change code unless asked.
