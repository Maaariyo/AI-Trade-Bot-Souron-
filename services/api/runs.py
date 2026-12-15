"""Council runs for /runs (Phase 6): the nightly runs, the queue, status per round, tokens,
searches and $ per run, the served model per call, errors, and re-runs. Read only, except
POST /runs/queue, which queues a re-run for the worker (it runs on the standard API)."""

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from services.config import get_settings
from services.db import connect
from services.llm.costs import effective_caps
from services.worker import queue

router = APIRouter(prefix="/runs")


class NightlyOut(BaseModel):
    id: int
    ist_date: date
    started_at: datetime
    finished_at: datetime | None
    status: str
    selected: int
    deferred: int
    done: int
    cost_usd: Decimal
    deadline_hit: bool
    detail: str | None


class NightlyStep(BaseModel):
    step: str
    status: str
    detail: str | None = None
    at: str | None = None


class Pick(BaseModel):
    isin: str
    reason: str


class RunTotals(BaseModel):
    calls: int = 0
    failed_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    web_searches: int = 0
    web_fetches: int = 0
    cost_usd: Decimal = Decimal(0)
    models_served: list[str] = Field(default_factory=list)


class RequestOut(BaseModel):
    id: int
    isin: str
    name: str | None
    source: str
    reason: str | None
    nightly_id: int | None
    requested_at: datetime
    status: str
    run_id: int | None
    started_at: datetime | None
    finished_at: datetime | None
    detail: str | None
    outcome: str | None
    action: str | None
    batch: bool | None
    totals: RunTotals


class NightlyDetail(NightlyOut):
    steps: list[NightlyStep]
    picks: list[Pick]
    deferred_picks: list[Pick]
    requests: list[RequestOut]


class AgentRound(BaseModel):
    agent_id: str
    round: int
    status: str
    attempts: int
    cost_usd: Decimal
    errors: list[str]


class RoundOut(BaseModel):
    round: int
    agents: list[AgentRound]
    totals: RunTotals


class CallOut(BaseModel):
    id: int
    agent_id: str
    round: int
    seq: int
    attempt: int
    model_requested: str
    model_served: str | None
    effort: str
    stop_reason: str | None
    error: str | None
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    web_searches: int
    web_fetches: int
    cost_usd: Decimal
    batch_id: str | None
    at: datetime


class RunCalls(BaseModel):
    run_id: int
    isin: str
    as_of: date
    batch: bool
    outcome: str | None
    reason: str | None
    totals: RunTotals
    rounds: list[RoundOut]
    calls: list[CallOut]


class RerunIn(BaseModel):
    isin: Annotated[str, Field(min_length=12, max_length=12)]
    reason: Annotated[str | None, Field(max_length=200)] = None


class RerunOut(BaseModel):
    request_id: int
    isin: str
    kill_switch: bool
    note: str


# Totals over council_calls for one run, grouped as the caller needs.
_TOTALS = """
    count(*), count(*) FILTER (WHERE error IS NOT NULL),
    coalesce(sum(input_tokens), 0), coalesce(sum(output_tokens), 0),
    coalesce(sum(cache_read_tokens), 0), coalesce(sum(web_search_requests), 0),
    coalesce(sum(web_fetch_requests), 0), coalesce(sum(cost_usd), 0),
    coalesce(array_agg(DISTINCT model_served) FILTER (WHERE model_served IS NOT NULL), '{}')
"""


def _totals(row: tuple[Any, ...] | None) -> RunTotals:
    if row is None or row[0] in (None, 0):
        return RunTotals()
    return RunTotals(
        calls=row[0],
        failed_calls=row[1],
        input_tokens=row[2],
        output_tokens=row[3],
        cache_read_tokens=row[4],
        web_searches=row[5],
        web_fetches=row[6],
        cost_usd=Decimal(row[7]),
        models_served=sorted(row[8]),
    )


_NIGHTLY = """
    SELECT n.id, n.ist_date, n.started_at, n.finished_at, n.status,
           jsonb_array_length(n.selected), jsonb_array_length(n.deferred),
           (SELECT count(*) FROM council_requests r
            WHERE r.nightly_id = n.id AND r.status = 'done'),
           n.cost_usd, n.deadline_hit, n.detail, n.steps, n.selected, n.deferred
    FROM nightly_runs n
"""


def _nightly(row: tuple[Any, ...]) -> NightlyOut:
    return NightlyOut(
        id=row[0],
        ist_date=row[1],
        started_at=row[2],
        finished_at=row[3],
        status=row[4],
        selected=row[5],
        deferred=row[6],
        done=row[7],
        cost_usd=Decimal(row[8]),
        deadline_hit=row[9],
        detail=row[10],
    )


_REQUESTS = f"""
    SELECT q.id, q.isin, s.name, q.source, q.reason, q.nightly_id, q.requested_at, q.status,
           q.run_id, q.started_at, q.finished_at, q.detail, o.status, v.action, r.batch,
           t.*
    FROM council_requests q
    JOIN securities s USING (isin)
    LEFT JOIN council_runs r ON r.id = q.run_id
    LEFT JOIN council_run_outcomes o ON o.run_id = q.run_id
    LEFT JOIN council_verdicts v ON v.run_id = q.run_id
    LEFT JOIN LATERAL (SELECT {_TOTALS} FROM council_calls c WHERE c.run_id = q.run_id) t
           ON q.run_id IS NOT NULL
"""


def _request(row: tuple[Any, ...]) -> RequestOut:
    return RequestOut(
        id=row[0],
        isin=row[1],
        name=row[2],
        source=row[3],
        reason=row[4],
        nightly_id=row[5],
        requested_at=row[6],
        status=row[7],
        run_id=row[8],
        started_at=row[9],
        finished_at=row[10],
        detail=row[11],
        outcome=row[12],
        action=row[13],
        batch=row[14],
        totals=_totals(row[15:]),
    )


