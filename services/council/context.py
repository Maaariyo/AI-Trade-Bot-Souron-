"""Market context for the data pack (Phase 4): peers, the industry, growth base rates,
index trends and the catalyst calendar.

Everything here is computed by code from stored data, point in time, so agents can
cite it like any other pack field. The peer table and the industry figures come from
the latest factor screen on or before the as-of date; quarterly aggregates and the
calendar read fundamentals and corporate actions public before the end of that day.

Base rates are cross-sectional: the share of today's universe whose trailing 3-year
CAGR reached each threshold. They say how common a growth rate is, not how likely a
given company is to sustain it.
"""

import math
import re
import statistics
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import psycopg
from psycopg.rows import TupleRow

from services.council.periods import next_quarter_end, quarter_label
from services.factors.compute import PitFundamentals, cutoff
from services.factors.engine import StockInput

PAISE_PER_CRORE = 1_000_000_000
PEERS, MIN_PEERS = 5, 3
PEER_FACTORS = (
    "revenue_cagr_3y",
    "revenue_yoy_ttm",
    "eps_cagr_3y",
    "roce",
    "roe",
    "ev_ebitda",
    "pb",
    "debt_equity",
    "mom_12_1",
)
GROUP_FACTORS = (*PEER_FACTORS, "price_vs_200dma", "vol_1y", "rel_strength_12m")
BASE_RATE_FACTORS = ("revenue_cagr_3y", "eps_cagr_3y")
BASE_RATE_THRESHOLDS = (0, 5, 10, 15, 20, 25, 30, 40)
MIN_BASE_RATE_COMPANIES = 20
MIN_GROUP_VALUES = 3
AGG_QUARTERS = 8
INDEX_RETURNS = (
    ("return_1m_pct", 21),
    ("return_3m_pct", 63),
    ("return_6m_pct", 126),
    ("return_12m_pct", 252),
)
INDEX_STALE_DAYS = 10
MAX_ACTIONS = 10
# SEBI LODR regulation 33: quarterly results within 45 days of the quarter end, and the
# audited annual results (the March quarter) within 60 days.
RESULTS_DAYS, ANNUAL_RESULTS_DAYS = 45, 60

Summary = Callable[[str], dict[str, Any]]


@dataclass(frozen=True)
class Screen:
    """One factor-screen run as loaded for the pack."""

    as_of: date
    stocks: list[StockInput]
    values: dict[str, dict[str, float]]

    def stock(self, isin: str) -> StockInput | None:
        return next((s for s in self.stocks if s.isin == isin), None)


def _cr(paise: float | None) -> float | None:
    return None if paise is None else round(paise / PAISE_PER_CRORE, 2)


def key(text: str) -> str:
    """A dotted-path-safe key: letters, digits and underscores, not starting with a digit."""
    k = re.sub(r"\W+", "_", text.strip()).strip("_")
    return k if k and not k[0].isdigit() else f"x_{k}"


def group(screen: Screen, me: StockInput, min_size: int) -> tuple[str, str, list[StockInput]]:
    """The stock's industry (active members, itself included), or its sector when the
    industry has fewer than `min_size` members."""
    active = [s for s in screen.stocks if s.status == "ACTIVE" or s.isin == me.isin]
    if me.industry:
        members = [s for s in active if s.industry == me.industry]
        if len(members) >= min_size or not me.sector:
            return "industry", me.industry, members
    if me.sector:
        return "sector", me.sector, [s for s in active if s.sector == me.sector]
    return "none", "", [me]


def peers_section(screen: Screen, me: StockInput, summary: Summary) -> dict[str, Any]:
    """Up to 5 rivals nearest in market cap: same industry, or same sector when the
    industry has fewer than 3 other companies. `summary` gives each one's latest-FY and
    trailing-twelve-month figures (`company_summary` in datapack.py)."""
    basis, name, members = group(screen, me, MIN_PEERS + 1)
    rivals = [s for s in members if s.isin != me.isin and s.mcap_paise]
    if me.mcap_paise:
        mine = me.mcap_paise
        rivals.sort(key=lambda s: (abs(math.log((s.mcap_paise or 1) / mine)), s.isin))
    else:
        rivals.sort(key=lambda s: (-(s.mcap_paise or 0), s.isin))
    companies: dict[str, Any] = {}
    for s in rivals[:PEERS]:
        mcap_cr = _cr(s.mcap_paise)
        row: dict[str, Any] = {"name": s.name, "nse_symbol": s.nse_symbol or "", "mcap_cr": mcap_cr}
        vals = screen.values.get(s.isin, {})
        row["factors"] = {f: round(vals[f], 2) for f in PEER_FACTORS if f in vals}
        row.update(summary(s.isin))
        row.update(valuation(mcap_cr, row))
        companies[s.isin] = row
    if not companies:
        return {}
    return {
        "basis": basis,
        "group": name,
        "screen_as_of": screen.as_of.isoformat(),
        "companies": companies,
    }


