#!/usr/bin/env bash
# Run the pre-push gates: check.sh [all|backend|frontend]   (default: all)
#
# Prints one PASS/FAIL line per gate, keeps the full output in a new log directory under
# $TMPDIR, runs every gate even after a failure and exits 1 if any of them failed.
# Needs uv, node (pyright) and npm on PATH, and `npm ci` run once in frontend/.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

target=${1:-all}
case $target in
  all | backend | frontend) ;;
  *)
    echo "usage: $0 [all|backend|frontend]" >&2
    exit 2
    ;;
esac

log_dir=$(mktemp -d "${TMPDIR:-/tmp}/piq-check.XXXXXX")
failed=0

# name, command...
gate() {
  local name=$1 log="$log_dir/$1.log"
  shift
  if "$@" >"$log" 2>&1; then
    echo "PASS $name"
  else
    echo "FAIL $name (log: $log)"
    failed=1
  fi
}

# A subshell body, so the cd does not leak into later gates.
in_frontend() (
  cd frontend && "$@"
)

if [[ $target != frontend ]]; then
  gate uv-lock uv lock --check
  # --frozen: a plain uv run would silently rewrite an outdated uv.lock.
  gate ruff uv run --frozen ruff check backend
  gate pyright uv run --frozen pyright
  gate module-map python3 scripts/gen-module-map.py --check
  gate config-getattr scripts/check-config-getattr.sh
  # Paths, ignores and the allowlist: [tool.vulture] in pyproject.toml.
  gate vulture uv run --frozen vulture
  gate bandit uv run --frozen bandit -rq backend --severity-level medium
  gate pytest uv run --frozen pytest -q
fi
# Repository-wide, so they run for every target.
gate outgoing scripts/check-outgoing.sh
gate file-size python3 scripts/check-file-size.py
# Scans backend/ and frontend/src/ (frontend/.jscpd.json).
gate jscpd in_frontend npm run jscpd
if [[ $target != backend ]]; then
  # --no: fail instead of downloading a package when node_modules is missing.
  gate tsc in_frontend npx --no -- tsc --noEmit
  gate eslint in_frontend npm run lint
  gate knip in_frontend npm run knip
  gate i18n in_frontend npm run check:i18n
  gate vitest in_frontend npm test
fi

echo "logs: $log_dir"
exit "$failed"