@router.get("/nightly")
def nightly_runs(limit: Annotated[int, Query(ge=1, le=200)] = 20) -> list[NightlyOut]:
    with connect() as conn:
        rows = conn.execute(_NIGHTLY + " ORDER BY n.id DESC LIMIT %s", (limit,)).fetchall()
    return [_nightly(r) for r in rows]


@router.get("/nightly/{nightly_id}")
def nightly_detail(nightly_id: int) -> NightlyDetail:
    with connect() as conn:
        row = conn.execute(_NIGHTLY + " WHERE n.id = %s", (nightly_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail=f"No nightly run {nightly_id}.")
        requests = conn.execute(
            _REQUESTS + " WHERE q.nightly_id = %s ORDER BY q.id", (nightly_id,)
        ).fetchall()
    return NightlyDetail(
        **_nightly(row).model_dump(),
        steps=[NightlyStep.model_validate(s) for s in row[11]],
        picks=[Pick.model_validate(p) for p in row[12]],
        deferred_picks=[Pick.model_validate(p) for p in row[13]],
        requests=[_request(r) for r in requests],
    )


@router.get("/queue")
def requests(
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    source: Literal["nightly", "ui", "cli"] | None = None,
    status: Literal["queued", "running", "done", "aborted", "failed", "skipped"] | None = None,
) -> list[RequestOut]:
    with connect() as conn:
        rows = conn.execute(
            _REQUESTS + " WHERE (%(src)s::text IS NULL OR q.source = %(src)s)"
            " AND (%(st)s::text IS NULL OR q.status = %(st)s)"
            " ORDER BY q.id DESC LIMIT %(n)s",
            {"src": source, "st": status, "n": limit},
        ).fetchall()
    return [_request(r) for r in rows]


@router.post("/queue", status_code=201)
def rerun(body: RerunIn) -> RerunOut:
    """Queue a council run for one stock. The worker picks it up within a minute and runs
    it on the standard API; with the kill switch on it stays queued."""
    isin = body.isin.strip().upper()
    with connect() as conn:
        try:
            request_id = queue.enqueue(conn, isin, source="ui", reason=body.reason or "re-run")
        except queue.UnknownStock:
            raise HTTPException(status_code=404, detail=f"Unknown ISIN {isin}.") from None
        except queue.AlreadyQueued:
            raise HTTPException(
                status_code=409, detail=f"{isin} is already queued or running."
            ) from None
        conn.commit()
        killed = effective_caps(conn, get_settings()).kill_switch
    note = (
        "Queued, but the kill switch is on: it runs once the switch is off."
        if killed
        else "Queued. The worker starts it within a minute."
    )
    return RerunOut(request_id=request_id, isin=isin, kill_switch=killed, note=note)


@router.get("/{run_id}/calls")
def run_calls(run_id: int) -> RunCalls:
    with connect() as conn:
        run = conn.execute(
            "SELECT r.isin, r.as_of, r.batch, o.status, o.reason FROM council_runs r "
            "LEFT JOIN council_run_outcomes o ON o.run_id = r.id WHERE r.id = %s",
            (run_id,),
        ).fetchone()
        if run is None:
            raise HTTPException(status_code=404, detail=f"No council run {run_id}.")
        totals = conn.execute(
            f"SELECT {_TOTALS} FROM council_calls WHERE run_id = %s", (run_id,)
        ).fetchone()
        by_round = {
            r[0]: _totals(r[1:])
            for r in conn.execute(
                f"SELECT round, {_TOTALS} FROM council_calls WHERE run_id = %s GROUP BY round",
                (run_id,),
            ).fetchall()
        }
        agents = conn.execute(
            "SELECT agent_id, round, status, attempts, cost_usd, validation_errors "
            "FROM agent_outputs WHERE run_id = %s ORDER BY round, agent_id",
            (run_id,),
        ).fetchall()
        calls = conn.execute(
            """
            SELECT id, agent_id, round, seq, attempt, model_requested, model_served, effort,
                   stop_reason, error, input_tokens, output_tokens, cache_read_tokens,
                   cache_write_tokens, web_search_requests, web_fetch_requests, cost_usd,
                   batch_id, at
            FROM council_calls WHERE run_id = %s ORDER BY round, agent_id, seq
            """,
            (run_id,),
        ).fetchall()
    rounds: dict[int, list[AgentRound]] = {}
    for a in agents:
        rounds.setdefault(a[1], []).append(
            AgentRound(
                agent_id=a[0],
                round=a[1],
                status=a[2],
                attempts=a[3],
                cost_usd=Decimal(a[4]),
                errors=list(a[5]),
            )
        )
    numbers = sorted(set(rounds) | set(by_round))
    return RunCalls(
        run_id=run_id,
        isin=run[0],
        as_of=run[1],
        batch=run[2],
        outcome=run[3],
        reason=run[4],
        totals=_totals(totals),
        rounds=[
            RoundOut(round=n, agents=rounds.get(n, []), totals=by_round.get(n, RunTotals()))
            for n in numbers
        ],
        calls=[
            CallOut(
                id=c[0],
                agent_id=c[1],
                round=c[2],
                seq=c[3],
                attempt=c[4],
                model_requested=c[5],
                model_served=c[6],
                effort=c[7],
                stop_reason=c[8],
                error=c[9],
                input_tokens=c[10],
                output_tokens=c[11],
                cache_read_tokens=c[12],
                cache_write_tokens=c[13],
                web_searches=c[14],
                web_fetches=c[15],
                cost_usd=Decimal(c[16]),
                batch_id=c[17],
                at=c[18],
            )
            for c in calls
        ],
    )
