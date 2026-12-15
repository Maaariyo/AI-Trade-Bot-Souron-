"""Loaders for the backtest and the forward evaluation: the benchmark TRI, the price
index's open and close, and per-stock opens, closes and dividends."""

from collections import defaultdict
from collections.abc import Iterable
from datetime import date

import numpy as np
import psycopg
from psycopg.rows import TupleRow

from services.backtest.returns import Action, StockSeries, adjusted_dividends
from services.factors.compute import BENCHMARK_INDEX
from services.ingest.benchmark import CODE as BENCHMARK_CODE

Conn = psycopg.Connection[TupleRow]

__all__ = ["BENCHMARK_CODE", "load_book", "load_index_open_close", "load_tri"]


def load_tri(
    conn: Conn, start: date | None = None, end: date | None = None
) -> tuple[dict[date, float], bool]:
    """The Nifty 500 TRI by trading day, and whether any value in range is the
    approximate fallback (price index plus dividend yield). Its dates are the trading
    calendar for evaluation."""
    rows = conn.execute(
        "SELECT trade_date, value, is_approximate FROM benchmark_values WHERE code = %s "
        "AND (%s::date IS NULL OR trade_date >= %s) AND (%s::date IS NULL OR trade_date <= %s) "
        "ORDER BY trade_date",
        (BENCHMARK_CODE, start, start, end, end),
    ).fetchall()
    return {d: float(v) for d, v, _ in rows}, any(a for _, _, a in rows)


def load_index_open_close(conn: Conn, start: date, end: date) -> dict[date, tuple[float, float]]:
    rows = conn.execute(
        "SELECT trade_date, open, close FROM index_prices WHERE index_code = %s "
        "AND trade_date BETWEEN %s AND %s",
        (BENCHMARK_INDEX, start, end),
    ).fetchall()
    return {d: (float(o), float(c)) for d, o, c in rows}


def load_book(conn: Conn, isins: Iterable[str], start: date, end: date) -> dict[str, StockSeries]:
    """Daily opens and closes (NSE when both exchanges have the day) and split-adjusted
    dividends for each ISIN. A corporate action reported by two sources counts once."""
    wanted = sorted(set(isins))
    if not wanted:
        return {}
    dates: dict[str, list[date]] = defaultdict(list)
    opens: dict[str, list[float]] = defaultdict(list)
    closes: dict[str, list[float]] = defaultdict(list)
    with conn.cursor() as cur:
        for isin, d, o, c in cur.stream(
            """
            SELECT DISTINCT ON (isin, trade_date) isin, trade_date, open_paise, close_paise
            FROM daily_prices
            WHERE isin = ANY(%s) AND trade_date BETWEEN %s AND %s
            ORDER BY isin, trade_date, exchange = 'NSE' DESC
            """,
            (wanted, start, end),
        ):
            dates[isin].append(d)
            opens[isin].append(float(o))
            closes[isin].append(float(c))
    actions: dict[str, list[Action]] = defaultdict(list)
    for isin, kind, ex, cash, before, after in conn.execute(
        """
        SELECT DISTINCT ON (isin, action_type, ex_date)
               isin, action_type, ex_date, cash_paise_per_share, shares_before, shares_after
        FROM corporate_actions
        WHERE isin = ANY(%s) AND action_type IN ('DIVIDEND', 'SPLIT', 'BONUS')
        ORDER BY isin, action_type, ex_date, ingested_at DESC
        """,
        (list(dates),),
    ):
        actions[isin].append(Action(kind, ex, cash, before, after))
    return {
        isin: StockSeries(
            dates[isin],
            np.array(opens[isin]),
            np.array(closes[isin]),
            adjusted_dividends(actions.get(isin, [])),
        )
        for isin in dates
    }
