"""Database backups: the staleness alert, and the backup, restore-check and restore scripts
run for real (pg_dump, pg_restore, psql) against the test database."""

import os
import shutil
import subprocess
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote, urlsplit

import psycopg
import pytest
from psycopg.rows import TupleRow

from services.alerts import open_alerts
from services.db import connect
from services.worker.backup_check import BACKUP_STALE, check_backups

Conn = psycopg.Connection[TupleRow]
NOW = datetime(2026, 12, 21, 4, 0, tzinfo=UTC)  # 09:30 IST
SCRIPTS = Path(__file__).resolve().parents[1] / "db" / "backup"
TOOLS = all(shutil.which(t) for t in ("pg_dump", "pg_restore", "psql"))
needs_tools = pytest.mark.skipif(not TOOLS, reason="pg_dump, pg_restore and psql are needed")


def _client_major() -> int | None:
    if not TOOLS:
        return None
    out = subprocess.run(["pg_dump", "--version"], capture_output=True, text=True).stdout
    digits = out.split()[-1].split(".")[0]
    return int(digits) if digits.isdigit() else None


@pytest.fixture
def matching_tools(pg_url: str) -> None:
    """The scripts need client tools of the server's major version, which the backup
    service gets from its postgres:16-alpine image. A newer pg_dump writes settings an
    older server rejects on restore (pg_dump 17 emits transaction_timeout), so skip
    where the host's tools differ, as on CI runners."""
    with connect(pg_url) as conn:
        row = conn.execute("SHOW server_version_num").fetchone()
    server = int(row[0]) // 10000 if row else None
    client = _client_major()
    if client != server:
        pytest.skip(f"pg_dump {client} does not match the server's major version {server}")


def _run(db: Conn, status: str, finished: datetime, detail: str = "") -> None:
    db.execute(
        "INSERT INTO job_runs (job_name, started_at, finished_at, status, detail) "
        "VALUES ('backup', %s, %s, %s, %s)",
        (finished - timedelta(minutes=1), finished, status, detail),
    )


def _alert(db: Conn) -> str | None:
    return next((a.message for a in open_alerts(db) if a.kind == BACKUP_STALE), None)


def test_no_backup_ever_raises_the_alert(db: Conn) -> None:
    check_backups(db, now=NOW, stale_after=timedelta(hours=36))
    message = _alert(db)
    assert message is not None and "No database backup has succeeded yet" in message


def test_a_recent_backup_resolves_it(db: Conn) -> None:
    check_backups(db, now=NOW, stale_after=timedelta(hours=36))
    _run(db, "succeeded", NOW - timedelta(hours=2))
    assert check_backups(db, now=NOW, stale_after=timedelta(hours=36)).startswith("last backup")
    assert _alert(db) is None


def test_a_stale_backup_and_a_failed_attempt_say_why(db: Conn) -> None:
    _run(db, "succeeded", NOW - timedelta(days=3))
    _run(db, "failed", NOW - timedelta(hours=3), "pg_dump exited 1")
    check_backups(db, now=NOW, stale_after=timedelta(hours=36))
    message = _alert(db)
    assert message is not None
    assert "since 18-Dec-2026 09:30 IST" in message
    assert "The last attempt failed: pg_dump exited 1." in message


# --- The scripts, for real -------------------------------------------------------------------


def _env(owner_url: str, **extra: str) -> dict[str, str]:
    """libpq settings for the scripts from the test URL, pinned to its schema."""
    u = urlsplit(owner_url)
    schema = unquote(u.query).split("search_path=")[1].split()[0]
    return {
        **os.environ,
        "PGHOST": u.hostname or "localhost",
        "PGPORT": str(u.port or 5432),
        "POSTGRES_USER": unquote(u.username or ""),
        "POSTGRES_PASSWORD": unquote(u.password or ""),
        "POSTGRES_DB": u.path.lstrip("/"),
        "PGOPTIONS": f"-c search_path={schema}",
        "RESTORE_CHECK_SCHEMA": schema,
        **extra,
    }


def _sh(script: str, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", str(SCRIPTS / script), *args], env=env, capture_output=True, text=True, timeout=120
    )


