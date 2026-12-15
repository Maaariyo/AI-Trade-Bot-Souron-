"""The nightly pipeline (SPEC section 11, Phase 6). `make nightly`, or the worker at 23:15 IST.

    token check -> ingest (prices, news) -> screen -> council list -> admission
      -> council runs on the Message Batches API (Round 1 -> verifier -> Round 2 ->
         Round 3 if split -> aggregate -> Chair -> store), all stocks at once
      -> one nightly_runs row with every step, and alerts for anything the owner must see

Token check. The run needs a valid price-source credential: the day's Kite session when
PRICE_SOURCE=kite (the owner's manual login; never automated), or a configured Upstox
token that hasn't been rejected. Without one the run is skipped and the dashboard raises
an alert. It is scheduled after the last price attempt at 23:00 IST.

Council list, in priority order: the watchlist, then stocks with a material filing in the
lookback window (event-triggered), then the top N of today's screen. Stocks that already
have a verdict for today are left out.

Admission. Stocks are admitted in priority order while their expected cost fits the room
left under the daily and monthly caps (times `admit_share`). The expected cost per stock
is the mean of recent completed batch runs once there are enough, else the config
estimate. The rest are deferred, recorded, and raised as a cost-cap alert. Every call is
still checked against the caps with its worst-case estimate, so a run that would pass a
cap mid-way is aborted (orchestrator.py), never allowed to overspend.

Batches. All admitted runs start at once on their own threads and share one BatchGateway,
so each round of every stock goes out in as few batches as possible. Batches not back by
06:00 IST finish on the standard API (batch.py).
"""

import argparse
import json
import logging
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Literal, cast

import psycopg
from psycopg.rows import TupleRow
from psycopg.types.json import Jsonb

from services.alerts import UPSTOX_TOKEN_REJECTED, raise_alert, resolve_alert
from services.config import Settings, get_settings
from services.council.batch import BatchGateway, MessagesWithBatches, reconcile_orphans
from services.council.orchestrator import RunAborted, run_full
from services.council.transport import StandardTransport, Transport
from services.db import connect
from services.factors.compute import latest_run, load_run
from services.factors.definitions import Gates, load_definitions, load_presets
from services.factors.engine import score_universe
from services.ingest.kite_auth import current_access_token
from services.llm.costs import effective_caps, spend
from services.money import IST, ist_date
from services.worker.runs import has_run_on

log = logging.getLogger(__name__)

NIGHTLY_SKIPPED = "nightly_skipped"
NIGHTLY_FAILED = "nightly_failed"
COST_CAP_HIT = "cost_cap_hit"
COUNCIL_NOT_CONFIGURED = "council_not_configured"

Conn = psycopg.Connection[TupleRow]
StepStatus = Literal["ok", "skipped", "failed"]
RunStatus = Literal["running", "succeeded", "partial", "skipped", "failed"]


@dataclass(frozen=True)
class Pick:
    isin: str
    reason: str  # watchlist, event: <filing title>, top <rank>


@dataclass(frozen=True)
class Admission:
    admitted: list[Pick]
    deferred: list[Pick]
    per_stock_usd: Decimal
    room_usd: Decimal
    measured: bool


@dataclass
class StockResult:
    request_id: int
    isin: str
    status: str  # done, aborted, failed
    run_id: int | None = None
    action: str | None = None
    cost_usd: Decimal = Decimal(0)
    detail: str | None = None


@dataclass
class Hooks:
    """The pipeline's side effects, injectable for tests. `prices` and `news` return a
    short outcome; `screen` returns the screen run's description."""

    prices: Callable[[Conn, datetime], str]
    news: Callable[[Conn, datetime], str | None]
    screen: Callable[[Conn, date], str]
    connect_run: Callable[[], Conn]


@dataclass
class NightlyResult:
    id: int
    status: RunStatus
    steps: list[dict[str, Any]] = field(default_factory=list)
    stocks: list[StockResult] = field(default_factory=list)
    admission: Admission | None = None
    deadline_hit: bool = False
    detail: str | None = None


