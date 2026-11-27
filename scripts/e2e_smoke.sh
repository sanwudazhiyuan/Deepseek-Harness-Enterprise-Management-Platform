#!/usr/bin/env bash
# Browser smoke test for the portal and the admin console.
#
# Creates a throwaway database, applies the migrations, builds the web bundle,
# starts the API serving that bundle, runs the Playwright suite against it, and
# stops the server again. The development containers from
# docker-compose.dev.yml must already be running; use scripts/dev-db.sh first.
#
# The fixture admin is seeded with DSHP_ADMIN_FORCE_PASSWORD_CHANGE=0 so the
# browser can exercise the console; production keeps the forced rotation.

set -euo pipefail

repo_root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$repo_root"

if [ -x ".venv/Scripts/python.exe" ]; then
  python=".venv/Scripts/python.exe"
elif [ -x ".venv/bin/python" ]; then
  python=".venv/bin/python"
else
  echo "error: project virtualenv interpreter not found under .venv" >&2
  exit 1
fi

port="${DSHP_E2E_PORT:-8099}"
base_url="http://127.0.0.1:${port}"
database_url="postgresql+asyncpg://dshp:dshp@127.0.0.1:55432/dshp_e2e"
compose=(docker compose -p dshp-dev -f docker-compose.dev.yml)

echo "==> ensuring the development database containers are running"
"${compose[@]}" up -d --wait

echo "==> recreating the fixture database dshp_e2e"
"${compose[@]}" exec -T postgres psql -U dshp -d postgres -v ON_ERROR_STOP=1 \
  -c "drop database if exists dshp_e2e" \
  -c "create database dshp_e2e" >/dev/null

echo "==> building the web bundle"
pnpm --dir web build

echo "==> applying migrations to dshp_e2e"
DSHP_DATABASE_URL="$database_url" "$python" -m alembic upgrade head

export DSHP_DATABASE_URL="$database_url"
export DSHP_PUBLIC_AUTHORITY="$base_url"
export PLATFORM_MASTER_KEY="$("$python" -c \
  'import base64, os; print(base64.b64encode(os.urandom(32)).decode())')"
export DSHP_STATIC_DIR="$repo_root/web/dist"
export DSHP_DATA_ROOT="$repo_root/.e2e/data"
export DSHP_ADMIN_USERNAME="e2e-admin"
export DSHP_ADMIN_PASSWORD="E2ePassword123!"
export DSHP_ADMIN_FORCE_PASSWORD_CHANGE="0"

mkdir -p "$DSHP_DATA_ROOT" "$repo_root/.e2e"
log="$repo_root/.e2e/server.log"

echo "==> starting the API on ${base_url}"
"$python" -m uvicorn platform_api.main:create_app --factory \
  --host 127.0.0.1 --port "$port" >"$log" 2>&1 &
server_pid=$!

cleanup() {
  kill "$server_pid" 2>/dev/null || true
  wait "$server_pid" 2>/dev/null || true
}
trap cleanup EXIT

# Unauthenticated /api/auth/me answers 401, which is exactly the signal that
# the app is serving; anything else means it is not ready (or has crashed).
status=""
for _ in $(seq 1 120); do
  status="$(curl -s -o /dev/null -w '%{http_code}' "${base_url}/api/auth/me" || true)"
  if [ "$status" = "401" ]; then
    break
  fi
  sleep 0.25
done
if [ "$status" != "401" ]; then
  echo "error: the API did not become ready (last status: ${status})" >&2
  tail -n 20 "$log" >&2 || true
  exit 1
fi

echo "==> running Playwright"
DSHP_E2E_BASE_URL="$base_url" \
DSHP_E2E_USERNAME="$DSHP_ADMIN_USERNAME" \
DSHP_E2E_PASSWORD="$DSHP_ADMIN_PASSWORD" \
  pnpm --dir web e2e

echo "==> e2e smoke passed"