"""Per-stock data pack for the council (SPEC section 7, step 1).

One JSON document per (ISIN, as_of), built only from stored data and point in
time (CLAUDE.md rule 4): fundamentals public before the end of the as_of day,
prices up to as_of, filings, news and guidance dated on or before it. It holds
the factor percentiles, five years of financials, eight quarters, shareholding,
the management scorecard, governance events, every filing, document and news URL
an agent may web-fetch, and (v2) the peer table, industry aggregates, growth base
rates, index trends and the catalyst calendar (`context.py`).

The scorecard's actuals and hit counts are computed here, by code, from the
fundamentals (CLAUDE.md rule 10), using only QUOTE_VERIFIED and HUMAN_REVIEWED
guidance rows.

Every key is a plain identifier, so a dotted path such as
`financials.annual.FY25.revenue_cr` names one value for the calc tool and for
evidence. Money is in crore of rupees (`_cr`), percentages in percent (`_pct`).
The pack is hashed (sha256 of canonical JSON) and stored append-only.
"""

import hashlib
import json
import statistics
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import psycopg
from psycopg.rows import TupleRow
from psycopg.types.json import Jsonb

from services.council.context import (
    Screen,
    base_rates,
    calendar,
    indices_section,
    peers_section,
    sector_section,
    valuation,
)
from services.council.periods import fy_label, fy_of, month_end, parse_period, quarter_label
from services.council.validator import PackIndex, norm_url
from services.factors.compute import PitFundamentals, cutoff, latest_run, load_run, ttm
from services.factors.definitions import load_definitions, load_presets
from services.factors.engine import score_universe
from services.mgmt_guidance.review import USABLE

PACK_VERSION = 2  # v2 (Phase 4): peers, industry, base rates, indices, calendar, FCF
MAX_PACK_TOKENS = 60_000
# The pack cap is in 3-characters-per-token units, shared by every model. Each agent's own
# pre-call estimate (settings.tokens, about 2.3 for Haiku 5.5) guards its model's ceiling.
CHARS_PER_TOKEN = 3
PAISE_PER_CRORE = 1_000_000_000
ANNUAL_YEARS = 5
QUARTERS = 8
FILINGS_DAYS, MAX_FILINGS = 365, 40
NEWS_DAYS, MAX_NEWS = 90, 30
MAX_DIGESTS, MAX_DOCUMENTS = 10, 12
MAX_QUOTE_CHARS = 300

_MONEY = (
    "revenue",
    "ebitda",
    "ebit",
    "pat",
    "interest",
    "cfo",
    "capex",
    "equity",
    "total_debt",
    "cash",
)
_PCT = ("gnpa_pct", "nnpa_pct", "casa_pct", "car_pct", "credit_cost_pct")  # banks and NBFCs
FAMILY = {
    "REVENUE": "revenue",
    "REVENUE_GROWTH": "revenue",
    "EBITDA_MARGIN": "margin",
    "EBITDA": "profit",
    "PAT": "profit",
    "PAT_GROWTH": "profit",
    "CAPEX": "capex",
    "NET_DEBT": "debt",
    "OTHER": "other",
}
FAMILIES = ("revenue", "margin", "profit", "capex", "debt", "other")


class PackTooLarge(ValueError):
    pass


@dataclass(frozen=True)
class DataPack:
    isin: str
    as_of: date
    data: dict[str, Any]
    sha256: str
    token_estimate: int

    @property
    def text(self) -> str:
        return canonical_json(self.data)

    def index(self) -> PackIndex:
        return index_pack(self.data)


def canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# --- Fundamentals -------------------------------------------------------------------------


def load_pit(conn: psycopg.Connection[TupleRow], isin: str, as_of: date) -> PitFundamentals:
    pit = PitFundamentals()
    for fld, ptype, period_end, avail, value in conn.execute(
        "SELECT field, period_type, period_end, available_from, value FROM fundamentals "
        "WHERE isin = %s AND available_from < %s",
        (isin, cutoff(as_of)),
    ):
        pit.add(fld, ptype, period_end, avail, float(value))
    return pit


def _cr(paise: float | None) -> float | None:
    return None if paise is None else round(paise / PAISE_PER_CRORE, 2)