# --- Pieces ------------------------------------------------------------------------------------


def token_status(conn: Conn, settings: Settings, *, now: datetime) -> tuple[bool, str]:
    """Whether tonight's prices can be trusted to have a valid credential behind them."""
    if settings.price_source == "kite":
        if current_access_token(conn, now=now) is None:
            return False, f"Kite was not connected at {now.astimezone(IST):%H:%M} IST"
        return True, "Kite session valid"
    token = settings.upstox_analytics_token
    if token is None or not token.get_secret_value().strip():
        return False, "no Upstox Analytics Token is set"
    rejected = conn.execute(
        "SELECT 1 FROM alerts WHERE kind = %s AND resolved_at IS NULL", (UPSTOX_TOKEN_REJECTED,)
    ).fetchone()
    if rejected:
        return False, "Upstox rejected the Analytics Token"
    return True, "Upstox token set"


def next_deadline(now: datetime, at: time) -> datetime:
    """The next `at` (IST) after `now`."""
    local = now.astimezone(IST)
    candidate = datetime.combine(local.date(), at, tzinfo=IST)
    if candidate <= local:
        candidate += timedelta(days=1)
    return candidate.astimezone(UTC)


def _profile(conn: Conn, name: str | None) -> tuple[dict[str, float], Gates]:
    presets = load_presets()
    if name is None:
        return presets.presets[presets.default], presets.gates
    row = conn.execute(
        "SELECT family_weights, gates FROM weight_profiles WHERE name = %s", (name,)
    ).fetchone()
    if row is None:
        raise ValueError(f"no saved weight profile named {name!r} (nightly.profile)")
    return {k: float(v) for k, v in row[0].items()}, Gates(**row[1])


def top_of_screen(conn: Conn, settings: Settings, as_of: date) -> list[tuple[str, int]]:
    """(isin, rank) for the top N of the latest screen run on or before `as_of`."""
    n = settings.nightly.top_n
    run = latest_run(conn, as_of)
    if run is None or n == 0:
        return []
    stocks, values = load_run(conn, run.id)
    weights, gates = _profile(conn, settings.nightly.profile)
    presets = load_presets()
    result = score_universe(
        stocks,
        values,
        load_definitions(),
        weights,
        gates,
        coverage_min=presets.coverage_min,
        min_group_size=presets.min_group_size,
    )
    return [(s.isin, s.rank or 0) for s in result.ranked[:n]]


def council_list(conn: Conn, settings: Settings, *, as_of: date, now: datetime) -> list[Pick]:
    cfg = settings.nightly
    picks: dict[str, Pick] = {}
    for (isin,) in conn.execute(
        "SELECT w.isin FROM watchlist w JOIN securities s USING (isin) "
        "WHERE s.status = 'ACTIVE' ORDER BY w.added_at, w.isin"
    ).fetchall():
        picks.setdefault(isin, Pick(isin, "watchlist"))
    events = conn.execute(
        """
        SELECT DISTINCT ON (f.isin) f.isin, f.title
        FROM filings f JOIN securities s USING (isin)
        WHERE s.status = 'ACTIVE' AND f.filed_at >= %s AND f.filed_at <= %s
          AND (f.category ILIKE ANY(%s) OR f.title ILIKE ANY(%s))
        ORDER BY f.isin, f.filed_at DESC
        """,
        (
            now - timedelta(hours=cfg.event_lookback_hours),
            now,
            cfg.event_patterns,
            cfg.event_patterns,
        ),
    ).fetchall()
    for isin, title in events[: cfg.max_event_stocks]:
        picks.setdefault(isin, Pick(isin, f"event: {title}"[:200]))
    for isin, rank in top_of_screen(conn, settings, as_of):
        picks.setdefault(isin, Pick(isin, f"top {rank}"))
    done = {
        r[0]
        for r in conn.execute(
            "SELECT isin FROM council_verdicts WHERE as_of = %s", (as_of,)
        ).fetchall()
    }
    return [p for p in picks.values() if p.isin not in done][: cfg.max_stocks]


