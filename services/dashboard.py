"""The dashboard (SPEC section 8): Nifty 50 and Nifty 500, sector indices, today's verdicts
by conviction, watchlist changes, and the verdict alerts (rating flips, NO CONSENSUS).

Index changes are price-index moves (index_prices), not total returns, and are labelled
as past moves. Every number comes from stored rows; nothing here calls an LLM.

Rating flip: a stock's latest verdict and its previous one sit on opposite sides,
bullish (BUY, ACCUMULATE) against bearish (REDUCE, AVOID). A move into or out of HOLD or
NO CONSENSUS is a change (the watchlist panel shows it) but not a flip.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

import psycopg
from psycopg.rows import TupleRow

from services.alerts import raise_alert, resolve_alert

Conn = psycopg.Connection[TupleRow]

RATING_FLIP = "rating_flip"
NO_CONSENSUS = "no_consensus"
BROAD = ("NIFTY 50", "NIFTY 500")
BULLISH = frozenset({"BUY", "ACCUMULATE"})
BEARISH = frozenset({"REDUCE", "AVOID"})
MAX_NAMES = 8  # names spelt out in an alert message


def _months_back(d: date, months: int) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 - months, 12)
    m += 1
    for day in (d.day, 30, 29, 28):
        try:
            return date(y, m, day)
        except ValueError:
            continue
    raise AssertionError("unreachable")  # pragma: no cover


@dataclass(frozen=True)
class IndexPanel:
    code: str
    as_of: date | None
    close: float | None
    change_1d: float | None
    change_1m: float | None
    change_1y: float | None


def _close_on_or_before(conn: Conn, code: str, d: date) -> float | None:
    row = conn.execute(
        "SELECT close FROM index_prices WHERE index_code = %s AND trade_date <= %s "
        "ORDER BY trade_date DESC LIMIT 1",
        (code, d),
    ).fetchone()
    return float(row[0]) if row else None


def _change(close: float, prev: float | None) -> float | None:
    return close / prev - 1 if prev else None


def index_panels(conn: Conn, codes: Sequence[str]) -> list[IndexPanel]:
    """Latest close per index and its change over 1 trading day, 1 month and 1 year.

    1M and 1Y compare with the last close on or before the same date a month and a year
    earlier. An index with no prices is returned empty, so the page can say so.
    """
    out: list[IndexPanel] = []
    for code in codes:
        last = conn.execute(
            "SELECT trade_date, close FROM index_prices WHERE index_code = %s "
            "ORDER BY trade_date DESC LIMIT 2",
            (code,),
        ).fetchall()
        if not last:
            out.append(IndexPanel(code, None, None, None, None, None))
            continue
        day, close = last[0][0], float(last[0][1])
        out.append(
            IndexPanel(
                code,
                day,
                close,
                _change(close, float(last[1][1]) if len(last) > 1 else None),
                _change(close, _close_on_or_before(conn, code, _months_back(day, 1))),
                _change(close, _close_on_or_before(conn, code, _months_back(day, 12))),
            )
        )
    return out


def todays_verdicts(conn: Conn, limit: int = 100) -> tuple[date | None, list[dict[str, Any]]]:
    """The latest night's verdicts (the newest as_of), one per stock, by conviction."""
    row = conn.execute("SELECT max(as_of) FROM council_verdicts").fetchone()
    as_of: date | None = row[0] if row else None
    if as_of is None:
        return None, []
    rows = conn.execute(
        """
        SELECT * FROM (
            SELECT DISTINCT ON (v.isin) v.isin, s.name, s.nse_symbol, v.action, v.conviction,
                   v.consensus, v.confidence, v.run_id,
                   EXISTS (SELECT 1 FROM watchlist w WHERE w.isin = v.isin) AS watched
            FROM council_verdicts v JOIN securities s ON s.isin = v.isin
            WHERE v.as_of = %s
            ORDER BY v.isin, v.at DESC, v.id DESC
        ) t
        ORDER BY conviction DESC NULLS LAST, isin
        LIMIT %s
        """,
        (as_of, limit),
    ).fetchall()
    keys = (
        "isin",
        "name",
        "nse_symbol",
        "action",
        "conviction",
        "consensus",
        "confidence",
        "run_id",
        "watched",
    )
    return as_of, [dict(zip(keys, r, strict=True)) for r in rows]