def _pct(a: float | None, b: float | None) -> float | None:
    if a is None or b is None or b <= 0:
        return None
    return round(a / b * 100, 2)


def _growth(new: float | None, old: float | None) -> float | None:
    if new is None or old is None or old <= 0:
        return None
    return round((new / old - 1) * 100, 2)


def _period_block(values: dict[str, float]) -> dict[str, float]:
    out: dict[str, float] = {}
    for f in _MONEY:
        if (v := _cr(values.get(f))) is not None:
            out[f"{f}_cr"] = v
    if "shares_outstanding" in values:
        out["shares_cr"] = round(values["shares_outstanding"] / 1e7, 4)
    for f in _PCT:
        if f in values:
            out[f] = round(values[f], 2)
    if "cfo" in values and "capex" in values:
        out["fcf_cr"] = round((values["cfo"] - values["capex"]) / PAISE_PER_CRORE, 2)
    for name, num, den in (
        ("ebitda_margin_pct", "ebitda", "revenue"),
        ("pat_margin_pct", "pat", "revenue"),
        ("roe_pct", "pat", "equity"),
    ):
        if (p := _pct(values.get(num), values.get(den))) is not None:
            out[name] = p
    return out


def financials(pit: PitFundamentals, as_of: date) -> dict[str, Any]:
    cut = cutoff(as_of)
    annual: dict[date, dict[str, float]] = {}
    quarterly: dict[date, dict[str, float]] = {}
    fields = {f for (f, _p) in pit.rows}
    for f in fields:
        for period_end, v in pit.series(f, "FY", cut):
            annual.setdefault(period_end, {})[f] = v
        for period_end, v in pit.series(f, "Q", cut):
            quarterly.setdefault(period_end, {})[f] = v
    years = sorted(annual)[-ANNUAL_YEARS:]
    quarters = sorted(quarterly)[-QUARTERS:]
    out_a: dict[str, Any] = {}
    for d in years:
        block = _period_block(annual[d])
        prior = next((annual[p] for p in annual if 350 <= (d - p).days <= 380), None)
        if prior is not None:
            for f in ("revenue", "pat"):
                if (g := _growth(annual[d].get(f), prior.get(f))) is not None:
                    block[f"{f}_yoy_pct"] = g
        out_a[fy_label(d)] = block
    out_q: dict[str, Any] = {}
    for d in quarters:
        block = _period_block(quarterly[d])
        prior = next((quarterly[p] for p in quarterly if 350 <= (d - p).days <= 380), None)
        if prior is not None:
            for f in ("revenue", "pat"):
                if (g := _growth(quarterly[d].get(f), prior.get(f))) is not None:
                    block[f"{f}_yoy_pct"] = g
        out_q[quarter_label(d)] = block
    return {"annual": out_a, "quarterly": out_q}


# --- Management scorecard (code computes every actual) ----------------------------------


def _period_value(
    pit: PitFundamentals, fld: str, kind: str, ends: list[date], as_of: datetime
) -> float | None:
    if kind == "FY":
        v = pit.at_period(fld, "FY", ends[-1], as_of)
        if v is not None:
            return v
    if fld in ("equity", "total_debt", "cash"):  # balance-sheet values are at the period end
        return pit.at_period(fld, "FY" if kind == "FY" else "Q", ends[-1], as_of)
    parts = [pit.at_period(fld, "Q", e, as_of) for e in ends]
    return sum(p for p in parts if p is not None) if all(p is not None for p in parts) else None


def _prior(ends: list[date]) -> list[date]:
    return [month_end(e.year - 1, e.month) for e in ends]