@needs_tools
@pytest.mark.integration
def test_backup_writes_a_verified_dump_records_it_and_rotates(
    db: Conn, owner_url: str, tmp_path: Path, matching_tools: None
) -> None:
    now_epoch = int(datetime(2026, 12, 21, tzinfo=UTC).timestamp())
    old = {
        "nivesh-20261005T014500Z.dump": False,  # a daily, 77 days old: removed
        "nivesh-20261218T014500Z.dump": True,  # a daily, 3 days old: kept
        "nivesh-20261001T014500Z.dump": True,  # a monthly, kept 24 months
        "nivesh-20221001T014500Z.dump": False,  # a monthly, over 24 months old: removed
        "notes.txt": True,  # not ours: never touched
    }
    for name in old:
        (tmp_path / name).write_bytes(b"x")
    env = _env(owner_url, BACKUP_DIR=str(tmp_path), BACKUP_NOW_EPOCH=str(now_epoch))
    res = _sh("backup.sh", env)
    assert res.returncode == 0, res.stderr
    assert "removed 2 old" in res.stdout
    for name, kept in old.items():
        assert (tmp_path / name).exists() is kept, name
    dumps = [p for p in tmp_path.glob("nivesh-*.dump") if p.name not in old]
    assert len(dumps) == 1 and dumps[0].stat().st_size > 1000
    assert not list(tmp_path.glob("*.part"))
    row = db.execute("SELECT status, detail FROM job_runs WHERE job_name = 'backup'").fetchone()
    assert row is not None and row[0] == "succeeded" and dumps[0].name in row[1]
    assert check_backups(db, now=datetime.now(UTC), stale_after=timedelta(hours=36))
    assert _alert(db) is None


@needs_tools
@pytest.mark.integration
def test_a_failed_backup_is_recorded_and_leaves_no_file(
    db: Conn, owner_url: str, tmp_path: Path, matching_tools: None
) -> None:
    env = _env(owner_url, BACKUP_DIR=str(tmp_path), POSTGRES_DB="no_such_database_here")
    res = _sh("backup.sh", env)
    assert res.returncode == 1 and "backup failed: pg_dump exited" in res.stderr
    assert list(tmp_path.iterdir()) == []


@needs_tools
@pytest.mark.integration
def test_restore_check_and_restore_bring_the_rows_back(
    db: Conn, owner_url: str, pg_url: str, tmp_path: Path, matching_tools: None
) -> None:
    for i in range(3):
        db.execute(
            "INSERT INTO securities (isin, name, nse_symbol, status, first_seen, last_seen) "
            "VALUES (%s, %s, %s, 'ACTIVE', '2026-12-01', '2026-12-01')",
            (f"INE00{i}A01010"[:11] + str(i), f"Stock {i}", f"S{i}"),
        )
    env = _env(owner_url, BACKUP_DIR=str(tmp_path))
    assert _sh("backup.sh", env).returncode == 0
    [dump] = tmp_path.glob("nivesh-*.dump")

    check_db = f"restore_check_{uuid.uuid4().hex[:8]}"
    res = _sh("restore-check.sh", {**env, "RESTORE_CHECK_DB": check_db}, str(dump))
    assert res.returncode == 0, res.stderr
    assert "restore check passed" in res.stdout
    line = next(x for x in res.stdout.splitlines() if x.startswith("securities"))
    assert line.split() == ["securities", "live", "3", "restored", "3"]
    with connect(pg_url) as admin:
        gone = admin.execute("SELECT 1 FROM pg_database WHERE datname = %s", (check_db,))
        assert gone.fetchone() is None  # the throwaway database is dropped

    # The real restore, into a scratch database so the shared test database is untouched.
    target = f"restore_target_{uuid.uuid4().hex[:8]}"
    refused = _sh("restore.sh", {**env, "POSTGRES_DB": target}, str(dump))
    assert refused.returncode == 2 and "CONFIRM=yes" in refused.stderr
    done = _sh("restore.sh", {**env, "POSTGRES_DB": target, "CONFIRM": "yes"}, str(dump))
    try:
        assert done.returncode == 0, done.stderr
        schema = env["RESTORE_CHECK_SCHEMA"]
        u = urlsplit(pg_url)
        restored_url = u._replace(path=f"/{target}").geturl()
        with connect(restored_url) as conn:
            n = conn.execute(f'SELECT count(*) FROM "{schema}".securities').fetchone()
            assert n == (3,)
            # The audit tables come back append-only (a row trigger needs a row to fire on).
            conn.execute(
                f'INSERT INTO "{schema}".llm_usage (purpose, model_requested, batch, cost_usd) '
                "VALUES ('t', 'm', false, 0)"
            )
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(f'DELETE FROM "{schema}".llm_usage')
    finally:
        with connect(pg_url) as admin:
            admin.autocommit = True
            admin.execute(f'DROP DATABASE IF EXISTS "{target}" WITH (FORCE)')