def watchlist_changes(conn: Conn) -> list[dict[str, Any]]:
    """Each watchlist stock's latest verdict beside its previous one."""
    rows = conn.execute(
        """
        SELECT w.isin, s.name, s.nse_symbol,
               v1.action, v1.conviction, v1.as_of, v1.run_id,
               v2.action, v2.conviction, v2.as_of
        FROM watchlist w
        JOIN securities s ON s.isin = w.isin
        LEFT JOIN LATERAL (
            SELECT action, conviction, as_of, run_id, id FROM council_verdicts
            WHERE isin = w.isin ORDER BY as_of DESC, at DESC, id DESC LIMIT 1
        ) v1 ON true
        LEFT JOIN LATERAL (
            SELECT action, conviction, as_of FROM council_verdicts
            WHERE isin = w.isin AND id <> v1.id ORDER BY as_of DESC, at DESC, id DESC LIMIT 1
        ) v2 ON true
        ORDER BY s.name
        """
    ).fetchall()
    out: list[dict[str, Any]] = []
    for isin, name, sym, a1, c1, d1, run, a2, c2, d2 in rows:
        out.append(
            {
                "isin": isin,
                "name": name,
                "nse_symbol": sym,
                "action": a1,
                "conviction": c1,
                "as_of": d1,
                "run_id": run,
                "previous_action": a2,
                "previous_conviction": c2,
                "previous_as_of": d2,
                "changed": a1 is not None and a2 is not None and a1 != a2,
                "flip": is_flip(a2, a1),
                "conviction_change": c1 - c2 if c1 is not None and c2 is not None else None,
            }
        )
    return out


def is_flip(before: str | None, after: str | None) -> bool:
    return (before in BULLISH and after in BEARISH) or (before in BEARISH and after in BULLISH)


def _names(items: Sequence[str]) -> str:
    shown = ", ".join(items[:MAX_NAMES])
    return shown + (f" and {len(items) - MAX_NAMES} more" if len(items) > MAX_NAMES else "")


def verdict_alerts(conn: Conn, as_of: date) -> tuple[int, int]:
    """Raise, refresh or resolve the rating-flip and NO CONSENSUS alerts for the verdicts
    of `as_of`; returns (flips, no consensus). Call after a nightly or on-demand run."""
    rows = conn.execute(
        """
        SELECT DISTINCT ON (v.isin) v.isin, coalesce(s.nse_symbol, s.name), v.action,
               (SELECT p.action FROM council_verdicts p
                WHERE p.isin = v.isin AND (p.as_of < v.as_of OR (p.as_of = v.as_of AND p.id < v.id))
                ORDER BY p.as_of DESC, p.at DESC, p.id DESC LIMIT 1)
        FROM council_verdicts v JOIN securities s ON s.isin = v.isin
        WHERE v.as_of = %s
        ORDER BY v.isin, v.at DESC, v.id DESC
        """,
        (as_of,),
    ).fetchall()
    flips = [f"{label} {prev} → {now}" for _, label, now, prev in rows if is_flip(prev, now)]
    unsure = [label for _, label, now, _ in rows if now == "NO CONSENSUS"]
    day = f"{as_of:%d-%b-%Y}"
    if flips:
        raise_alert(
            conn,
            RATING_FLIP,
            f"{len(flips)} rating flip{'s' if len(flips) > 1 else ''} on {day}: {_names(flips)}.",
        )
    else:
        resolve_alert(conn, RATING_FLIP)
    if unsure:
        raise_alert(
            conn,
            NO_CONSENSUS,
            f"{len(unsure)} NO CONSENSUS verdict{'s' if len(unsure) > 1 else ''} on {day}: "
            f"{_names(unsure)}. Research further before acting on these.",
        )
    else:
        resolve_alert(conn, NO_CONSENSUS)
    return len(flips), len(unsure)


def sector_codes(codes: Sequence[str]) -> list[str]:
    return [c for c in codes if c not in BROAD]
