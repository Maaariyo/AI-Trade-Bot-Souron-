"""The factor backtest (SPEC section 13, Phase 7) and the verdict card's historical analog.

On each monthly evaluation date the screen is recomputed as of the previous close:
fundamentals filtered by available_from (CLAUDE.md rule 4), and status and surveillance
as they were then (security_status_history). Ranked stocks are split into deciles of the
composite S. Each is bought at the evaluation date's open and held 1, 3 and 6 months;
returns are total returns net of brokerage, STT and slippage, measured against the Nifty
500 TRI over the same window.

Survivorship (decision D5): there is no licensed source of delisted price history, so a
stock that stopped trading before today is included only where its prices were stored.
Every run says so, with the count of delisted names that were ranked.

Pass bar: the top decile beats the bottom decile in at least 60% of rolling 12-month
windows (compounded 1-month net returns).
"""

import logging
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import TupleRow
from psycopg.types.json import Jsonb

from services.backtest.data import (
    BENCHMARK_CODE,
    load_book,
    load_index_open_close,
    load_tri,
)
from services.backtest.returns import (
    Costs,
    StockSeries,
    Window,
    benchmark_return,
    decile_of,
    evaluation_dates,
    total_return,
    windows,
)
from services.backtest.stats import distribution, paired_t
from services.config import Settings
from services.factors.compute import compute_screen, latest_run, load_run
from services.factors.definitions import load_definitions, load_presets
from services.factors.engine import score_universe
from services.factors.profiles import screen_profile

log = logging.getLogger(__name__)
Conn = psycopg.Connection[TupleRow]

HORIZONS = (1, 3, 6)
ANALOG_HORIZONS = (3, 6)
KEEP_RUNS = 4


@dataclass
class Obs:
    eval_date: date
    isin: str
    composite: float
    rank: int
    ranked: int
    decile: int
    ret: dict[int, float | None]
    excess: dict[int, float | None]


def costs_of(settings: Settings) -> Costs:
    c = settings.track_record.costs
    return Costs(c.brokerage_pct, c.stt_pct, c.slippage_pct)


def measure(
    obs: Sequence[Obs],
    trading_days: Sequence[date],
    tri: dict[date, float],
    index_oc: dict[date, tuple[float, float]],
    book: dict[str, StockSeries],
    costs: Costs,
    horizons: Sequence[int] = HORIZONS,
) -> None:
    """Fill each observation's net return and excess return per horizon, in place."""
    wins: dict[int, dict[date, Window]] = {
        h: {w.eval_date: w for w in windows(trading_days, h)} for h in horizons
    }
    bench: dict[int, dict[date, float | None]] = {
        h: {e: benchmark_return(tri, index_oc, w) for e, w in wins[h].items()} for h in horizons
    }
    for o in obs:
        for h in horizons:
            o.ret[h] = o.excess[h] = None
            w = wins[h].get(o.eval_date)
            series = book.get(o.isin)
            b = bench[h].get(o.eval_date)
            if w is None or w.exit_day is None or series is None or b is None:
                continue
            trade = total_return(series, o.eval_date, w.exit_day)
            if trade is None:
                continue
            net = costs.net(trade.gross)
            o.ret[h], o.excess[h] = net, net - b


def _outcomes(obs: Sequence[Obs], h: int, decile: int) -> list[tuple[float, float]]:
    """(net return, excess return) at horizon h for one decile's finished windows."""
    out: list[tuple[float, float]] = []
    for o in obs:
        r, x = o.ret.get(h), o.excess.get(h)
        if o.decile == decile and r is not None and x is not None:
            out.append((r, x))
    return out


