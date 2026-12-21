#!/bin/sh
# Replace the live database with a backup. Destructive: everything since the backup is
# lost. `make restore FILE=... CONFIRM=yes` stops the services first and runs migrate
# after, which re-applies the roles' grants.
set -eu

file="${1:?usage: restore.sh <dump file>}"
[ "${CONFIRM:-}" = "yes" ] || { echo "refusing: set CONFIRM=yes to replace the live database with $file" >&2; exit 2; }
export PGHOST="${PGHOST:-db}"
export PGUSER="${POSTGRES_USER:-nivesh}"
export PGPASSWORD="${POSTGRES_PASSWORD:-nivesh}"
db="${POSTGRES_DB:-nivesh}"

pg_restore --list "$file" >/dev/null
psql -q -X -v ON_ERROR_STOP=1 -d postgres -c "DROP DATABASE IF EXISTS \"$db\" WITH (FORCE)"
psql -q -X -v ON_ERROR_STOP=1 -d postgres -c "CREATE DATABASE \"$db\""
pg_restore --no-owner --no-acl --exit-on-error --dbname="$db" "$file"
echo "restored $db from $file"
