"""The on-demand council queue: re-runs asked for from /runs, a Stock Council page or the CLI.

The API only inserts a council_requests row (it never runs a council itself). The worker
claims queued rows every minute and runs each on the standard API, because an on-demand
run can't wait for a batch (SPEC section 12). Requests wait while the kill switch is on
or no API key is set. At most one on-demand request per stock is queued or running.
"""

import logging
from collections.abc import Callable
from datetime import datetime, timedelta

import psycopg
from psycopg.rows import TupleRow

from services.alerts import raise_alert
from services.config import Settings
from services.council.batch import MessagesWithBatches
from services.council.transport import StandardTransport
from services.dashboard import verdict_alerts
from services.llm.costs import effective_caps
from services.money import ist_date
from services.worker.nightly import COUNCIL_NOT_CONFIGURED, StockResult, run_request

log = logging.getLogger(__name__)

Conn = psycopg.Connection[TupleRow]
STALE_REQUEST = timedelta(hours=3)
STALE_ON_DEMAND = timedelta(hours=2)
STALE_NIGHTLY = timedelta(hours=12)


class AlreadyQueued(Exception):
    pass


class UnknownStock(Exception):
    pass


def enqueue(conn: Conn, isin: str, *, source: str, reason: str | None = None) -> int:
    """Queue one on-demand run. Raises UnknownStock, or AlreadyQueued if one is waiting."""
    if conn.execute("SELECT 1 FROM securities WHERE isin = %s", (isin,)).fetchone() is None:
        raise UnknownStock(isin)
    try:
        row = conn.execute(
            "INSERT INTO council_requests (isin, source, reason) VALUES (%s, %s, %s) RETURNING id",
            (isin, source, reason),
        ).fetchone()
    except psycopg.errors.UniqueViolation:
        raise AlreadyQueued(isin) from None
    assert row is not None
    return int(row[0])


def claim(conn: Conn, *, now: datetime) -> tuple[int, str] | None:
    """Take the oldest queued on-demand request, marking it running."""
    row = conn.execute(
        """
        UPDATE council_requests SET status = 'running', started_at = %s
        WHERE id = (
            SELECT id FROM council_requests
            WHERE status = 'queued' AND source <> 'nightly'
            ORDER BY requested_at, id
            FOR UPDATE SKIP LOCKED
            LIMIT 1
        )
        RETURNING id, isin
        """,
        (now,),
    ).fetchone()
    return (int(row[0]), str(row[1])) if row else None


def run_queue(
    conn: Conn,
    settings: Settings,
    *,
    now: Callable[[], datetime],
    api: MessagesWithBatches | None,
    connect_run: Callable[[], Conn],
    limit: int = 3,
) -> list[StockResult]:
    """Run up to `limit` queued requests, one after another."""
    recover_stale_on_demand(conn, now=now())
    waiting = conn.execute(
        "SELECT count(*) FROM council_requests WHERE status = 'queued' AND source <> 'nightly'"
    ).fetchone()
    if not waiting or not waiting[0]:
        return []
    if api is None:
        raise_alert(
            conn,
            COUNCIL_NOT_CONFIGURED,
            "Set ANTHROPIC_API_KEY in .env: queued council runs are waiting for it.",
        )
        return []
    if effective_caps(conn, settings).kill_switch:
        return []
    out: list[StockResult] = []
    transport = StandardTransport(api)
    for _ in range(limit):
        claimed = claim(conn, now=now())
        if claimed is None:
            break
        request_id, isin = claimed
        try:
            out.append(
                run_request(
                    connect_run, settings, transport, request_id, isin, ist_date(now()), now=now
                )
            )
        except Exception as exc:
            # run_request records every failure of the run itself; this is a failure to
            # start it (e.g. no connection). Mark it failed now, or the row stays 'running'
            # and the one-open-request-per-stock rule refuses every re-run of the stock.
            log.exception("council request %s could not start", request_id)
            detail = f"could not start: {type(exc).__name__}: {exc}"[:2000]
            conn.execute(
                "UPDATE council_requests SET status = 'failed', finished_at = %s, detail = %s "
                "WHERE id = %s AND status = 'running'",
                (now(), detail, request_id),
            )
            out.append(StockResult(request_id, isin, "failed", detail=detail))
    if out:
        try:
            verdict_alerts(conn, ist_date(now()))
        except psycopg.Error:
            log.exception("verdict alerts after the queue failed")
    return out


def recover_stale_on_demand(conn: Conn, *, now: datetime) -> int:
    """On-demand requests 'running' for over STALE_ON_DEMAND, checked every minute with
    the queue (not only at startup). An on-demand run is one council on the standard API,
    far shorter than this, so such a row's process is gone. Nightly requests are left
    alone: they legitimately run until the 06:00 IST deadline."""
    return conn.execute(
        "UPDATE council_requests SET status = 'failed', finished_at = %s, "
        "detail = 'stopped: running for over 2 hours with no result' "
        "WHERE status = 'running' AND source <> 'nightly' AND started_at < %s",
        (now, now - STALE_ON_DEMAND),
    ).rowcount


def recover_stale(conn: Conn, *, now: datetime) -> tuple[int, int]:
    """After a restart: requests and nightly runs left 'running' by a dead process."""
    requests = conn.execute(
        "UPDATE council_requests SET status = 'failed', finished_at = %s, "
        "detail = 'the worker stopped while this was running' "
        "WHERE status = 'running' AND started_at < %s",
        (now, now - STALE_REQUEST),
    ).rowcount
    nightly = conn.execute(
        "UPDATE nightly_runs SET status = 'failed', finished_at = %s, "
        "detail = 'the worker stopped while this was running' "
        "WHERE status = 'running' AND started_at < %s",
        (now, now - STALE_NIGHTLY),
    ).rowcount
    return requests, nightly