def summarise(obs: Sequence[Obs], *, rolling_months: int, pass_share: float) -> dict[str, Any]:
    """Decile table, top-minus-bottom spread, rolling windows and the analog."""
    deciles: dict[str, list[dict[str, Any]]] = {}
    for h in HORIZONS:
        rows = []
        for dec in range(1, 11):
            got = _outcomes(obs, h, dec)
            ex = distribution([x for _, x in got])
            rows.append(
                {
                    "decile": dec,
                    "n": ex.n,
                    "mean_return": sum(r for r, _ in got) / len(got) if got else None,
                    "mean_excess": ex.mean,
                    "median_excess": ex.median,
                    "share_beating_tri": ex.share_positive,
                }
            )
        deciles[f"{h}m"] = rows

    by_date: dict[date, dict[int, list[float]]] = defaultdict(lambda: defaultdict(list))
    ranked_by_date: dict[date, int] = {}
    for o in obs:
        ranked_by_date[o.eval_date] = o.ranked
        if (r := o.ret[1]) is not None:
            by_date[o.eval_date][o.decile].append(r)
    per_date: list[dict[str, Any]] = []
    complete: list[tuple[float, float]] = []  # (top, bottom) where both deciles finished
    for d in sorted(ranked_by_date):
        top, bottom = by_date[d].get(10), by_date[d].get(1)
        t = sum(top) / len(top) if top else None
        b = sum(bottom) / len(bottom) if bottom else None
        if t is not None and b is not None:
            complete.append((t, b))
        per_date.append(
            {
                "eval_date": d.isoformat(),
                "ranked": ranked_by_date[d],
                "top_return": t,
                "bottom_return": b,
                "spread": t - b if t is not None and b is not None else None,
            }
        )
    spread_t = paired_t([t - b for t, b in complete])
    rolling_wins = 0
    rolling_n = max(0, len(complete) - rolling_months + 1)
    for i in range(rolling_n):
        top_g = bot_g = 1.0
        for t, b in complete[i : i + rolling_months]:
            top_g *= 1 + t
            bot_g *= 1 + b
        rolling_wins += top_g > bot_g
    share = rolling_wins / rolling_n if rolling_n else None

    analog = {
        str(dec): {
            f"{h}m": asdict(distribution([x for _, x in _outcomes(obs, h, dec)]))
            for h in ANALOG_HORIZONS
        }
        for dec in range(1, 11)
    }
    return {
        "deciles": deciles,
        "per_date": per_date,
        "spread": asdict(spread_t),
        "rolling": {
            "months": rolling_months,
            "windows": rolling_n,
            "top_beat_bottom": rolling_wins,
            "share": share,
            "pass_share": pass_share,
            "passed": share is not None and share >= pass_share,
        },
        "analog": analog,
    }


def run_backtest(
    conn: Conn,
    settings: Settings,
    *,
    now: datetime,
    months: int | None = None,
    end: date | None = None,
    progress: Callable[[str], None] = log.info,
) -> int:
    """Run the factor backtest and store it; returns the backtest_runs id."""
    cfg = settings.track_record
    months = months or cfg.backtest_months
    defs, presets = load_definitions(), load_presets()
    weights, gates = screen_profile(conn, settings.nightly.profile)
    costs = costs_of(settings)
    tri, approximate = load_tri(conn, None, end)
    days = sorted(tri)
    evals = evaluation_dates(days)[-months:]
    history = conn.execute("SELECT min(as_of) FROM security_status_history").fetchone()
    row = conn.execute(
        """
        INSERT INTO backtest_runs (started_at, status, definitions_sha, profile, family_weights,
            gates, costs, benchmark, benchmark_approximate, survivorship_bias,
            status_history_from)
        VALUES (%s, 'running', %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
        """,
        (
            now,
            defs.sha256,
            settings.nightly.profile,
            Jsonb(weights),
            Jsonb(asdict(gates)),
            Jsonb(asdict(costs)),
            BENCHMARK_CODE,
            approximate if tri else None,
            not cfg.delisted_history_licensed,
            history[0] if history else None,
        ),
    ).fetchone()
    assert row is not None
    run_id = int(row[0])
    try:
        if not evals:
            raise ValueError(
                "no evaluation dates: load the Nifty 500 TRI (make ingest) covering at least "
                "two calendar months"
            )
        obs: list[Obs] = []
        for i, (e, d) in enumerate(evals, start=1):
            stocks, values = compute_screen(conn, d, defs, point_in_time_status=True)
            res = score_universe(
                stocks,
                values,
                defs,
                weights,
                gates,
                coverage_min=presets.coverage_min,
                min_group_size=presets.min_group_size,
            )
            ranked = res.ranked
            for s in ranked:
                assert s.rank is not None and s.composite is not None
                obs.append(
                    Obs(
                        e,
                        s.isin,
                        s.composite,
                        s.rank,
                        len(ranked),
                        decile_of(s.rank, len(ranked)),
                        {},
                        {},
                    )
                )
            progress(f"backtest {run_id}: {e} ({i}/{len(evals)}), {len(ranked)} ranked")
        book = load_book(conn, {o.isin for o in obs}, evals[0][0], days[-1])
        index_oc = load_index_open_close(conn, evals[0][0], days[-1])
        measure(obs, days, tri, index_oc, book, costs)
        _store(conn, run_id, obs)
        summary = summarise(
            obs, rolling_months=cfg.rolling_months, pass_share=cfg.rolling_pass_share
        )
        delisted = conn.execute(
            "SELECT count(*) FROM securities WHERE status = 'DELISTED' AND isin = ANY(%s)",
            (sorted({o.isin for o in obs}),),
        ).fetchone()
        conn.execute(
            """
            UPDATE backtest_runs SET status = 'done', finished_at = %s, first_date = %s,
                last_date = %s, dates = %s, observations = %s, delisted_ranked = %s,
                summary = %s
            WHERE id = %s
            """,
            (
                datetime.now(now.tzinfo),
                evals[0][0],
                evals[-1][0],
                len(evals),
                len(obs),
                int(delisted[0]) if delisted else 0,
                Jsonb(summary),
                run_id,
            ),
        )
    except Exception as exc:
        conn.execute(
            "UPDATE backtest_runs SET status = 'failed', finished_at = %s, error = %s "
            "WHERE id = %s",
            (datetime.now(now.tzinfo), str(exc)[:2000], run_id),
        )
        raise
    prune(conn, "backtest_runs", KEEP_RUNS)
    return run_id