def expected_cost(conn: Conn, settings: Settings) -> tuple[Decimal, bool]:
    """Mean cost of the last completed batch runs, if there are enough; else the estimate."""
    cfg = settings.nightly
    rows = conn.execute(
        """
        SELECT o.cost_usd FROM council_run_outcomes o JOIN council_runs r ON r.id = o.run_id
        WHERE o.status = 'completed' AND r.batch ORDER BY o.finished_at DESC LIMIT 50
        """
    ).fetchall()
    if len(rows) >= cfg.measured_min_runs:
        mean = sum((Decimal(r[0]) for r in rows), Decimal(0)) / len(rows)
        return mean.quantize(Decimal("0.0001")), True
    return Decimal(str(cfg.est_usd_per_stock)), False


def admit(conn: Conn, settings: Settings, picks: list[Pick], *, now: datetime) -> Admission:
    caps = effective_caps(conn, settings)
    s = spend(conn, now=now)
    room = min(
        caps.per_day_usd - s.today_usd - s.reserved_usd,
        caps.per_month_usd - s.month_usd - s.reserved_usd,
    )
    room = max(room, Decimal(0)) * Decimal(str(settings.nightly.admit_share))
    per_stock, measured = expected_cost(conn, settings)
    n = int(room // per_stock) if per_stock > 0 else len(picks)
    return Admission(picks[:n], picks[n:], per_stock, room.quantize(Decimal("0.01")), measured)


# --- The pipeline -----------------------------------------------------------------------------


class _Record:
    """The nightly_runs row, updated as the steps go."""

    def __init__(self, conn: Conn, now: datetime) -> None:
        self.conn = conn
        self.steps: list[dict[str, Any]] = []
        row = conn.execute(
            "INSERT INTO nightly_runs (ist_date, started_at, status) VALUES (%s, %s, 'running') "
            "RETURNING id",
            (ist_date(now), now),
        ).fetchone()
        assert row is not None
        self.id = int(row[0])

    def step(self, name: str, status: StepStatus, detail: str, at: datetime) -> None:
        self.steps.append({"step": name, "status": status, "detail": detail, "at": at.isoformat()})
        self.conn.execute(
            "UPDATE nightly_runs SET steps = %s WHERE id = %s", (Jsonb(self.steps), self.id)
        )

    def finish(self, status: RunStatus, at: datetime, **cols: Any) -> None:
        sets = ", ".join(f"{k} = %s" for k in cols)
        values = [Jsonb(v) if isinstance(v, list | dict) else v for v in cols.values()]
        self.conn.execute(
            f"UPDATE nightly_runs SET status = %s, finished_at = %s{', ' + sets if sets else ''} "
            "WHERE id = %s",
            (status, at, *values, self.id),
        )


def run_nightly(
    conn: Conn,
    settings: Settings,
    *,
    now: Callable[[], datetime],
    hooks: Hooks,
    api: MessagesWithBatches | None,
    batch: bool = True,
    dry_run: bool = False,
) -> NightlyResult:
    """One nightly pipeline run. `api` is `client.beta.messages`, or None without a key.
    `conn` must be autocommit."""
    started = now()
    as_of = ist_date(started)
    rec = _Record(conn, started)
    result = NightlyResult(rec.id, "running", rec.steps)

    def skip(reason: str, alert: str | None = NIGHTLY_SKIPPED) -> NightlyResult:
        if alert:
            raise_alert(conn, alert, f"Nightly run for {as_of:%d-%b-%Y} skipped: {reason}.")
        rec.finish("skipped", now(), detail=reason)
        result.status, result.detail = "skipped", reason
        return result

    try:
        enabled = conn.execute("SELECT nightly_enabled FROM app_settings").fetchone()
        if enabled is not None and not enabled[0]:
            rec.step("token", "skipped", "nightly runs are turned off in Settings", now())
            return skip("nightly runs are turned off in Settings", alert=None)

        ok, why = token_status(conn, settings, now=now())
        rec.step("token", "ok" if ok else "failed", why, now())
        if not ok:
            return skip(why)

        outcome = hooks.prices(conn, now())
        prices_ok = has_run_on(conn, "prices", as_of, ("succeeded",))
        rec.step("ingest", "ok" if prices_ok else "failed", f"prices: {outcome}", now())
        if not prices_ok:
            return skip(f"today's price update did not succeed ({outcome})")
        news = hooks.news(conn, now())
        if news is not None:
            rec.step("news", "ok", news, now())

        rec.step("screen", "ok", hooks.screen(conn, as_of), now())

        picks = council_list(conn, settings, as_of=as_of, now=now())
        reasons: dict[str, int] = {}
        for p in picks:
            key = p.reason.split(":")[0].split(" ")[0]
            reasons[key] = reasons.get(key, 0) + 1
        rec.step(
            "council list",
            "ok",
            f"{len(picks)} stocks: " + ", ".join(f"{v} {k}" for k, v in reasons.items()),
            now(),
        )

        caps = effective_caps(conn, settings)
        if caps.kill_switch:
            rec.step("council", "skipped", "the kill switch is on", now())
            rec.finish("skipped", now(), selected=[asdict(p) for p in picks], detail="kill switch")
            result.status, result.detail = "skipped", "kill switch"
            return result
        if api is None:
            rec.step("council", "skipped", "ANTHROPIC_API_KEY is not set", now())
            raise_alert(
                conn,
                COUNCIL_NOT_CONFIGURED,
                "Set ANTHROPIC_API_KEY in .env: the nightly council can't run without it.",
            )
            rec.finish("skipped", now(), selected=[asdict(p) for p in picks], detail="no API key")
            result.status, result.detail = "skipped", "no API key"
            return result
        resolve_alert(conn, COUNCIL_NOT_CONFIGURED)

        orphans = reconcile_orphans(conn, api, settings, now=now())
        if orphans.settled or orphans.canceled:
            rec.step(
                "orphans",
                "ok",
                f"settled {len(orphans.settled)} (${orphans.cost_usd:.4f}), "
                f"cancelled {len(orphans.canceled)}",
                now(),
            )

        adm = admit(conn, settings, picks, now=now())
        result.admission = adm
        basis = "measured" if adm.measured else "estimated"
        rec.step(
            "admission",
            "ok",
            f"{len(adm.admitted)} admitted, {len(adm.deferred)} deferred; room ${adm.room_usd}, "
            f"{basis} ${adm.per_stock_usd} per stock",
            now(),
        )
        if adm.deferred:
            raise_alert(
                conn,
                COST_CAP_HIT,
                f"Nightly {as_of:%d-%b-%Y}: {len(adm.deferred)} of {len(picks)} stocks deferred "
                f"by the budget caps (${adm.room_usd:.2f} room, {basis} "
                f"${adm.per_stock_usd:.2f} per stock).",
            )
        if dry_run:
            rec.step("council", "skipped", "dry run: no LLM calls", now())
            rec.finish(
                "skipped",
                now(),
                selected=[asdict(p) for p in picks],
                deferred=[asdict(p) for p in adm.deferred],
                detail="dry run",
            )
            result.status, result.detail = "skipped", "dry run"
            return result

        result.stocks, result.deadline_hit = _council(
            conn,
            settings,
            adm.admitted,
            as_of,
            now=now,
            hooks=hooks,
            api=api,
            batch=batch,
            nightly_id=rec.id,
        )
        counts: dict[str, int] = {}
        for s in result.stocks:
            counts[s.status] = counts.get(s.status, 0) + 1
        cost = sum((s.cost_usd for s in result.stocks), Decimal(0))
        detail = ", ".join(f"{v} {k}" for k, v in sorted(counts.items())) or "no stocks"
        if result.deadline_hit:
            detail += "; batches not back by 06:00 IST finished on the standard API"
        bad = counts.get("aborted", 0) + counts.get("failed", 0)
        rec.step("council", "ok" if not bad else "failed", f"{detail}; ${cost:.4f}", now())
        if counts.get("aborted"):
            raise_alert(
                conn,
                COST_CAP_HIT,
                f"Nightly {as_of:%d-%b-%Y}: {counts['aborted']} council runs aborted by a "
                "budget cap.",
            )
        if counts.get("failed"):
            raise_alert(
                conn,
                NIGHTLY_FAILED,
                f"Nightly {as_of:%d-%b-%Y}: {counts['failed']} council runs failed; see /runs.",
            )
        status: RunStatus = "partial" if bad or adm.deferred else "succeeded"
        rec.finish(
            status,
            now(),
            selected=[asdict(p) for p in picks],
            deferred=[asdict(p) for p in adm.deferred],
            cost_usd=cost,
            deadline_hit=result.deadline_hit,
            detail=detail,
        )
        result.status, result.detail = status, detail
        resolve_alert(conn, NIGHTLY_SKIPPED)
        if status == "succeeded":
            resolve_alert(conn, NIGHTLY_FAILED)
            resolve_alert(conn, COST_CAP_HIT)
        return result
    except Exception as exc:
        log.exception("nightly run %s failed", rec.id)
        reason = f"{type(exc).__name__}: {exc}"[:2000]
        rec.step("error", "failed", reason, now())
        rec.finish("failed", now(), detail=reason)
        raise_alert(conn, NIGHTLY_FAILED, f"Nightly {as_of:%d-%b-%Y} failed: {reason}")
        result.status, result.detail = "failed", reason
        return result


def _council(
    conn: Conn,
    settings: Settings,
    picks: list[Pick],
    as_of: date,
    *,
    now: Callable[[], datetime],
    hooks: Hooks,
    api: MessagesWithBatches,
    batch: bool,
    nightly_id: int,
) -> tuple[list[StockResult], bool]:
    if not picks:
        return [], False
    ids: list[int] = []
    for p in picks:
        row = conn.execute(
            "INSERT INTO council_requests (isin, source, reason, nightly_id) "
            "VALUES (%s, 'nightly', %s, %s) RETURNING id",
            (p.isin, p.reason, nightly_id),
        ).fetchone()
        assert row is not None
        ids.append(int(row[0]))
    book = hooks.connect_run()
    gateway: BatchGateway | None = None
    transport: Transport
    if batch:
        deadline = next_deadline(now(), settings.nightly.deadline)
        gateway = BatchGateway(
            api, settings, deadline=deadline, conn=book, nightly_id=nightly_id, now=now
        ).start()
        transport = gateway
    else:
        transport = StandardTransport(api)
    try:
        workers = min(settings.nightly.parallel_stocks, len(picks))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="nightly") as pool:
            futures = [
                pool.submit(
                    run_request,
                    hooks.connect_run,
                    settings,
                    transport,
                    rid,
                    p.isin,
                    as_of,
                    now=now,
                    profile=settings.nightly.profile,
                )
                for rid, p in zip(ids, picks, strict=True)
            ]
            results = [f.result() for f in futures]
    finally:
        deadline_hit = False
        if gateway is not None:
            gateway.close()
            deadline_hit = gateway.stats.deadline_hit
        book.close()
    return results, deadline_hit


