"""APScheduler worker (SPEC section 9). All times IST.

heartbeat     every minute
prices        weekdays 18:30, retried hourly until 23:00
nightly       weekdays 23:15: token check, ingest, screen, council list, batched council
              (services/worker/nightly.py)
queue         every minute: on-demand council runs on the standard API (queue.py)
fundamentals  Saturdays 07:30 (Upstox)
track_record  daily at track_record.refresh_at (07:30): forward evaluation snapshot
backtest      Saturdays at track_record.backtest_at (08:00): factor backtest and analog
backup check  daily 09:05: alert if no database backup succeeded within backup_stale_hours

Run with: python -m services.worker.main
"""

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import psycopg
from apscheduler.schedulers.blocking import BlockingScheduler
from psycopg.rows import TupleRow

from services.backtest.factor import run_backtest
from services.backtest.forward import run_track_record
from services.config import get_settings
from services.db import connect
from services.ingest.kite_auth import make_client
from services.ingest.upstox import make_upstox_client
from services.ingest.upstox_ingest import fundamentals_targets, ingest_upstox_fundamentals
from services.money import ist_date
from services.worker import nightly as nightly_job
from services.worker import queue as queue_job
from services.worker.backup_check import check_backups
from services.worker.prices_job import SCHEDULE_HOURS_MINUTES, run_prices
from services.worker.runs import finish_run, start_run

TIMEZONE = "Asia/Kolkata"
HEARTBEAT_SECONDS = 60
QUEUE_SECONDS = 60

log = logging.getLogger(__name__)


def record_heartbeat(url: str | None = None) -> None:
    """Write one succeeded 'heartbeat' row to job_runs."""
    with connect(url) as conn:
        conn.execute(
            "INSERT INTO job_runs (job_name, status, finished_at) "
            "VALUES ('heartbeat', 'succeeded', now())"
        )


def heartbeat() -> None:
    try:
        record_heartbeat()
    except psycopg.Error:
        log.exception("heartbeat failed: database unavailable")


def prices() -> None:
    try:
        with connect() as conn:
            conn.autocommit = True
            outcome = run_prices(
                conn,
                get_settings(),
                now=datetime.now(UTC),
                client_factory=lambda s, token: make_client(s, token),
            )
        log.info("price job: %s", outcome)
    except Exception:
        log.exception("price job crashed")


def nightly() -> None:
    """The nightly pipeline. It records its own steps in nightly_runs and job_runs."""
    now = datetime.now(UTC)
    settings = get_settings()
    try:
        with connect() as conn:
            conn.autocommit = True
            run_id = start_run(conn, "nightly", at=now)
            result = nightly_job.run_nightly(
                conn,
                settings,
                now=lambda: datetime.now(UTC),
                hooks=nightly_job.default_hooks(settings),
                api=nightly_job.api_client(settings),
            )
            status = {"succeeded": "succeeded", "partial": "succeeded", "skipped": "skipped"}
            finish_run(
                conn,
                run_id,
                status.get(result.status, "failed"),  # type: ignore[arg-type]
                f"nightly run {result.id}: {result.status}; {result.detail or ''}",
            )
        log.info("nightly run %s: %s", result.id, result.status)
    except Exception:
        log.exception("nightly job crashed")


def council_queue() -> None:
    settings = get_settings()
    try:
        with connect() as conn:
            conn.autocommit = True
            done = queue_job.run_queue(
                conn,
                settings,
                now=lambda: datetime.now(UTC),
                api=nightly_job.api_client(settings),
                connect_run=nightly_job.default_hooks(settings).connect_run,
            )
        for r in done:
            log.info("queued run for %s: %s %s", r.isin, r.status, r.detail or "")
    except Exception:
        log.exception("queue job crashed")


def recover() -> None:
    """At startup: requests and nightly runs a dead worker left 'running'."""
    try:
        with connect() as conn:
            conn.autocommit = True
            requests, runs = queue_job.recover_stale(conn, now=datetime.now(UTC))
        if requests or runs:
            log.warning("marked %d requests and %d nightly runs as failed", requests, runs)
    except psycopg.Error:
        log.exception("startup recovery failed: database unavailable")


