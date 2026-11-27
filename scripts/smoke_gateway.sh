#!/usr/bin/env bash
# Smoke-test the production llm-gateway image on the dsh network.
#
# Only postgres, redis, and llm-gateway are started (`--no-deps`): building the
# platform-api image needs apt-get (git), which is unavailable in constrained
# environments, and the gateway's readiness does not require it. The
# docker-compose.yml service still declares the platform-api healthy dependency,
# so a real deployment cannot start the gateway against an unmigrated database.
#
# Every value docker-compose.yml requires through ${VAR:?...} has a FIXED
# smoke-only default here, overridable from the environment. They are stable
# rather than random because a persistent `dshp-smoke_dshp_pg` volume keeps the
# password from its first initialisation: a per-run random password would make
# every later run silently unable to authenticate while /healthz still passes.
# The names say `smoke-dev` on purpose; NEVER use these values in production.
#
# ISOLATION: the script runs under its own Compose project `dshp-smoke`, never
# `dshp`, so the exported smoke credentials cannot rebuild a real deployment's
# postgres/redis/llm-gateway (and cannot bake the smoke password into a real
# volume). docker-compose.smoke.yml renames the explicitly named `dsh-net`
# network to `dsh-net-smoke`; `-p` alone does not rename a network with a
# `name:`. If the real `dshp` project has running services, its 172.29.0.0/24
# network would also overlap the smoke network's subnet, so the script refuses
# to run unless DSHP_SMOKE_ALLOW_SHARED=1 is set.
#
# The script never deletes volumes; run the printed teardown command by hand.
set -euo pipefail

repo_root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$repo_root"

export POSTGRES_PASSWORD="${POSTGRES_PASSWORD:-dshp-smoke-dev-postgres-password}"
export DSHP_ADMIN_PASSWORD="${DSHP_ADMIN_PASSWORD:-dshp-smoke-dev-admin-password}"
export PLATFORM_MASTER_KEY="${PLATFORM_MASTER_KEY:-ZHNocC1zbW9rZS1kZXYtbWFzdGVyLWtleS0zMmJ5dGU=}"
export PLATFORM_SERVICE_TOKEN="${PLATFORM_SERVICE_TOKEN:-dshp-smoke-dev-service-token-not-for-production}"

echo "WARNING: using built-in smoke-only credentials; never use these defaults in production." >&2

compose=(docker compose -p dshp-smoke -f docker-compose.yml -f docker-compose.smoke.yml)
teardown="docker compose -p dshp-smoke -f docker-compose.yml -f docker-compose.smoke.yml down -v"

# Hard guard: never run alongside a live `dshp` deployment. The smoke exports
# smoke-only credentials, and its 172.29.0.0/24 network cannot coexist with the
# deployment's identical subnet. `-p` keeps our objects separate, but the guard
# makes the operator acknowledge the shared host explicitly.
dshp_running="$(docker compose -p dshp -f docker-compose.yml ps -q 2>/dev/null || true)"
if [[ -n "$dshp_running" && "${DSHP_SMOKE_ALLOW_SHARED:-0}" != "1" ]]; then
  cat >&2 <<'EOF'
Refusing to run: the Compose project `dshp` has running services.
This smoke exports smoke-only credentials and creates a network on 172.29.0.0/24,
which overlaps the real deployment's dsh-net subnet. Running both could
interfere with the live stack. Stop `dshp` first, or set DSHP_SMOKE_ALLOW_SHARED=1
to override only if you understand and accept that risk.
EOF
  exit 1
fi

"${compose[@]}" build llm-gateway
"${compose[@]}" up -d --no-deps postgres redis llm-gateway

# Probe BOTH listeners: the public one the gateway healthcheck knows about and
# the internal control listener, which must come up too.
healthy=0
for ((attempt = 1; attempt <= 60; attempt++)); do
  if "${compose[@]}" exec -T llm-gateway python -c '
import urllib.request
for url in ("http://172.29.0.20:8000/healthz", "http://172.29.0.20:8002/healthz"):
    urllib.request.urlopen(url, timeout=2)
' >/dev/null 2>&1; then
    healthy=1
    break
  fi
  sleep 2