def run_request(
    connect_run: Callable[[], Conn],
    settings: Settings,
    transport: Transport,
    request_id: int,
    isin: str,
    as_of: date,
    *,
    now: Callable[[], datetime],
    profile: str | None = None,
) -> StockResult:
    """Run one queued council request on its own connection and record how it ended."""
    out = StockResult(request_id, isin, "failed")
    with connect_run() as conn:
        conn.autocommit = True
        conn.execute(
            "UPDATE council_requests SET status = 'running', started_at = %s WHERE id = %s",
            (now(), request_id),
        )

        def started(run_id: int) -> None:
            out.run_id = run_id
            conn.execute(
                "UPDATE council_requests SET run_id = %s WHERE id = %s", (run_id, request_id)
            )

        try:
            run = run_full(
                conn, transport, settings, isin, as_of, now=now, profile=profile, on_start=started
            )
            out.status, out.action, out.cost_usd = "done", run.verdict.action, run.cost_usd
            out.detail = f"{run.verdict.action}, {max(run.rounds)} rounds"
        except RunAborted as e:
            out.status, out.cost_usd, out.detail = "aborted", e.cost_usd, e.reason
        except Exception as e:  # one stock must not stop the others
            log.exception("council run for %s failed", isin)
            out.detail = f"{type(e).__name__}: {e}"[:2000]
        conn.execute(
            "UPDATE council_requests SET status = %s, finished_at = %s, detail = %s WHERE id = %s",
            (out.status, now(), out.detail, request_id),
        )
    return out


