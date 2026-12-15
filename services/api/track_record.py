"""The track record (Phase 7): the latest forward evaluation of the council against the
factor screen, its observations, the latest factor backtest, and the verdict card's
historical analog. Read only: the worker refreshes the snapshots (make track-record,
make backtest)."""

from datetime import UTC, date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from services.backtest.factor import analog_for
from services.config import Settings, get_settings
from services.council.schemas import DISCLAIMER
from services.db import connect
from services.money import ist_date

router = APIRouter()
SettingsDep = Annotated[Settings, Depends(get_settings)]


class RunMeta(BaseModel):
    id: int
    started_at: datetime
    finished_at: datetime | None
    status: str
    error: str | None = None


class TrackRecordOut(BaseModel):
    run: RunMeta | None
    as_of: date | None
    params: dict[str, Any] | None
    report: dict[str, Any] | None
    last_failure: RunMeta | None  # a refresh that failed after the latest good one
    disclaimer: str = DISCLAIMER


class ObservationOut(BaseModel):
    eval_date: date
    isin: str
    name: str | None
    nse_symbol: str | None
    verdict_id: int
    council_run_id: int
    verdict_as_of: date
    action: str
    conviction: float
    confidence: float | None
    composite: float | None
    ret_1m: float | None
    excess_1m: float | None
    exit_1m: date | None
    ret_3m: float | None
    excess_3m: float | None
    exit_3m: date | None


class ObservationPage(BaseModel):
    run_id: int | None
    total: int
    items: list[ObservationOut]
    eval_dates: list[date]
    disclaimer: str = DISCLAIMER


class BacktestOut(BaseModel):
    run: RunMeta | None
    first_date: date | None = None
    last_date: date | None = None
    dates: int = 0
    observations: int = 0
    profile: str | None = None
    costs: dict[str, Any] | None = None
    benchmark_approximate: bool | None = None
    survivorship_bias: bool | None = None
    delisted_ranked: int = 0
    status_history_from: date | None = None
    summary: dict[str, Any] | None = None
    last_failure: RunMeta | None = None


def _meta(row: tuple[Any, ...]) -> RunMeta:
    return RunMeta(id=row[0], started_at=row[1], finished_at=row[2], status=row[3], error=row[4])


def _failure_after(table: str, done_id: int | None) -> RunMeta | None:
    """The newest failed run, if it is newer than the latest good one."""
    query = {
        "track_record_runs": "SELECT id, started_at, finished_at, status, error FROM "
        "track_record_runs WHERE status = 'failed' ORDER BY id DESC LIMIT 1",
        "backtest_runs": "SELECT id, started_at, finished_at, status, error FROM "
        "backtest_runs WHERE status = 'failed' ORDER BY id DESC LIMIT 1",
    }[table]
    with connect() as conn:
        row = conn.execute(query).fetchone()
    if row is None or (done_id is not None and row[0] < done_id):
        return None
    return _meta(row)


@router.get("/track-record")
def track_record() -> TrackRecordOut:
    with connect() as conn:
        row = conn.execute(
            """
            SELECT id, started_at, finished_at, status, error, as_of, params, report
            FROM track_record_runs WHERE status = 'done' ORDER BY id DESC LIMIT 1
            """
        ).fetchone()
    if row is None:
        return TrackRecordOut(
            run=None,
            as_of=None,
            params=None,
            report=None,
            last_failure=_failure_after("track_record_runs", None),
        )
    return TrackRecordOut(
        run=_meta(row[:5]),
        as_of=row[5],
        params=row[6],
        report=row[7],
        last_failure=_failure_after("track_record_runs", row[0]),
    )


@router.get("/track-record/observations")
def observations(
    eval_date: date | None = None,
    action: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ObservationPage:
    """Every verdict that counted on an evaluation date, and what happened next."""
    with connect() as conn:
        run = conn.execute(
            "SELECT id FROM track_record_runs WHERE status = 'done' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if run is None:
            return ObservationPage(run_id=None, total=0, items=[], eval_dates=[])
        run_id = int(run[0])
        where = (
            "o.run_id = %(run)s AND (%(d)s::date IS NULL OR o.eval_date = %(d)s) AND "
            "(%(a)s::text IS NULL OR o.action = %(a)s)"
        )
        params = {"run": run_id, "d": eval_date, "a": action, "limit": limit, "offset": offset}
        total = conn.execute(
            "SELECT count(*) FROM track_record_observations o WHERE " + where, params
        ).fetchone()
        rows = conn.execute(
            "SELECT o.eval_date, o.isin, s.name, s.nse_symbol, o.verdict_id, o.council_run_id, "
            "o.verdict_as_of, o.action, o.conviction, o.confidence, o.composite, o.ret_1m, "
            "o.excess_1m, o.exit_1m, o.ret_3m, o.excess_3m, o.exit_3m "
            "FROM track_record_observations o LEFT JOIN securities s ON s.isin = o.isin "
            "WHERE " + where + " ORDER BY o.eval_date DESC, o.conviction DESC, o.isin "
            "LIMIT %(limit)s OFFSET %(offset)s",
            params,
        ).fetchall()
        dates = conn.execute(
            "SELECT DISTINCT eval_date FROM track_record_observations WHERE run_id = %s "
            "ORDER BY eval_date DESC",
            (run_id,),
        ).fetchall()
    fields = list(ObservationOut.model_fields)
    return ObservationPage(
        run_id=run_id,
        total=int(total[0]) if total else 0,
        items=[ObservationOut(**dict(zip(fields, r, strict=True))) for r in rows],
        eval_dates=[d[0] for d in dates],
    )


@router.get("/backtest")
def backtest() -> BacktestOut:
    with connect() as conn:
        row = conn.execute(
            """
            SELECT id, started_at, finished_at, status, error, first_date, last_date, dates,
                   observations, profile, costs, benchmark_approximate, survivorship_bias,
                   delisted_ranked, status_history_from, summary
            FROM backtest_runs WHERE status = 'done' ORDER BY id DESC LIMIT 1
            """
        ).fetchone()
    if row is None:
        return BacktestOut(run=None, last_failure=_failure_after("backtest_runs", None))
    return BacktestOut(
        run=_meta(row[:5]),
        first_date=row[5],
        last_date=row[6],
        dates=row[7],
        observations=row[8],
        profile=row[9],
        costs=row[10],
        benchmark_approximate=row[11],
        survivorship_bias=row[12],
        delisted_ranked=row[13],
        status_history_from=row[14],
        summary=row[15],
        last_failure=_failure_after("backtest_runs", row[0]),
    )


@router.get("/backtest/analog/{isin}")
def analog(isin: str, settings: SettingsDep, as_of: date | None = None) -> dict[str, Any]:
    """The verdict card's historical analog for one stock: its composite decile on the
    latest screen on or before `as_of`, and how that decile did over the next 3 and 6
    months in the latest backtest."""
    isin = isin.strip().upper()
    with connect() as conn:
        exists = conn.execute("SELECT 1 FROM securities WHERE isin = %s", (isin,)).fetchone()
        if exists is None:
            raise HTTPException(status_code=404, detail=f"Unknown ISIN {isin}.")
        when = as_of or ist_date(datetime.now(UTC))
        return analog_for(conn, settings, isin, when)