def valuation(mcap_cr: float | None, summary: dict[str, Any]) -> dict[str, float]:
    """P/E on trailing-twelve-month and on latest-FY profit, when profit is positive."""
    out: dict[str, float] = {}
    if not mcap_cr:
        return out
    for name, pat_key in (("pe_ttm", "ttm_pat_cr"), ("pe_latest_fy", "fy_pat_cr")):
        pat = summary.get(pat_key)
        if isinstance(pat, int | float) and pat > 0:
            out[name] = round(mcap_cr / pat, 2)
    return out


def _median_block(members: Sequence[StockInput], screen: Screen) -> dict[str, float]:
    out: dict[str, float] = {}
    for f in GROUP_FACTORS:
        vals = [screen.values[s.isin][f] for s in members if f in screen.values.get(s.isin, {})]
        if len(vals) >= MIN_GROUP_VALUES:
            out[f] = round(statistics.median(vals), 2)
    return out


def _share(members: Sequence[StockInput], screen: Screen, f: str) -> float | None:
    vals = [screen.values[s.isin][f] for s in members if f in screen.values.get(s.isin, {})]
    if len(vals) < MIN_GROUP_VALUES:
        return None
    return round(sum(v > 0 for v in vals) / len(vals) * 100, 1)


def quarterly_aggregate(
    conn: psycopg.Connection[TupleRow], isins: Sequence[str], as_of: date
) -> dict[str, Any]:
    """Industry totals per quarter: aggregate EBITDA margin over companies reporting both
    revenue and EBITDA, and same-company revenue growth over a year earlier."""
    rows = conn.execute(
        """
        SELECT DISTINCT ON (isin, period_end, field) isin, period_end, field, value
        FROM fundamentals
        WHERE isin = ANY(%s) AND period_type = 'Q' AND field IN ('revenue', 'ebitda')
          AND available_from < %s AND period_end > %s AND period_end <= %s
        ORDER BY isin, period_end, field, available_from DESC
        """,
        (list(isins), cutoff(as_of), as_of - timedelta(days=3 * 366 + 100), as_of),
    ).fetchall()
    by_q: dict[date, dict[str, dict[str, float]]] = defaultdict(lambda: defaultdict(dict))
    for isin, period_end, fld, value in rows:
        by_q[period_end][isin][fld] = float(value)
    out: dict[str, Any] = {}
    for q in sorted(by_q)[-AGG_QUARTERS:]:
        cos = by_q[q]
        both = [v for v in cos.values() if v.get("revenue", 0) > 0 and "ebitda" in v]
        block: dict[str, float] = {"companies": float(len(cos))}
        if len(both) >= MIN_GROUP_VALUES:
            block["ebitda_margin_pct"] = round(
                sum(v["ebitda"] for v in both) / sum(v["revenue"] for v in both) * 100, 2
            )
        year_ago = next((p for p in by_q if p.year == q.year - 1 and p.month == q.month), None)
        if year_ago is not None:
            pairs = [
                (cos[i]["revenue"], by_q[year_ago][i]["revenue"])
                for i in cos
                if cos[i].get("revenue") is not None
                and by_q[year_ago].get(i, {}).get("revenue", 0) > 0
            ]
            if len(pairs) >= MIN_GROUP_VALUES:
                block["same_company_revenue_yoy_pct"] = round(
                    (sum(a for a, _ in pairs) / sum(b for _, b in pairs) - 1) * 100, 2
                )
                block["companies_compared"] = float(len(pairs))
        out[quarter_label(q)] = block
    return out


def sector_section(
    conn: psycopg.Connection[TupleRow],
    screen: Screen,
    me: StockInput,
    as_of: date,
    min_group_size: int,
) -> dict[str, Any]:
    basis, name, members = group(screen, me, min_group_size)
    if basis == "none":
        return {}
    out: dict[str, Any] = {
        "basis": basis,
        "group": name,
        "companies": len(members),
        "screen_as_of": screen.as_of.isoformat(),
        "median": _median_block(members, screen),
    }
    for label, f in (
        ("share_above_200dma_pct", "price_vs_200dma"),
        ("share_positive_momentum_pct", "mom_12_1"),
    ):
        if (v := _share(members, screen, f)) is not None:
            out[label] = v
    out["quarterly"] = quarterly_aggregate(conn, [s.isin for s in members], as_of)
    return out


