#!/usr/bin/env bash
# Import a data-only dump of the old `sessions` table and convert it.
#
#   Old box:  docker compose exec -T postgres \
#               pg_dump -U rrweb_user -d rrweb_db --data-only -t sessions | gzip > legacy_sessions.sql.gz
#   New box:  ./migrations/import_legacy.sh legacy_sessions.sql.gz
#
# Run from rrweb-poc/ with the stack up (the backend creates the new tables).
# Re-runnable. Drop legacy_sessions yourself once you've checked the result.
set -euo pipefail
dump=${1:?usage: $0 <legacy_sessions.sql.gz>}
cd "$(dirname "$0")/.."
psql() { docker compose exec -T postgres psql -U rrweb_user -d rrweb_db -v ON_ERROR_STOP=1 -q "$@"; }

psql < migrations/000_legacy_table.sql
# </dev/null: `docker compose exec -T` forwards stdin, so a bare call would
# swallow whatever the caller pipes in after it.
if [ "$(psql -tAc 'SELECT count(*) FROM legacy_sessions' </dev/null)" = 0 ]; then
    gzip -dc "$dump" | sed 's/^COPY public\.sessions /COPY public.legacy_sessions /' | psql -o /dev/null
fi
psql < migrations/001_split_events.sql
psql -c 'SELECT count(*) AS visits, sum(event_count) AS events FROM sessions' </dev/null
