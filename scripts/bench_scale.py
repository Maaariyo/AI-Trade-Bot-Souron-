"""Time the heavy jobs on a full-size synthetic universe: `make bench`.

Builds a throwaway schema (bench_scale) with about 5,470 securities, ~560 trading days of
prices, fundamentals for the ~2,600 that pass the price gates, the Nifty 500 and its TRI,
and 70 seeded verdicts a month. Then times one screen, the factor backtest, the track
record and the dashboard queries, and drops the schema. It never touches the public
schema or calls an LLM.

    uv run python scripts/bench_scale.py --url postgresql://... [--stocks 5470] [--months 12]

Measured on the build container (4 vCPU, 15 GB, local Postgres 16), 15 Dec 2026:
one screen 10 s, a 12-month backtest 124 s (peak 0.75 GB), the track record 4.5 s,
the verdict card's analog 0.3 s, each dashboard query under 5 ms.
"""

import argparse
import resource
import sys
import time as clock
from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.backtest.factor import analog_for, run_backtest
from services.backtest.forward import run_track_record
from services.backtest.returns import evaluation_dates
from services.config import Settings
from services.dashboard import (
    index_panels,
    todays_verdicts,
    verdict_alerts,
    watchlist_changes,
)
from services.db import connect
from services.factors.compute import run_screen
from services.migrate import apply_migrations
from services.money import IST
from tests.synthetic import AS_OF, isin_for, published, quarter_ends, trading_days
from tests.test_backtest_forward import seed_verdict

SCHEMA = "bench_scale"
SECTORS = (
    "Materials",
    "Technology",
    "Consumer Discretionary",
    "Financial Services",
    "Health Care",
    "Industrials",
    "Energy",
    "Consumer Staples",
    "Utilities",
    "Real Estate",
    "Media",
    "Telecom",
)


def seed(conn: Any, stocks: int, liquid: int, days_n: int) -> list[str]:
    rng = np.random.default_rng(42)
    days = trading_days(AS_OF, days_n)
    market = np.cumprod(1 + rng.normal(0.0004, 0.01, len(days))) * 20_000
    mret = np.diff(market) / market[:-1]
    with conn.cursor() as cur:
        with cur.copy(
            "COPY index_prices (index_code, trade_date, open, high, low, close, source) FROM STDIN"
        ) as cp:
            for d, c in zip(days, market, strict=True):
                v = round(float(c), 4)
                cp.write_row(("NIFTY 500", d, v, v, v, v, "bench"))
        with cur.copy(
            "COPY benchmark_values (code, trade_date, value, is_approximate, method, source) "
            "FROM STDIN"
        ) as cp:
            for d, c in zip(days, market, strict=True):
                cp.write_row(("NIFTY500_TRI", d, round(float(c) * 1.5, 4), False, "bench", "bench"))
    industries = [(f"{s} {k}", s) for s in SECTORS for k in range(4)]
    isins = [isin_for(i) for i in range(1, stocks + 1)]
    with conn.cursor() as cur:
        with cur.copy(
            "COPY securities (isin, name, nse_symbol, status, first_seen, last_seen, industry, "
            "sector, financial_type) FROM STDIN"
        ) as cp:
            for i, isin in enumerate(isins, start=1):
                ind, sec = industries[i % len(industries)]
                ftype = "BANK" if sec == "Financial Services" and i % 8 == 0 else "NONE"
                cp.write_row(
                    (isin, f"Bench {i} Ltd", f"BN{i}", "ACTIVE", AS_OF, AS_OF, ind, sec, ftype)
                )
        with cur.copy(
            "COPY daily_prices (isin, exchange, trade_date, open_paise, high_paise, low_paise, "
            "close_paise, volume, traded_value_paise, source) FROM STDIN"
        ) as cp:
            for k, isin in enumerate(isins):
                rets = 0.0003 + rng.uniform(0.6, 1.4) * mret + rng.normal(0, 0.015, len(mret))
                closes = rng.uniform(50, 3000) * np.concatenate(([1.0], np.cumprod(1 + rets)))
                vol = int(rng.uniform(2e5, 5e6) if k < liquid else rng.uniform(1e2, 5e4))
                for d, c in zip(days, closes, strict=True):
                    p = max(int(c * 100), 1)
                    cp.write_row((isin, "NSE", d, p, p, p, p, vol, p * vol, "bench"))
        q_ends = quarter_ends(AS_OF, 12)
        with cur.copy(
            "COPY fundamentals (isin, period_end, period_type, statement, field, value, unit, "
            "available_from, source) FROM STDIN"
        ) as cp:
            for isin in isins[:liquid]:
                shares = rng.uniform(5e7, 5e8)
                rev0, g = rng.uniform(200, 5000) * 1e9 / 4, rng.uniform(-0.02, 0.06)
                for k, qe in enumerate(q_ends):
                    rev, m = rev0 * (1 + g) ** k, rng.uniform(0.1, 0.3)
                    pat = rev * m * 0.5
                    for f, v in (
                        ("revenue", rev),
                        ("pat", pat),
                        ("eps", pat / shares),
                        ("ebitda", rev * m),
                    ):
                        cp.write_row((isin, qe, "Q", "PL", f, v, "paise", published(qe), "bench"))
                    for f, v in (
                        ("promoter_pct", 50.0),
                        ("promoter_pledge_pct", 2.0),
                        ("fii_pct", 15.0),
                        ("dii_pct", 12.0),
                    ):
                        cp.write_row(
                            (isin, qe, "Q", "SHAREHOLDING", f, v, "percent", published(qe), "bench")
                        )
                for fe in (d for d in q_ends if d.month == 3):
                    rev = rev0 * 4
                    pat, eq = rev * 0.1, rev * rng.uniform(0.4, 1.5)
                    for f, v, st in (
                        ("revenue", rev, "PL"),
                        ("pat", pat, "PL"),
                        ("eps", pat / shares, "PL"),
                        ("ebit", rev * 0.15, "PL"),
                        ("interest", rev * 0.01, "PL"),
                        ("cfo", pat, "CF"),
                        ("capex", rev * 0.05, "CF"),
                        ("equity", eq, "BS"),
                        ("total_debt", eq * 0.5, "BS"),
                        ("cash", rev * 0.1, "BS"),
                        ("shares_outstanding", shares, "BS"),
                    ):
                        unit = "shares" if f == "shares_outstanding" else "paise"
                        cp.write_row((isin, fe, "FY", st, f, v, unit, published(fe), "bench"))
        with cur.copy("COPY governance_checks (isin, checked_at, source) FROM STDIN") as cp:
            checked = datetime.combine(AS_OF - timedelta(days=30), time(0), tzinfo=UTC)
            for isin in isins:
                cp.write_row((isin, checked, "bench"))
    conn.execute("ANALYZE")
    return isins


