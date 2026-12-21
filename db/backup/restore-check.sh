#!/bin/sh
# Prove a backup restores: load it into a throwaway database, compare row counts with the
# live one, drop it. `make restore-check FILE=backups/nivesh-....dump`. Touches nothing live.
set -eu

file="${1:?usage: restore-check.sh <dump file>}"
check="${RESTORE_CHECK_DB:-nivesh_restore_check}"
export PGHOST="${PGHOST:-db}"
export PGUSER="${POSTGRES_USER:-nivesh}"
export PGDATABASE="${POSTGRES_DB:-nivesh}"
export PGPASSWORD="${POSTGRES_PASSWORD:-nivesh}"
schema="${RESTORE_CHECK_SCHEMA:-public}"

psql -q -X -v ON_ERROR_STOP=1 -d postgres -c "DROP DATABASE IF EXISTS \"$check\""
psql -q -X -v ON_ERROR_STOP=1 -d postgres -c "CREATE DATABASE \"$check\""
trap 'psql -q -X -d postgres -c "DROP DATABASE IF EXISTS \"$check\"" >/dev/null 2>&1 || true' EXIT
pg_restore --no-owner --no-acl --exit-on-error --dbname="$check" "$file"

status=0
for t in securities daily_prices fundamentals council_runs council_verdicts agent_outputs \
         council_calls llm_usage track_record_runs; do
    live=$(psql -X -At -c "SELECT count(*) FROM \"$schema\".\"$t\"" 2>/dev/null || echo "?")
    got=$(psql -X -At -d "$check" -c "SELECT count(*) FROM \"$schema\".\"$t\"" 2>/dev/null || echo "?")
    note=""
    if [ "$got" = "?" ]; then note="  MISSING"; status=1; fi
    printf '%-20s live %10s  restored %10s%s\n' "$t" "$live" "$got" "$note"
done
if [ "$status" -eq 0 ]; then
    echo "restore check passed: $file restores; restored counts can trail live ones by the rows added since"
else
    echo "restore check FAILED: tables missing from $file" >&2
fi
exit "$status"
