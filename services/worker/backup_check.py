"""Raise a dashboard alert when database backups stop.

db/backup/backup.sh writes a job_runs row (job 'backup') for every run. The worker
checks once a day, after the 07:15 IST backup, that one succeeded recently. A backup
that silently stopped is the usual way backups fail, and the track record needs about
24 months of data that can't be recreated.
"""

from datetime import datetime, timedelta

import psycopg
from psycopg.rows import TupleRow

from services.alerts import raise_alert, resolve_alert
from services.money import IST

BACKUP_STALE = "backup_stale"


def check_backups(
    conn: psycopg.Connection[TupleRow], *, now: datetime, stale_after: timedelta
) -> str:
    """Resolve the alert if a backup succeeded within `stale_after`; otherwise raise it,
    saying when the last good one was and why the latest attempt failed, if it did."""
    ok = conn.execute(
        "SELECT max(finished_at) FROM job_runs WHERE job_name = 'backup' AND status = 'succeeded'"
    ).fetchone()
    last_ok: datetime | None = ok[0] if ok else None
    if last_ok is not None and now - last_ok <= stale_after:
        resolve_alert(conn, BACKUP_STALE)
        return f"last backup {last_ok.astimezone(IST):%d-%b-%Y %H:%M} IST"
    latest = conn.execute(
        "SELECT status, detail FROM job_runs WHERE job_name = 'backup' "
        "ORDER BY finished_at DESC NULLS LAST, id DESC LIMIT 1"
    ).fetchone()
    if last_ok is None:
        message = (
            "No database backup has succeeded yet. Start the backup service "
            "(docker compose up -d backup) or run make backup."
        )
    else:
        message = (
            f"No database backup has succeeded since {last_ok.astimezone(IST):%d-%b-%Y %H:%M} "
            "IST. Check docker compose logs backup."
        )
    if latest is not None and latest[0] == "failed":
        message += f" The last attempt failed: {latest[1]}."
    raise_alert(conn, BACKUP_STALE, message)
    return message
