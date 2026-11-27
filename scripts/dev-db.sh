#!/usr/bin/env bash
# Start the development PostgreSQL and Redis containers and wait until both
# healthchecks pass.
#
# The host ports are non-default because another application owns 5432 and
# 6379 on this machine; see docker-compose.dev.yml for details.

set -euo pipefail

repo_root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$repo_root"

# --wait blocks on the healthchecks defined in the Compose file, so no manual
# polling or sleeping is needed here.
docker compose -p dshp-dev -f docker-compose.dev.yml up -d --wait

cat <<'EOF'
Development database services are ready.

Export these into your shell:

  export DSHP_DATABASE_URL=postgresql+asyncpg://dshp:dshp@127.0.0.1:55432/dshp
  export DSHP_TEST_DATABASE_URL=postgresql+asyncpg://dshp:dshp@127.0.0.1:55432/dshp_test
  export DSHP_REDIS_URL=redis://127.0.0.1:56379/0

The integration suite requires DSHP_TEST_DATABASE_URL to point at a dedicated,
empty database: it refuses a schema that already has tables and downgrades the
schema to empty after each test.

If a previous run was killed hard and the test database is left dirty, reset it
with:

  docker compose -p dshp-dev -f docker-compose.dev.yml exec -T postgres \
    psql -U dshp -d dshp_test -c 'drop schema public cascade; create schema public'

For a full reset (this deletes the development database as well):

  docker compose -p dshp-dev -f docker-compose.dev.yml down -v
EOF