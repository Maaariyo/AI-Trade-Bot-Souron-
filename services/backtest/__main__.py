"""`make backtest [ARGS="--months 24"]` and `make track-record`.

backtest      the factor backtest: monthly point-in-time screens, decile returns net of
              costs against the Nifty 500 TRI, and the verdict card's analog
track-record  the forward evaluation of the council against the factor screen
"""

import argparse
import logging
from collections.abc import Sequence
from datetime import UTC, date, datetime

from services.backtest.factor import run_backtest
from services.backtest.forward import run_track_record
from services.config import get_settings
from services.db import connect


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x * 100:+.2f}%"


def _num(x: float | None, places: int = 3) -> str:
    return "n/a" if x is None else f"{x:+.{places}f}"


def main(argv: Sequence[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    p = argparse.ArgumentParser(prog="python -m services.backtest", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    bt = sub.add_parser("backtest", help="run the factor backtest")
    bt.add_argument("--months", type=int, default=None, help="evaluation dates to go back")
    bt.add_argument("--end", type=date.fromisoformat, default=None, help="last TRI date to use")
    sub.add_parser("track-record", help="run the forward evaluation")
    a = p.parse_args(argv)
    settings = get_settings()
    now = datetime.now(UTC)
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        if a.cmd == "backtest":
            run_id = run_backtest(conn, settings, now=now, months=a.months, end=a.end)
            row = conn.execute(
                "SELECT dates, observations, first_date, last_date, survivorship_bias, "
                "delisted_ranked, summary FROM backtest_runs WHERE id = %s",
                (run_id,),
            ).fetchone()
            assert row is not None
            dates, n_obs, first, last, surv, delisted, summary = row
            print(f"backtest {run_id}: {dates} dates {first}..{last}, {n_obs} observations")
            if surv:
                print(
                    f"  survivorship bias: no licensed delisted history (D5); "
                    f"{delisted} delisted names had prices and were ranked"
                )
            print("  decile  n      mean 1M excess  median 1M excess")
            for r in summary["deciles"]["1m"]:
                print(
                    f"  {r['decile']:>6}  {r['n']:<6} {_pct(r['mean_excess']):>14}  "
                    f"{_pct(r['median_excess']):>16}"
                )
            roll = summary["rolling"]
            share = "n/a" if roll["share"] is None else f"{roll['share'] * 100:.0f}%"
            print(
                f"  top beat bottom in {roll['top_beat_bottom']} of {roll['windows']} rolling "
                f"{roll['months']}-month windows ({share}; bar {roll['pass_share'] * 100:.0f}%)"
            )
        else:
            run_id = run_track_record(conn, settings, now=now)
            row = conn.execute(
                "SELECT report FROM track_record_runs WHERE id = %s", (run_id,)
            ).fetchone()
            assert row is not None
            report = row[0]
            dc, prim = report["date_count"], report["primary"]["1m"]
            print(f"track record {run_id}: {report['observations']} observations")
            print(
                f"  dates counted {dc['counted']} of {dc['bar']} ({dc['stage']}): {dc['reading']}"
            )
            print(
                f"  mean IC of C {_num(prim['mean_ic_c'])}, of S {_num(prim['mean_ic_s'])}, "
                f"difference {_num(prim['diff']['mean'])} (t {_num(prim['diff']['t'], 2)})"
            )


if __name__ == "__main__":
    main()