done
if [[ "$healthy" -ne 1 ]]; then
  echo "gateway did not become healthy on both listeners (8000, 8002)" >&2
  "${compose[@]}" logs --tail=50 llm-gateway >&2 || true
  exit 1
fi
echo "gateway healthy on both listeners"

# Health alone only proves the HTTP process is up. Prove the database path the
# gateway actually uses works: the required schema must exist (platform-api
# owns migrations and is skipped by --no-deps), and a real model-list request
# must reach the virtual_keys query and return 401 for a nonexistent key.
if ! "${compose[@]}" exec -T llm-gateway python - <<'PY'
import asyncio
import os
import sys
import urllib.error
import urllib.request

import asyncpg

url = os.environ["DSHP_DATABASE_URL"].replace(
    "postgresql+asyncpg://", "postgresql://"
)

# Tables the gateway queries on its live request path: authentication
# (virtual_keys -> instances -> projects), model routing (model_routes,
# project_models), quota admission (project_quota_periods), metering
# (usage_records), and the audit trail the files path writes to
# (audit_events). An unmigrated database makes every /gw/v1/models call 503,
# so `SELECT 1` alone is not a meaningful readiness signal.
REQUIRED_TABLES = (
    "public.virtual_keys",
    "public.instances",
    "public.projects",
    "public.model_routes",
    "public.project_models",
    "public.project_quota_periods",
    "public.usage_records",
    "public.audit_events",
)

NONEXISTENT_KEY = "dshp_aaaaaaaa_smoke-nonexistent"


def probe_models_list() -> int:
    """Prove virtual_keys exists and its query executes: expect a 401."""
    request = urllib.request.Request(
        "http://172.29.0.20:8000/gw/v1/models",
        headers={"x-api-key": NONEXISTENT_KEY},
    )
    try:
        urllib.request.urlopen(request, timeout=5)
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            return 0
        print(
            f"gateway probe FAILED: expected 401 for a nonexistent key, got {exc.code}",
            file=sys.stderr,
        )
        return 1
    except Exception as exc:  # redacted: never echo URLs/DSNs or values
        print(
            f"gateway probe FAILED: {type(exc).__name__}", file=sys.stderr
        )
        return 1
    print(
        "gateway probe FAILED: expected 401 for a nonexistent key, got 2xx",
        file=sys.stderr,
    )
    return 1


async def main() -> int:
    try:
        conn = await asyncpg.connect(url, timeout=10)
    except Exception as exc:  # redacted: the URL carries the password
        print(
            f"database probe FAILED: cannot connect ({type(exc).__name__})",
            file=sys.stderr,
        )
        return 1
    try:
        value = await conn.fetchval("SELECT 1")
        if value != 1:
            print(f"database probe FAILED: SELECT 1 returned {value!r}", file=sys.stderr)
            return 1
        missing = [
            table
            for table in REQUIRED_TABLES
            if await conn.fetchval("SELECT to_regclass($1)", table) is None
        ]
    except Exception as exc:  # redacted: the URL carries the password
        print(
            f"database probe FAILED: query error ({type(exc).__name__})",
            file=sys.stderr,
        )
        return 1
    finally:
        await conn.close()
    if missing:
        print(
            "database probe FAILED: missing tables: " + ", ".join(missing),
            file=sys.stderr,
        )
        print(
            "  the database is not migrated; platform-api owns that step and "
            "this smoke skips it with --no-deps.",
            file=sys.stderr,
        )
        print(
            "  apply migrations from an environment that can reach this "
            "database, e.g. `DSHP_DATABASE_URL=<dsn> alembic upgrade head`",
            file=sys.stderr,
        )
        return 1
    print("database probe ok (SELECT 1, required tables present)")
    if await asyncio.to_thread(probe_models_list) != 0:
        return 1
    print("gateway probe ok (401 for a nonexistent virtual key)")
    return 0


raise SystemExit(asyncio.run(main()))
PY
then
  "${compose[@]}" logs --tail=50 llm-gateway >&2 || true
  exit 1
fi

echo "gateway smoke passed"
echo "teardown: $teardown"