def base_rates(screen: Screen) -> dict[str, Any]:
    """How common each trailing 3-year growth rate is across the screened universe."""
    out: dict[str, Any] = {}
    for f in BASE_RATE_FACTORS:
        vals = sorted(v[f] for v in screen.values.values() if f in v)
        if len(vals) < MIN_BASE_RATE_COMPANIES:
            continue
        q = statistics.quantiles(vals, n=20)
        block: dict[str, float] = {
            "companies": float(len(vals)),
            "median_pct": round(statistics.median(vals), 2),
            "p75_pct": round(q[14], 2),
            "p90_pct": round(q[17], 2),
        }
        for t in BASE_RATE_THRESHOLDS:
            block[f"share_at_least_{t}_pct"] = round(sum(v >= t for v in vals) / len(vals) * 100, 1)
        out[f] = block
    if out:
        out["screen_as_of"] = screen.as_of.isoformat()
        out["note"] = "share of screened companies whose trailing 3-year CAGR reached each level"
    return out


def indices_section(conn: psycopg.Connection[TupleRow], as_of: date) -> dict[str, Any]:
    """Price returns of every stored index with a close in the last 10 days."""
    rows = conn.execute(
        "SELECT index_code, trade_date, close FROM index_prices "
        "WHERE trade_date > %s AND trade_date <= %s ORDER BY index_code, trade_date",
        (as_of - timedelta(days=400), as_of),
    ).fetchall()
    series: dict[str, list[tuple[date, float]]] = defaultdict(list)
    for code, d, close in rows:
        series[code].append((d, float(close)))
    out: dict[str, Any] = {}
    for code, s in sorted(series.items()):
        if (as_of - s[-1][0]).days > INDEX_STALE_DAYS:
            continue
        closes = [c for _, c in s]
        block: dict[str, Any] = {"name": code, "close_date": s[-1][0].isoformat()}
        for name, n in INDEX_RETURNS:
            if len(closes) > n and closes[-1 - n] > 0:
                block[name] = round((closes[-1] / closes[-1 - n] - 1) * 100, 2)
        out[key(code)] = block
    return out


def calendar(
    conn: psycopg.Connection[TupleRow], pit: PitFundamentals, isin: str, as_of: date
) -> dict[str, Any]:
    """Known upcoming corporate actions and the regulatory deadline for the next results."""
    out: dict[str, Any] = {}
    cut = cutoff(as_of)
    actions: dict[str, Any] = {}
    for aid, kind, ex_date, record_date, cash, before, after, desc in conn.execute(
        """
        SELECT id, action_type, ex_date, record_date, cash_paise_per_share, shares_before,
               shares_after, description
        FROM corporate_actions WHERE isin = %s AND ex_date > %s AND available_from < %s
        ORDER BY ex_date, id LIMIT %s
        """,
        (isin, as_of, cut, MAX_ACTIONS),
    ):
        row: dict[str, Any] = {"type": kind, "ex_date": ex_date.isoformat()}
        if record_date:
            row["record_date"] = record_date.isoformat()
        if cash is not None:
            row["dividend_rs_per_share"] = round(cash / 100, 2)
        if before and after:
            row["shares_before"], row["shares_after"] = before, after
        if desc:
            row["description"] = desc[:200]
        actions[f"a{aid}"] = row
    if actions:
        out["corporate_actions"] = actions
    versions = pit.rows.get(("revenue", "Q"), {})
    public = {
        end: min(a for a, _ in v if a < cut)
        for end, v in versions.items()
        if any(a < cut for a, _ in v)
    }
    if public:
        last = max(public)
        nxt = next_quarter_end(last)
        days = ANNUAL_RESULTS_DAYS if nxt.month == 3 else RESULTS_DAYS
        due = nxt + timedelta(days=days)
        out["results"] = {
            "last_quarter": quarter_label(last),
            "last_published_on": public[last].date().isoformat(),
            "next_quarter": quarter_label(nxt),
            "next_due_by": due.isoformat(),
            "rule": "SEBI LODR reg. 33: within 45 days of the quarter end, 60 for the March "
            "quarter",
        }
        if due < as_of:
            out["results"]["overdue"] = True
    return out