def guidance_actual(
    pit: PitFundamentals, metric: str, unit: str, kind: str, ends: list[date], as_of: datetime
) -> tuple[float | None, str | None]:
    """(actual in the row's canonical unit, reason it can't be computed)."""
    expected_unit = {
        "REVENUE_GROWTH": "percent",
        "PAT_GROWTH": "percent",
        "EBITDA_MARGIN": "percent",
        "OTHER": None,
    }.get(metric, "paise")
    if metric == "OTHER":
        return None, "metric OTHER is not computed"
    if unit != expected_unit:
        return None, f"unit {unit} does not fit metric {metric}"

    def val(fld: str, e: list[date] = ends) -> float | None:
        return _period_value(pit, fld, kind, e, as_of)

    if metric in ("REVENUE", "EBITDA", "PAT", "CAPEX"):
        return val(metric.lower()), None
    if metric == "EBITDA_MARGIN":
        ebitda, revenue = val("ebitda"), val("revenue")
        return (ebitda / revenue * 100 if ebitda is not None and revenue else None), None
    if metric in ("REVENUE_GROWTH", "PAT_GROWTH"):
        fld = "revenue" if metric == "REVENUE_GROWTH" else "pat"
        new, old = val(fld), val(fld, _prior(ends))
        return (_growth(new, old) if new is not None and old else None), None
    debt, cash = val("total_debt"), val("cash")
    return (debt - cash if debt is not None and cash is not None else None), None


def outcome(metric: str, actual: float, low: float, high: float) -> str:
    """MET or MISSED. Higher is better except net debt; capex is met within 10% of the plan."""
    if metric == "NET_DEBT":
        return "MET" if actual <= high else "MISSED"
    if metric == "CAPEX":
        return "MET" if low * 0.9 <= actual <= high * 1.1 else "MISSED"
    return "MET" if actual >= low else "MISSED"


def _display(value: float | None, unit: str) -> float | None:
    if value is None:
        return None
    return _cr(value) if unit == "paise" else round(value, 2)


def scorecard(
    conn: psycopg.Connection[TupleRow], pit: PitFundamentals, isin: str, as_of: date
) -> dict[str, Any]:
    """Guidance against delivery. Each (metric, detail, period) counts once, using the
    first target given; later restatements are listed with outcome RESTATED."""
    cut = cutoff(as_of)
    rows = conn.execute(
        """
        SELECT g.id, g.metric, g.metric_detail, g.target_period, g.stated_on, g.target_low,
               g.target_high, g.unit, g.quote, g.page_no, g.status, d.source_url
        FROM mgmt_guidance g JOIN documents d ON d.id = g.document_id
        WHERE g.isin = %s AND g.status = ANY(%s) AND g.stated_on <= %s
        ORDER BY g.stated_on, g.id
        """,
        (isin, list(USABLE), as_of),
    ).fetchall()
    summary: dict[str, Any] = {
        k: 0
        for k in (
            "targets",
            "hits",
            "misses",
            "pending",
            "no_data",
            "not_computable",
            "restated",
            "human_reviewed",
        )
    }
    for fam in FAMILIES:
        summary[f"{fam}_targets"] = 0
        summary[f"{fam}_hits"] = 0
    seen: set[tuple[str, str, str]] = set()
    first_fy: int | None = None
    out_rows: dict[str, Any] = {}
    for gid, metric, detail, period, stated_on, low, high, unit, quote, page, status, url in rows:
        low_f, high_f = float(low), float(high)
        parsed = parse_period(period)
        key = (metric, (detail or "").strip().lower(), period.replace(" ", "").upper())
        actual: float | None = None
        reason: str | None = None
        if key in seen:
            result = "RESTATED"
        elif parsed is None:
            result, reason = "NOT_COMPUTABLE", f"period {period!r} not understood"
        else:
            kind, ends = parsed
            actual, reason = guidance_actual(pit, metric, unit, kind, ends, cut)
            if reason:
                result = "NOT_COMPUTABLE"
            elif actual is None:
                due = ends[-1] + timedelta(days=60)
                result = "PENDING" if as_of < due else "NO_DATA"
            else:
                result = outcome(metric, actual, low_f, high_f)
        seen.add(key)
        fam = FAMILY[metric]
        tally = {
            "MET": "hits",
            "MISSED": "misses",
            "PENDING": "pending",
            "NO_DATA": "no_data",
            "NOT_COMPUTABLE": "not_computable",
            "RESTATED": "restated",
        }[result]
        summary[tally] += 1
        if result in ("MET", "MISSED"):
            summary["targets"] += 1
            summary[f"{fam}_targets"] += 1
            summary["human_reviewed"] += status == "HUMAN_REVIEWED"
            if result == "MET":
                summary[f"{fam}_hits"] += 1
            if parsed is not None:
                fy = fy_of(parsed[1][-1])
                first_fy = fy if first_fy is None else min(first_fy, fy)
        row: dict[str, Any] = {
            "metric": metric,
            "detail": detail or "",
            "period": period,
            "stated_on": stated_on.isoformat(),
            "unit": {"paise": "cr", "percent": "pct", "ratio": "x"}[unit],
            "target_low": _display(low_f, unit),
            "target_high": _display(high_f, unit),
            "actual": _display(actual, unit),
            "outcome": result,
            "status": status,
            "quote": quote[:MAX_QUOTE_CHARS],
        }
        if reason:
            row["why_not_computed"] = reason
        if url:
            row["source_url"] = url
            if page:
                row["page"] = page
        out_rows[f"g{gid}"] = {k: v for k, v in row.items() if v is not None}
    summary["since"] = f"FY{first_fy % 100:02d}" if first_fy else ""
    summary["rows"] = out_rows
    return summary


