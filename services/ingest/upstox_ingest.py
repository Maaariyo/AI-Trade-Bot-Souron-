"""Upstox ingest jobs: security master, candles, fundamentals (decision D1).

Each job takes an UpstoxClient (or an instrument-file loader) so tests can
substitute recorded responses. Nothing here touches an exchange website.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

import psycopg
from psycopg.rows import TupleRow

from services.factors.definitions import classify_financial_type
from services.factors.gates import price_gate_results
from services.ingest import security_master as sm
from services.ingest.corporate_actions import upsert_actions
from services.ingest.fundamentals import upsert_fundamentals
from services.ingest.prices import (
    Candle,
    IngestResult,
    Target,
    date_chunks,
    ingest_candles,
    years_before,
)
from services.ingest.upstox import (
    INDEX_KEYS,
    MAX_DAILY_DAYS,
    UpstoxAuthError,
    UpstoxClient,
    UpstoxError,
    UpstoxFundamentals,
    candles_from_upstox,
    corporate_actions_from,
    equity_key,
    fundamental_rows,
    listings_from_instruments,
)
from services.money import ist_date

SOURCE = "upstox"
log = logging.getLogger(__name__)


# --- Security master -----------------------------------------------------------------------


def import_security_master(
    conn: psycopg.Connection[TupleRow],
    load: Callable[[str], list[dict[str, Any]]],
    *,
    as_of: date,
) -> sm.UpsertResult:
    """Full snapshot from Upstox's NSE, BSE and suspended instrument files."""
    known = {r[0] for r in conn.execute("SELECT isin FROM securities")}
    listings = listings_from_instruments(
        load("NSE"), load("BSE"), load("suspended-instrument"), known_isins=known
    )
    if len({x.isin for x in listings}) < 1000:
        raise UpstoxError(
            f"only {len(listings)} equity listings in the instrument files; refusing a snapshot "
            "that would mark most of the market delisted"
        )
    return sm.upsert_securities(conn, sm.merge_listings(listings), as_of=as_of, source=SOURCE)


# --- Candles -----------------------------------------------------------------------------


def upstox_targets(conn: psycopg.Connection[TupleRow]) -> list[Target]:
    """Active securities, NSE when listed there, else BSE; with the last stored close."""
    rows = conn.execute(
        """
        SELECT s.isin, CASE WHEN s.nse_symbol IS NOT NULL THEN 'NSE' ELSE 'BSE' END AS ex,
               last.trade_date, last.close_paise
        FROM securities s
        LEFT JOIN LATERAL (
            SELECT trade_date, close_paise FROM daily_prices dp
            WHERE dp.isin = s.isin
              AND dp.exchange = CASE WHEN s.nse_symbol IS NOT NULL THEN 'NSE' ELSE 'BSE' END
            ORDER BY trade_date DESC LIMIT 1
        ) last ON true
        WHERE s.status = 'ACTIVE'
        ORDER BY s.isin
        """
    ).fetchall()
    return [Target(r[0], r[1], 0, r[2], r[3]) for r in rows]


def ingest_upstox_prices(
    conn: psycopg.Connection[TupleRow],
    client: UpstoxClient,
    targets: list[Target],
    *,
    today: date,
    history_years: int,
) -> IngestResult:
    def fetch_range(t: Target, start: date, end: date) -> list[Candle]:
        return candles_from_upstox(client.daily_candles(equity_key(t.exchange, t.isin), start, end))

    result = ingest_candles(
        conn,
        targets,
        fetch_range,
        today=today,
        history_years=history_years,
        source=SOURCE,
        fatal=(UpstoxAuthError,),
        recoverable=(UpstoxError, ValueError, KeyError, IndexError),
    )
    result.requests = client.requests
    return result