# --- Defaults and the CLI ---------------------------------------------------------------------


def default_hooks(settings: Settings) -> Hooks:
    from services.factors.compute import run_screen
    from services.ingest import news_cache
    from services.ingest.kite_auth import make_client
    from services.worker.locks import PRICES_LOCK, hold_lock
    from services.worker.prices_job import run_prices

    def prices(conn: Conn, at: datetime) -> str:
        with hold_lock(conn, PRICES_LOCK):  # wait for an attempt still running
            pass
        return run_prices(conn, settings, now=at, client_factory=make_client)

    def news(conn: Conn, at: datetime) -> str | None:
        if not settings.news_feeds:
            return None
        watch = news_cache.watchlist(conn)
        new = failed = 0
        for url in settings.news_feeds:
            try:
                items = news_cache.parse_feed(news_cache.fetch_feed(url))
            except Exception:
                failed += 1
                continue
            new += news_cache.store_headlines(conn, items, watch, feed=url)[0]
        digests = news_cache.build_headline_digests(conn, ist_date(at))
        return f"{new} new headlines, {digests} digests, {failed} feeds failed"

    def screen(conn: Conn, as_of: date) -> str:
        with hold_lock(conn, PRICES_LOCK):  # never screen half-written prices
            run = run_screen(conn, as_of)
        return f"screen run {run.id}: {run.stocks} securities"

    def connect_run() -> Conn:
        c = connect(settings.database_url)
        c.autocommit = True
        return c

    return Hooks(prices=prices, news=news, screen=screen, connect_run=connect_run)