def fundamentals() -> None:
    """Weekly Upstox fundamentals for stocks passing the price gates (Saturday 07:30 IST)."""
    now = datetime.now(UTC)
    settings = get_settings()
    if settings.price_source != "upstox":
        return
    try:
        with connect() as conn:
            conn.autocommit = True
            run_id = start_run(conn, "fundamentals", at=now)
            try:
                client = make_upstox_client(settings)
                isins = fundamentals_targets(conn, as_of=ist_date(now), all_active=False)
                res = ingest_upstox_fundamentals(
                    conn, client, isins, statement_type=settings.upstox.statement_type
                )
            except Exception as exc:
                finish_run(conn, run_id, "failed", f"{type(exc).__name__}: {exc}")
                raise
            finish_run(
                conn,
                run_id,
                "succeeded",
                f"{res.stocks} stocks, {res.rows} rows, {res.actions} actions, "
                f"{len(res.failures)} failures",
            )
    except Exception:
        log.exception("fundamentals job crashed")


def _tracked(kind: str, work: Callable[[psycopg.Connection[TupleRow], datetime], str]) -> None:
    """Run `work` with a job_runs row; a failure is recorded and logged, never raised."""
    now = datetime.now(UTC)
    try:
        with connect() as conn:
            conn.autocommit = True
            run_id = start_run(conn, kind, at=now)
            try:
                detail = work(conn, now)
            except Exception as exc:
                finish_run(conn, run_id, "failed", f"{type(exc).__name__}: {exc}")
                raise
            finish_run(conn, run_id, "succeeded", detail)
    except Exception:
        log.exception("%s job crashed", kind)


def track_record() -> None:
    """The forward evaluation snapshot /track-record shows (daily, before the open)."""

    def work(conn: psycopg.Connection[TupleRow], now: datetime) -> str:
        return f"track_record_runs {run_track_record(conn, get_settings(), now=now)}"

    _tracked("track_record", work)


def backtest() -> None:
    """The factor backtest and the verdict card's analog (Saturday morning)."""

    def work(conn: psycopg.Connection[TupleRow], now: datetime) -> str:
        return f"backtest_runs {run_backtest(conn, get_settings(), now=now)}"

    _tracked("backtest", work)


def backup_check() -> None:
    """Alert on the dashboard when the backup service has stopped (daily, 09:05 IST)."""

    def work(conn: psycopg.Connection[TupleRow], now: datetime) -> str:
        hours = get_settings().backup_stale_hours
        return check_backups(conn, now=now, stale_after=timedelta(hours=hours))

    _tracked("backup_check", work)


def build_scheduler() -> BlockingScheduler:
    scheduler = BlockingScheduler(timezone=TIMEZONE)
    scheduler.add_job(
        heartbeat,
        "interval",
        seconds=HEARTBEAT_SECONDS,
        id="heartbeat",
        max_instances=1,
        coalesce=True,
    )
    for hour, minute in SCHEDULE_HOURS_MINUTES:
        scheduler.add_job(
            prices,
            "cron",
            day_of_week="mon-fri",
            hour=hour,
            minute=minute,
            id=f"prices-{hour:02d}{minute:02d}",
            max_instances=1,
            coalesce=True,
        )
    at = get_settings().nightly.run_at
    scheduler.add_job(
        nightly,
        "cron",
        day_of_week="mon-fri",
        hour=at.hour,
        minute=at.minute,
        id="nightly",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        council_queue,
        "interval",
        seconds=QUEUE_SECONDS,
        id="queue",
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        fundamentals,
        "cron",
        day_of_week="sat",
        hour=7,
        minute=30,
        id="fundamentals-sat-0730",
        max_instances=1,
        coalesce=True,
    )
    tr = get_settings().track_record
    scheduler.add_job(
        track_record,
        "cron",
        hour=tr.refresh_at.hour,
        minute=tr.refresh_at.minute,
        id="track-record",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        backtest,
        "cron",
        day_of_week="sat",
        hour=tr.backtest_at.hour,
        minute=tr.backtest_at.minute,
        id="backtest-sat",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        backup_check,
        "cron",
        hour=9,
        minute=5,
        id="backup-check",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )
    return scheduler


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    heartbeat()
    recover()
    log.info("worker started; heartbeat every %ss", HEARTBEAT_SECONDS)
    build_scheduler().start()


if __name__ == "__main__":
    main()