def _store(conn: Conn, run_id: int, obs: Sequence[Obs]) -> None:
    with (
        conn.cursor() as cur,
        cur.copy(
            "COPY backtest_observations (run_id, eval_date, isin, composite, rank, ranked, decile, "
            "ret_1m, excess_1m, ret_3m, excess_3m, ret_6m, excess_6m) FROM STDIN"
        ) as copy,
    ):
        for o in obs:
            copy.write_row(
                (
                    run_id,
                    o.eval_date,
                    o.isin,
                    o.composite,
                    o.rank,
                    o.ranked,
                    o.decile,
                    o.ret[1],
                    o.excess[1],
                    o.ret[3],
                    o.excess[3],
                    o.ret[6],
                    o.excess[6],
                )
            )


def prune(conn: Conn, table: str, keep: int) -> None:
    """Keep the newest `keep` finished runs (and any still running); observations cascade."""
    if table not in ("backtest_runs", "track_record_runs"):
        raise ValueError(table)
    t = sql.Identifier(table)
    conn.execute(
        sql.SQL(
            "DELETE FROM {} WHERE status <> 'running' AND id NOT IN "
            "(SELECT id FROM {} WHERE status <> 'running' ORDER BY id DESC LIMIT %s)"
        ).format(t, t),
        (keep,),
    )


# --- The verdict card's analog ------------------------------------------------------------


def latest_backtest(conn: Conn) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT id, finished_at, first_date, last_date, dates, survivorship_bias,
               benchmark_approximate, costs, delisted_ranked, summary
        FROM backtest_runs WHERE status = 'done' ORDER BY finished_at DESC, id DESC LIMIT 1
        """
    ).fetchone()
    if row is None:
        return None
    keys = (
        "id",
        "finished_at",
        "first_date",
        "last_date",
        "dates",
        "survivorship_bias",
        "benchmark_approximate",
        "costs",
        "delisted_ranked",
        "summary",
    )
    return dict(zip(keys, row, strict=True))


def stock_decile(conn: Conn, settings: Settings, isin: str, as_of: date) -> dict[str, Any] | None:
    """The stock's composite decile on the latest screen on or before `as_of`, ranked with
    the same weights as the backtest (nightly.profile)."""
    run = latest_run(conn, as_of)
    if run is None:
        return None
    stocks, values = load_run(conn, run.id)
    weights, gates = screen_profile(conn, settings.nightly.profile)
    presets = load_presets()
    res = score_universe(
        stocks,
        values,
        load_definitions(),
        weights,
        gates,
        coverage_min=presets.coverage_min,
        min_group_size=presets.min_group_size,
    )
    ranked = res.ranked
    me = next((s for s in ranked if s.isin == isin), None)
    if me is None or me.rank is None:
        return {"screen_as_of": run.as_of.isoformat(), "decile": None, "ranked": len(ranked)}
    return {
        "screen_as_of": run.as_of.isoformat(),
        "decile": decile_of(me.rank, len(ranked)),
        "rank": me.rank,
        "ranked": len(ranked),
    }


def analog_for(conn: Conn, settings: Settings, isin: str, as_of: date) -> dict[str, Any]:
    """What the card shows: the decile, and how that decile did over the next 3 and 6
    months in the latest backtest (excess total return over the TRI, net of costs)."""
    bt = latest_backtest(conn)
    if bt is None:
        return {"status": "no_backtest"}
    dec = stock_decile(conn, settings, isin, as_of)
    if dec is None or dec["decile"] is None:
        return {"status": "not_ranked", **(dec or {})}
    return {
        "status": "ok",
        **dec,
        "horizons": bt["summary"]["analog"][str(dec["decile"])],
        "backtest": {
            "id": bt["id"],
            "first_date": bt["first_date"].isoformat() if bt["first_date"] else None,
            "last_date": bt["last_date"].isoformat() if bt["last_date"] else None,
            "dates": bt["dates"],
            "survivorship_bias": bt["survivorship_bias"],
            "benchmark_approximate": bt["benchmark_approximate"],
            "costs": bt["costs"],
        },
    }
