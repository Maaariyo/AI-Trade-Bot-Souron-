#!/bin/sh
# One database backup: the compose service `backup` runs this daily, `make backup` now.
#
# pg_dump in custom format, read back with pg_restore --list before it counts, then kept
# for BACKUP_KEEP_DAYS days, except those taken on the 1st of a month, which are kept
# BACKUP_KEEP_MONTHS months. Each run writes a job_runs row (job 'backup'), so the
# worker can raise a dashboard alert when backups stop. The dumps sit on this machine's
# disk: copy BACKUP_DIR somewhere else too (another disk or a cloud drive).
set -eu

DIR="${BACKUP_DIR:-/backups}"
KEEP_DAYS="${BACKUP_KEEP_DAYS:-14}"
KEEP_MONTHS="${BACKUP_KEEP_MONTHS:-24}"
export PGHOST="${PGHOST:-db}"
export PGUSER="${POSTGRES_USER:-nivesh}"
export PGDATABASE="${POSTGRES_DB:-nivesh}"
export PGPASSWORD="${POSTGRES_PASSWORD:-nivesh}"

started=$(date -u +%Y-%m-%dT%H:%M:%SZ)
stamp=$(date -u +%Y%m%dT%H%M%SZ)
out="$DIR/nivesh-$stamp.dump"

record() {  # status, detail: one job_runs row; a failure to record never hides the result
    printf "INSERT INTO job_runs (job_name, started_at, finished_at, status, detail) VALUES ('backup', :'started', now(), :'status', :'detail');\n" \
        | psql -q -X -v ON_ERROR_STOP=1 -v started="$started" -v status="$1" -v detail="$2" \
        || echo "could not record the backup in job_runs" >&2
}

fail() {
    rm -f "$out.part"
    record failed "$1"
    echo "backup failed: $1" >&2
    exit 1
}

mkdir -p "$DIR" || fail "cannot create $DIR"
pg_dump --format=custom --no-owner --file="$out.part" || fail "pg_dump exited $?"
pg_restore --list "$out.part" >/dev/null || fail "the dump does not read back"
mv "$out.part" "$out"

# Retention: dailies for KEEP_DAYS days; the 1st of each month for KEEP_MONTHS months.
now_s="${BACKUP_NOW_EPOCH:-$(date -u +%s)}"
removed=0
for f in "$DIR"/nivesh-*.dump; do
    [ -e "$f" ] || continue
    d=${f##*/nivesh-}
    d=${d%%T*}  # YYYYMMDD
    case "$d" in
        [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]) ;;
        *) continue ;;  # not one of ours
    esac
    y=${d%????}
    md=${d#????}
    m=${md%??}
    dd=${md#??}
    taken=$(date -u -d "$y-$m-$dd" +%s 2>/dev/null) || continue
    age=$(( (now_s - taken) / 86400 ))
    if [ "$dd" = 01 ]; then limit=$(( KEEP_MONTHS * 31 )); else limit=$KEEP_DAYS; fi
    if [ "$age" -gt "$limit" ]; then
        rm -f "$f"
        removed=$((removed + 1))
    fi
done

size=$(du -h "$out" | cut -f1)
record succeeded "$out ($size); removed $removed old"
echo "backup $out ($size); removed $removed old"
