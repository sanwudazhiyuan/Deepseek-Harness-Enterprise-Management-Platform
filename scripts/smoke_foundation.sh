#!/usr/bin/env bash
# End-to-end smoke test for the Phase 1 foundation.
#
# Runs the backend unit suite, prepares the dedicated integration database,
# applies the Alembic migrations to the development database, runs the
# integration suite, and builds both pnpm workspace packages. Every step is
# echoed and the script stops at the first failure.
#
# The containers from docker-compose.dev.yml must already be running; use
# scripts/dev-db.sh first.
#
# Set DSHP_SMOKE_E2E=1 to also run the browser E2E suite (scripts/e2e_smoke.sh)
# as the final step. It is opt-in because it needs Docker and the Playwright
# browser binaries and is slower than the rest of the smoke run.

set -euo pipefail

repo_root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$repo_root"

# Use the project virtualenv interpreter, detected by file existence so the
# script works on Windows and POSIX hosts.
if [ -x ".venv/Scripts/python.exe" ]; then
  python=".venv/Scripts/python.exe"
  venv_install='python -m venv .venv && .venv/Scripts/pip install -e ".[dev]"'
elif [ -x ".venv/bin/python" ]; then
  python=".venv/bin/python"
  venv_install='python -m venv .venv && .venv/bin/pip install -e ".[dev]"'
else
  echo "error: project virtualenv interpreter not found under .venv" >&2
  echo '  create it with: python -m venv .venv && .venv/Scripts/pip install -e ".[dev]"' >&2
  echo '  (on POSIX:     python -m venv .venv && .venv/bin/pip install -e ".[dev]")' >&2
  exit 1
fi

# Toolchain preflight: fail early with an actionable message instead of a
# confusing error halfway through the run.
if ! command -v node >/dev/null 2>&1; then
  echo "error: node is not installed or not on PATH" >&2
  echo "  install Node.js >= 24.9" >&2
  exit 1
fi
if ! node -e 'const [major, minor] = process.versions.node.split(".").map(Number); process.exit(major > 24 || (major === 24 && minor >= 9) ? 0 : 1)'; then
  echo "error: Node.js >= 24.9 is required (found $(node --version))" >&2
  exit 1
fi

if ! command -v pnpm >/dev/null 2>&1; then
  echo "error: pnpm is not installed or not on PATH" >&2
  echo "  enable it with: corepack enable && corepack prepare pnpm@9.15.0 --activate" >&2
  exit 1
fi

if ! "$python" -c "import pytest" >/dev/null 2>&1; then
  echo "error: $python cannot import pytest; backend dependencies are not installed" >&2
  echo "  install them with: $venv_install" >&2
  exit 1
fi

export DSHP_DATABASE_URL="${DSHP_DATABASE_URL:-postgresql+asyncpg://dshp:dshp@127.0.0.1:55432/dshp}"
export DSHP_TEST_DATABASE_URL="${DSHP_TEST_DATABASE_URL:-postgresql+asyncpg://dshp:dshp@127.0.0.1:55432/dshp_test}"
export DSHP_REDIS_URL="${DSHP_REDIS_URL:-redis://127.0.0.1:56379/0}"

compose=(docker compose -p dshp-dev -f docker-compose.dev.yml)

echo "==> [1/7] backend unit and API tests"
"$python" -m pytest tests/unit tests/api -q

echo "==> [2/7] ensuring the dshp_test database exists"
# Integration tests need their own database: they refuse to run against a
# database whose `public` schema already contains tables, and they downgrade
# that schema back to empty after each test. Sharing the development database
# would therefore destroy real data, while an already-migrated test database
# would be rejected on the next run. Only provision locally when the URL points
# at the local Compose endpoint.
case "$DSHP_TEST_DATABASE_URL" in
  *127.0.0.1:55432/dshp_test*)
    test_db_exists="$("${compose[@]}" exec -T postgres psql -U dshp -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname='dshp_test'")"
    if [ -z "$test_db_exists" ]; then
      echo "    creating database dshp_test"
      "${compose[@]}" exec -T postgres createdb -U dshp dshp_test
    else
      echo "    database dshp_test already exists"
    fi
    ;;
  *)
    echo "    skipping local provisioning; DSHP_TEST_DATABASE_URL points elsewhere"
    ;;
esac

echo "==> [3/7] applying Alembic migrations to the development database"
"$python" -m alembic upgrade head

# The integration suite refuses a non-empty schema and only cleans up on a
# normal exit. If a previous run was killed hard, reset the test database:
#   docker compose -p dshp-dev -f docker-compose.dev.yml exec -T postgres \
#     psql -U dshp -d dshp_test -c 'drop schema public cascade; create schema public'
# For a full reset (this also deletes the development database):
#   docker compose -p dshp-dev -f docker-compose.dev.yml down -v
echo "==> [4/7] backend integration tests"
"$python" -m pytest tests/integration -q -m integration

# Delete stale artifacts before building: a build that silently writes nothing
# must not pass because an old gitignored artifact is still present.
echo "==> [5/7] building web"
rm -rf web/dist plugin/lib
pnpm --dir web build
if [ ! -f web/dist/index.html ]; then
  echo "error: web build did not produce web/dist/index.html" >&2
  exit 1
fi

echo "==> [6/7] building plugin"
pnpm --dir plugin build
for artifact in plugin/lib/index.js plugin/lib/client.js; do
  if [ ! -f "$artifact" ]; then
    echo "error: plugin build did not produce $artifact" >&2
    exit 1
  fi
done

echo "==> [7/7] browser E2E (opt-in)"
if [ "${DSHP_SMOKE_E2E:-0}" = "1" ]; then
  bash scripts/e2e_smoke.sh
else
  echo "    skipped; set DSHP_SMOKE_E2E=1 to run scripts/e2e_smoke.sh (needs Docker + Playwright)"
fi

echo "==> foundation smoke passed"