def timed(label: str, fn: Callable[[], Any]) -> Any:
    t = clock.perf_counter()
    out = fn()
    print(f"{label:<44} {clock.perf_counter() - t:8.2f} s", flush=True)
    return out


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--url", required=True, help="an owner connection URL (creates a schema)")
    p.add_argument("--stocks", type=int, default=5470)
    p.add_argument("--liquid", type=int, default=2600, help="stocks that pass the price gates")
    p.add_argument("--months", type=int, default=12, help="backtest and verdict months")
    p.add_argument("--keep", action="store_true", help="keep the bench_scale schema")
    a = p.parse_args()
    with connect(a.url) as admin:
        admin.autocommit = True
        admin.execute(f'DROP SCHEMA IF EXISTS "{SCHEMA}" CASCADE')
        admin.execute(f'CREATE SCHEMA "{SCHEMA}"')
    sep = "&" if "?" in a.url else "?"
    conn = connect(f"{a.url}{sep}options=-csearch_path%3D{SCHEMA}")
    conn.autocommit = True
    try:
        apply_migrations(conn)
        days_n = 400 + 23 * (a.months + 1)  # the screen's price window plus the months
        isins = timed(
            f"seed {a.stocks} stocks x {days_n} days",
            lambda: seed(conn, a.stocks, a.liquid, days_n),
        )
        days = [r[0] for r in conn.execute("SELECT trade_date FROM benchmark_values ORDER BY 1")]
        evals = evaluation_dates(days)[-a.months :]
        timed("one screen (the nightly's screen step)", lambda: run_screen(conn, evals[-1][1]))
        for _, d in evals[:-1]:
            run_screen(conn, d)
        rng = np.random.default_rng(1)
        for _, d in evals:
            at = datetime.combine(d, time(23, 40), tzinfo=IST)
            for isin in rng.choice(isins[: a.liquid], 70, replace=False):
                seed_verdict(conn, str(isin), d, at, float(np.clip(rng.normal(0, 35), -90, 90)))
        settings = Settings(_env_file=None)
        now = datetime.now(UTC)
        timed(
            f"factor backtest, {a.months} months",
            lambda: run_backtest(conn, settings, now=now, months=a.months),
        )
        rid = timed("track record", lambda: run_track_record(conn, settings, now=now))
        n = conn.execute(
            "SELECT count(*), count(DISTINCT verdict_id) FROM track_record_observations "
            "WHERE run_id = %s",
            (rid,),
        ).fetchone()
        assert n is not None and n[0] == n[1], f"a verdict counted twice: {n}"
        run_screen(conn, AS_OF)
        timed(
            "verdict card analog (one stock)", lambda: analog_for(conn, settings, isins[0], AS_OF)
        )
        timed("dashboard: today's verdicts", lambda: todays_verdicts(conn))
        timed("dashboard: watchlist changes", lambda: watchlist_changes(conn))
        timed("dashboard: 14 index panels", lambda: index_panels(conn, settings.kite.index_codes))
        timed("verdict alerts", lambda: verdict_alerts(conn, evals[-1][1]))
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
        print(f"peak memory {peak:.0f} MB; {n[0]} observations from {n[1]} verdicts")
    finally:
        conn.close()
        if not a.keep:
            with connect(a.url) as admin:
                admin.autocommit = True
                admin.execute(f'DROP SCHEMA IF EXISTS "{SCHEMA}" CASCADE')


if __name__ == "__main__":
    main()