def ingest_upstox_indices(
    conn: psycopg.Connection[TupleRow],
    client: UpstoxClient,
    codes: list[str],
    *,
    today: date,
    history_years: int,
) -> tuple[int, list[str]]:
    rows_written, missing = 0, []
    for code in codes:
        key = INDEX_KEYS.get(code)
        if key is None:
            missing.append(code)
            continue
        last = conn.execute(
            "SELECT max(trade_date) FROM index_prices WHERE index_code = %s", (code,)
        ).fetchone()
        start = (
            last[0] + timedelta(days=1) if last and last[0] else years_before(today, history_years)
        )
        if start > today:
            continue
        params = []
        for frm, to in date_chunks(start, today, MAX_DAILY_DAYS):
            for c in client.daily_candles(key, frm, to):
                params.append((code, ist_date_of(c[0]), c[1], c[2], c[3], c[4], SOURCE))
        if params:
            with conn.transaction(), conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO index_prices
                        (index_code, trade_date, open, high, low, close, source)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (index_code, trade_date) DO UPDATE SET open = EXCLUDED.open,
                        high = EXCLUDED.high, low = EXCLUDED.low, close = EXCLUDED.close,
                        source = EXCLUDED.source, ingested_at = now()
                    """,
                    params,
                )
            rows_written += len(params)
    return rows_written, missing


def ist_date_of(ts: str) -> date:
    return ist_date(datetime.fromisoformat(ts))


# --- Fundamentals, classification, corporate actions -----------------------------------------


@dataclass
class FundamentalsResult:
    stocks: int = 0
    rows: int = 0
    actions: int = 0
    actions_skipped: int = 0
    classified: int = 0
    failures: dict[str, str] = field(default_factory=dict)


def fundamentals_targets(
    conn: psycopg.Connection[TupleRow], *, as_of: date, all_active: bool
) -> list[str]:
    """Stocks that pass the price gates (SPEC section 5), or every active stock."""
    if all_active:
        return [
            r[0]
            for r in conn.execute(
                "SELECT isin FROM securities WHERE status = 'ACTIVE' ORDER BY isin"
            )
        ]
    return [r.isin for r in price_gate_results(conn, as_of=as_of) if r.passed]


def ingest_upstox_fundamentals(
    conn: psycopg.Connection[TupleRow],
    client: UpstoxClient,
    isins: list[str],
    *,
    statement_type: str = "consolidated",
) -> FundamentalsResult:
    out = FundamentalsResult()
    for isin in isins:
        out.stocks += 1
        try:
            f = UpstoxFundamentals(
                income_quarterly=client.fundamentals(
                    isin,
                    "income-statement",
                    type=statement_type,
                    time_period="quarterly",
                    fs="true",
                ),
                income_yearly=client.fundamentals(
                    isin, "income-statement", type=statement_type, time_period="yearly", fs="true"
                ),
                balance_sheet=client.fundamentals(isin, "balance-sheet", type=statement_type),
                cash_flow=client.fundamentals(isin, "cash-flow", type=statement_type, fs="true"),
                share_holdings=client.fundamentals(isin, "share-holdings"),
            )
            out.rows += upsert_fundamentals(conn, fundamental_rows(isin, f), source=SOURCE)
            actions, skipped = corporate_actions_from(
                isin, client.fundamentals(isin, "corporate-actions") or []
            )
            out.actions += upsert_actions(conn, actions, source=SOURCE)
            out.actions_skipped += skipped
            needs_class = conn.execute(
                "SELECT industry IS NULL FROM securities WHERE isin = %s", (isin,)
            ).fetchone()
            if needs_class and needs_class[0]:
                profile = client.fundamentals(isin, "company-profile")
                industry = (profile or {}).get("sector")
                if industry:
                    conn.execute(
                        "UPDATE securities SET industry = %s, financial_type = %s, "
                        "updated_at = now() WHERE isin = %s AND industry IS NULL",
                        (industry, classify_financial_type(industry, None), isin),
                    )
                    out.classified += 1
        except UpstoxAuthError:
            raise
        except (UpstoxError, ValueError, KeyError, TypeError) as exc:
            out.failures[isin] = f"{type(exc).__name__}: {exc}"
            log.warning("fundamentals failed for %s: %s", isin, exc)
    return out