# --- Other sections -------------------------------------------------------------------------


def price_section(
    conn: psycopg.Connection[TupleRow], isin: str, as_of: date, mcap_paise: int | None
) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT DISTINCT ON (trade_date) trade_date, close_paise, traded_value_paise
        FROM daily_prices WHERE isin = %s AND trade_date > %s AND trade_date <= %s
        ORDER BY trade_date, exchange = 'NSE' DESC
        """,
        (isin, as_of - timedelta(days=400), as_of),
    ).fetchall()
    if not rows:
        return {}
    closes = [float(r[1]) for r in rows]
    out: dict[str, Any] = {
        "close_date": rows[-1][0].isoformat(),
        "close_rs": round(closes[-1] / 100, 2),
        "high_52w_close_rs": round(max(closes[-252:]) / 100, 2),
        "low_52w_close_rs": round(min(closes[-252:]) / 100, 2),
    }
    for name, n in (
        ("return_1m_pct", 21),
        ("return_3m_pct", 63),
        ("return_6m_pct", 126),
        ("return_12m_pct", 252),
    ):
        if len(closes) > n:
            out[name] = round((closes[-1] / closes[-1 - n] - 1) * 100, 2)
    recent = [r[2] for r in rows if r[0] > as_of - timedelta(days=91) and r[2] is not None]
    if recent:
        out["median_traded_value_3m_cr"] = _cr(statistics.median(recent))
    if mcap_paise:
        out["mcap_cr"] = _cr(mcap_paise)
    return out


def load_screen(conn: psycopg.Connection[TupleRow], as_of: date) -> Screen | None:
    run = latest_run(conn, as_of)
    if run is None:
        return None
    stocks, values = load_run(conn, run.id)
    return Screen(run.as_of, stocks, values)


def factor_section(screen: Screen | None, isin: str) -> dict[str, Any]:
    if screen is None:
        return {}
    me = screen.stock(isin)
    if me is None:
        return {"screen_as_of": screen.as_of.isoformat()}
    presets = load_presets()
    defs = load_definitions()
    result = score_universe(
        screen.stocks,
        screen.values,
        defs,
        presets.presets[presets.default],
        presets.gates,
        coverage_min=presets.coverage_min,
        min_group_size=presets.min_group_size,
    )
    scored = next(s for s in result.stocks if s.isin == isin)
    out: dict[str, Any] = {
        "screen_as_of": screen.as_of.isoformat(),
        "preset": presets.default,
        "passed_gates": scored.passed,
        "ranked_stocks": len(result.ranked),
        "values": {k: round(v, 4) for k, v in sorted(screen.values.get(isin, {}).items())},
        "percentile": {k: round(v, 1) for k, v in sorted(scored.percentiles.items())},
        "family_score": {k: round(v, 1) for k, v in sorted(scored.family_scores.items())},
    }
    if scored.reasons:
        out["gate_failures"] = "; ".join(scored.reasons)
    if scored.composite is not None:
        out["composite"] = round(scored.composite, 2)
    if scored.rank is not None:
        out["rank"] = scored.rank
    return out


SUMMARY_FY_FIELDS = (
    "revenue_cr",
    "pat_cr",
    "ebitda_margin_pct",
    "pat_margin_pct",
    "roe_pct",
    "revenue_yoy_pct",
    "pat_yoy_pct",
)


def company_summary(conn: psycopg.Connection[TupleRow], isin: str, as_of: date) -> dict[str, Any]:
    """Latest-FY figures (`fy_*`) and trailing-twelve-month ones (`ttm_*`) for one company."""
    pit = load_pit(conn, isin, as_of)
    cut = cutoff(as_of)
    out: dict[str, Any] = {}
    annual = financials(pit, as_of)["annual"]
    if annual:
        label = next(reversed(annual))
        out["latest_fy"] = label
        out.update({f"fy_{k}": annual[label][k] for k in SUMMARY_FY_FIELDS if k in annual[label]})
    revenue = ttm(pit, "revenue", cut)
    if revenue and revenue > 0:
        out["ttm_revenue_cr"] = _cr(revenue)
        for f in ("ebitda", "pat"):
            if (v := ttm(pit, f, cut)) is not None:
                out[f"ttm_{f}_margin_pct"] = round(v / revenue * 100, 2)
                if f == "pat":
                    out["ttm_pat_cr"] = _cr(v)
    return out


def shareholding(pit: PitFundamentals, as_of: date) -> dict[str, Any]:
    cut = cutoff(as_of)
    by_q: dict[date, dict[str, float]] = {}
    for f in ("promoter_pct", "promoter_pledge_pct", "fii_pct", "dii_pct"):
        for d, v in pit.series(f, "Q", cut):
            by_q.setdefault(d, {})[f] = round(v, 2)
    return {quarter_label(d): by_q[d] for d in sorted(by_q)[-QUARTERS:]}


def _dated_rows(conn: psycopg.Connection[TupleRow], isin: str, as_of: date) -> dict[str, Any]:
    cut = cutoff(as_of)
    filings = {
        f"f{fid}": {"date": filed.date().isoformat(), "category": cat, "title": title, "url": url}
        for fid, filed, cat, title, url in conn.execute(
            "SELECT id, filed_at, category, title, url FROM filings WHERE isin = %s "
            "AND filed_at < %s AND filed_at >= %s ORDER BY filed_at DESC LIMIT %s",
            (isin, cut, cut - timedelta(days=FILINGS_DAYS), MAX_FILINGS),
        )
    }
    documents = {
        f"d{did}": {"type": t, "date": d.isoformat(), "period": p or "", "url": u}
        for did, t, d, p, u in conn.execute(
            "SELECT id, doc_type, doc_date, period_label, source_url FROM documents "
            "WHERE isin = %s AND doc_date <= %s AND source_url IS NOT NULL "
            "ORDER BY doc_date DESC LIMIT %s",
            (isin, as_of, MAX_DOCUMENTS),
        )
    }
    news = {
        f"n{nid}": {
            "date": pub.date().isoformat() if pub else "",
            "title": title,
            "url": url,
            "publisher": publisher or "",
        }
        for nid, pub, title, url, publisher in conn.execute(
            "SELECT id, published_at, title, url, publisher FROM news_items WHERE isin = %s "
            "AND published_at < %s AND published_at >= %s ORDER BY published_at DESC LIMIT %s",
            (isin, cut, cut - timedelta(days=NEWS_DAYS), MAX_NEWS),
        )
    }
    digests = {
        f"day{d:%Y%m%d}": {"summary": s, "method": m}
        for d, s, m in conn.execute(
            "SELECT digest_date, summary, method FROM news_digests WHERE isin = %s "
            "AND digest_date <= %s ORDER BY digest_date DESC LIMIT %s",
            (isin, as_of, MAX_DIGESTS),
        )
    }
    events = {
        f"e{eid}": {"type": t, "date": d.isoformat(), "source": src, "note": note or ""}
        for eid, t, d, src, note in conn.execute(
            "SELECT id, event_type, event_date, source, note FROM governance_events "
            "WHERE isin = %s AND available_from < %s ORDER BY event_date DESC",
            (isin, cut),
        )
    }
    checked = conn.execute(
        "SELECT max(checked_at) FROM governance_checks WHERE isin = %s AND checked_at < %s",
        (isin, cut),
    ).fetchone()
    governance: dict[str, Any] = {"events": events}
    governance["last_checked"] = checked[0].date().isoformat() if checked and checked[0] else ""
    return {
        "filings": filings,
        "documents": documents,
        "news": {"items": news, "digests": digests},
        "governance": governance,
    }


def _strip_empty(x: Any) -> Any:
    if isinstance(x, dict):
        return {k: _strip_empty(v) for k, v in x.items() if v is not None}
    return x


def build_pack(conn: psycopg.Connection[TupleRow], isin: str, as_of: date) -> DataPack:
    sec = conn.execute(
        "SELECT name, nse_symbol, bse_code, industry, sector, financial_type, status, "
        "surveillance FROM securities WHERE isin = %s",
        (isin,),
    ).fetchone()
    if sec is None:
        raise ValueError(f"unknown ISIN {isin}")
    name, symbol, bse_code, industry, sector, ftype, status, surveillance = sec
    pit = load_pit(conn, isin, as_of)
    screen = load_screen(conn, as_of)
    me = screen.stock(isin) if screen else None
    mcap = me.mcap_paise if me else None
    fin = financials(pit, as_of)
    price = price_section(conn, isin, as_of, mcap)
    me_summary = company_summary(conn, isin, as_of)
    price.update(valuation(_cr(mcap), me_summary))
    presets = load_presets()
    market: dict[str, Any] = {}
    if screen is not None and me is not None:
        market = {
            "peers": peers_section(screen, me, lambda i: company_summary(conn, i, as_of)),
            "industry": sector_section(conn, screen, me, as_of, presets.min_group_size),
        }
    if screen is not None:
        market["base_rates"] = base_rates(screen)
    data: dict[str, Any] = {
        "meta": {
            "pack_version": PACK_VERSION,
            "isin": isin,
            "name": name,
            "nse_symbol": symbol or "",
            "bse_code": bse_code or "",
            "industry": industry or "",
            "sector": sector or "",
            "financial_type": ftype,
            "listing_status": status,
            "surveillance": surveillance,
            "as_of": as_of.isoformat(),
            "units": "money in crore of rupees (_cr); percentages in percent (_pct); "
            "fiscal years end in March (FY25 = Apr 2024-Mar 2025)",
        },
        "price": price,
        "factors": factor_section(screen, isin),
        "financials": fin,
        "shareholding": shareholding(pit, as_of),
        "mgmt": {"guidance": scorecard(conn, pit, isin, as_of)},
        **market,
        "indices": indices_section(conn, as_of),
        "calendar": calendar(conn, pit, isin, as_of),
        **_dated_rows(conn, isin, as_of),
    }
    data = _strip_empty(data)
    # Trim the least essential lists until the estimate fits.
    for section, key in (("news", "items"), ("filings", None), ("news", "digests")):
        while _tokens(data) > MAX_PACK_TOKENS:
            target = data[section] if key is None else data[section][key]
            if not target:
                break
            target.pop(next(reversed(target)))  # oldest goes first
    tokens = _tokens(data)
    if tokens > MAX_PACK_TOKENS:
        raise PackTooLarge(
            f"pack for {isin} is about {tokens} tokens; the cap is {MAX_PACK_TOKENS}"
        )
    text = canonical_json(data)
    return DataPack(isin, as_of, data, hashlib.sha256(text.encode()).hexdigest(), tokens)


def _tokens(data: dict[str, Any]) -> int:
    return len(canonical_json(data)) // CHARS_PER_TOKEN + 1


def index_pack(data: dict[str, Any]) -> PackIndex:
    numbers: dict[str, float] = {}
    texts: dict[str, str] = {}
    urls: set[str] = set()

    def walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, f"{path}.{k}" if path else str(k))
        elif isinstance(node, bool):
            return
        elif isinstance(node, int | float):
            numbers[path] = float(node)
        elif isinstance(node, str):
            if node.startswith(("https://", "http://")):
                urls.add(norm_url(node))
            else:
                texts[path] = node

    walk(data, "")
    return PackIndex(numbers, texts, frozenset(urls))


def store_pack(conn: psycopg.Connection[TupleRow], pack: DataPack) -> None:
    """Append-only: a pack with the same hash is stored once."""
    conn.execute(
        "INSERT INTO council_packs (sha256, isin, as_of, pack, token_estimate) "
        "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (sha256) DO NOTHING",
        (pack.sha256, pack.isin, pack.as_of, Jsonb(pack.data), pack.token_estimate),
    )