def api_client(settings: Settings) -> MessagesWithBatches | None:
    key = settings.anthropic_api_key
    if key is None or not key.get_secret_value().strip():
        return None
    import anthropic

    client = anthropic.Anthropic(api_key=key.get_secret_value().strip())
    return cast(MessagesWithBatches, client.beta.messages)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="make nightly", description=__doc__.split("\n\n")[0])
    p.add_argument("--standard", action="store_true", help="standard API, not batches")
    p.add_argument("--dry-run", action="store_true", help="list and admission only; no LLM call")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = get_settings()
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        result = run_nightly(
            conn,
            settings,
            now=lambda: datetime.now(UTC),
            hooks=default_hooks(settings),
            api=api_client(settings),
            batch=not a.standard,
            dry_run=a.dry_run,
        )
    for s in result.steps:
        print(f"{s['step']:13} {s['status']:8} {s['detail']}")
    print(f"\nnightly run {result.id}: {result.status}")
    for r in result.stocks:
        print(f"  {r.isin} {r.status:8} run {r.run_id}  ${r.cost_usd:.4f}  {r.detail or ''}")
    print(json.dumps({"status": result.status}))
    sys.exit(0 if result.status in ("succeeded", "partial", "skipped") else 1)


if __name__ == "__main__":
    main()
