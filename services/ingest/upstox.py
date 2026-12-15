"""Upstox connector (decision D1, free option): instruments, candles, fundamentals.

Verified against Upstox's developer documentation and live instrument files
(4 Dec 2026). Auth is the 1-year read-only Analytics Token
(UPSTOX_ANALYTICS_TOKEN): no daily login. Rate limit for these APIs is
50/s, 500/min and 2,000 per 30 minutes; the client defaults to 1 request a
second, which stays inside all three.

What the free data does not include, so those factors stay empty: borrowings
(debt/equity, EV/EBITDA, ROCE, interest cover), capex (FCF yield), promoter
pledges, and bank asset-quality ratios.

Upstox's EPS history is not adjusted for bonuses or splits (e.g. Reliance
FY23 98.59 vs FY25 51.47 after a 1:1 bonus), while candles are. EPS is
therefore not stored: P/E is computed from market cap and profit after tax, and
EPS growth falls back to profit growth. Current shares = latest FY PAT / latest
FY basic EPS (consolidated PAT can include minority interest, so this is
approximate); compute.py scales it for any later split or bonus.

Upstox gives no filing dates. available_from is estimated from SEBI's
deadlines and flagged as estimated: results 45 days after quarters 1-3 and 60
days after the March quarter or year; shareholding 21 days after the quarter.
"""

import gzip
import json
import logging
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as dtime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import quote, urlencode

from services.ingest.corporate_actions import CorporateAction
from services.ingest.fundamentals import FundamentalRow, PeriodType, Statement, Unit
from services.ingest.prices import Candle, RateLimiter, date_chunks
from services.ingest.security_master import Listing
from services.money import IST, ist_date, to_paise

if TYPE_CHECKING:
    from services.config import Settings

log = logging.getLogger(__name__)

API = "https://api.upstox.com"
INSTRUMENTS = "https://assets.upstox.com/market-quote/instruments/exchange/"
MAX_DAILY_DAYS = 3650  # "1 decade leading up to the to_date"
CRORE_PAISE = Decimal(10_000_000) * 100
UNIT_PAISE = {"crore": CRORE_PAISE, "lakh": Decimal(100_000) * 100, "rupees": Decimal(100)}

# Equity ISINs: IN + E (company) + 4-char issuer + "01" (equity shares) + serial + check.
EQUITY_ISIN = re.compile(r"^INE[A-Z0-9]{4}01[A-Z0-9]{2}[0-9]$")
NSE_SME_SERIES = frozenset({"SM", "ST", "SZ"})
BSE_SME_GROUPS = frozenset({"M", "MT", "MS"})
INDEX_KEYS = {
    "NIFTY 50": "NSE_INDEX|Nifty 50",
    "NIFTY 500": "NSE_INDEX|Nifty 500",
    "NIFTY BANK": "NSE_INDEX|Nifty Bank",
    "NIFTY IT": "NSE_INDEX|Nifty IT",
    "NIFTY AUTO": "NSE_INDEX|Nifty Auto",
    "NIFTY FMCG": "NSE_INDEX|Nifty FMCG",
    "NIFTY PHARMA": "NSE_INDEX|Nifty Pharma",
    "NIFTY METAL": "NSE_INDEX|Nifty Metal",
    "NIFTY REALTY": "NSE_INDEX|Nifty Realty",
    "NIFTY ENERGY": "NSE_INDEX|Nifty Energy",
    "NIFTY FIN SERVICE": "NSE_INDEX|Nifty Fin Service",
    "NIFTY MEDIA": "NSE_INDEX|Nifty Media",
    "NIFTY PSU BANK": "NSE_INDEX|Nifty PSU Bank",
    "NIFTY PVT BANK": "NSE_INDEX|Nifty Pvt Bank",
}


class UpstoxError(RuntimeError):
    pass


class UpstoxAuthError(UpstoxError):
    """401/403: the token is missing, expired or revoked. Stops a run."""


class UpstoxNotConfigured(UpstoxError):
    pass


Opener = Callable[[urllib.request.Request, float], Any]


def _default_open(req: urllib.request.Request, timeout: float) -> Any:
    return urllib.request.urlopen(req, timeout=timeout)


class UpstoxClient:
    def __init__(
        self,
        token: str,
        *,
        limiter: RateLimiter | None = None,
        opener: Opener = _default_open,
        sleep: Callable[[float], None] = time.sleep,
        max_retries: int = 4,
    ) -> None:
        if not token.strip():
            raise UpstoxNotConfigured("UPSTOX_ANALYTICS_TOKEN is not set in .env")
        self._token = token.strip()
        self._limiter = limiter or RateLimiter(1.0)
        self._open = opener
        self._sleep = sleep
        self._retries = max_retries
        self.requests = 0

    def get(self, path: str, params: dict[str, str] | None = None) -> Any:
        url = API + path + (f"?{urlencode(params)}" if params else "")
        headers = {"Accept": "application/json", "Authorization": f"Bearer {self._token}"}
        for attempt in range(self._retries + 1):
            self._limiter.wait()
            self.requests += 1
            req = urllib.request.Request(url, headers=headers)
            try:
                with self._open(req, 30.0) as resp:
                    body = json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403):
                    raise UpstoxAuthError(f"Upstox rejected the token (HTTP {exc.code})") from exc
                if (exc.code == 429 or exc.code >= 500) and attempt < self._retries:
                    self._sleep(min(2.0**attempt, 30.0))
                    continue
                raise UpstoxError(f"HTTP {exc.code} for {path}: {_error_text(exc)}") from exc
            if body.get("status") != "success":
                raise UpstoxError(f"{path}: {body.get('errors') or body}")
            return body["data"]
        raise UpstoxError(f"{path}: retries exhausted")

    # --- Market data ---

    def daily_candles(self, instrument_key: str, start: date, end: date) -> list[list[Any]]:
        rows: list[list[Any]] = []
        for frm, to in date_chunks(start, end, MAX_DAILY_DAYS):
            data = self.get(
                f"/v3/historical-candle/{quote(instrument_key, safe='')}/days/1/{to}/{frm}"
            )
            rows += data.get("candles", [])
        return rows

    # --- Fundamentals (by ISIN) ---

    def fundamentals(self, isin: str, endpoint: str, **params: str) -> Any:
        return self.get(f"/v2/fundamentals/{isin}/{endpoint}", params or None)


def _error_text(exc: urllib.error.HTTPError) -> str:
    try:
        body = json.loads(exc.read())
        errs = body.get("errors") or []
        return "; ".join(f"{e.get('errorCode')}: {e.get('message')}" for e in errs) or str(body)
    except (ValueError, AttributeError):
        return exc.reason if isinstance(exc.reason, str) else "error"


def download_instruments(name: str, *, opener: Opener = _default_open) -> list[dict[str, Any]]:
    """Public instrument file (no token): NSE, BSE or suspended-instrument."""
    req = urllib.request.Request(INSTRUMENTS + f"{name}.json.gz", headers={"Accept": "*/*"})
    with opener(req, 120.0) as resp:
        rows: list[dict[str, Any]] = json.loads(gzip.decompress(resp.read()))
    return rows


# --- Candles ------------------------------------------------------------------------------


def candles_from_upstox(rows: Iterable[list[Any]]) -> list[Candle]:
    """[timestamp, open, high, low, close, volume, oi] rows, oldest first."""
    out = [
        Candle(
            trade_date=ist_date(datetime.fromisoformat(r[0])),
            open_paise=to_paise(r[1]),
            high_paise=to_paise(r[2]),
            low_paise=to_paise(r[3]),
            close_paise=to_paise(r[4]),
            volume=int(r[5]),
        )
        for r in rows
    ]
    return sorted(out, key=lambda c: c.trade_date)


def equity_key(exchange: str, isin: str) -> str:
    return f"{exchange}_EQ|{isin}"


# --- Security master from instrument files ------------------------------------------------


def listings_from_instruments(
    nse: Iterable[dict[str, Any]],
    bse: Iterable[dict[str, Any]],
    suspended: Iterable[dict[str, Any]] = (),
    known_isins: set[str] | None = None,
) -> list[Listing]:
    """Equity listings from Upstox's NSE and BSE files.

    Suspended rows are used only for ISINs already in the security master, so
    the thousands of long-dead entries in that file don't become new rows.
    """
    out: list[Listing] = []

    def add(row: dict[str, Any], status: Literal["ACTIVE", "SUSPENDED"]) -> None:
        isin = (row.get("isin") or "").upper()
        if not EQUITY_ISIN.match(isin):
            return
        exchange = row.get("exchange") or row["segment"].split("_")[0]
        kind = row.get("instrument_type") or ""
        if exchange == "NSE":
            out.append(
                Listing(
                    "NSE",
                    isin,
                    row.get("name") or isin,
                    row["trading_symbol"],
                    status,
                    is_sme=kind in NSE_SME_SERIES,
                    series=kind,
                )
            )
        elif exchange == "BSE":
            out.append(
                Listing(
                    "BSE",
                    isin,
                    row.get("name") or isin,
                    row["trading_symbol"],
                    status,
                    is_sme=kind in BSE_SME_GROUPS,
                    bse_code=str(row.get("exchange_token")),
                )
            )

    active: set[tuple[str, str]] = set()
    for row in [*nse, *bse]:
        if row.get("segment") in ("NSE_EQ", "BSE_EQ"):
            add(row, "ACTIVE")
            active.add((row.get("segment", ""), (row.get("isin") or "").upper()))
    for row in suspended:
        isin = (row.get("isin") or "").upper()
        if known_isins is not None and isin not in known_isins:
            continue
        if (row.get("segment", ""), isin) in active or row.get("segment") not in (
            "NSE_EQ",
            "BSE_EQ",
        ):
            continue
        add(row, "SUSPENDED")
    # NSE names are truncated at 24 characters; keep the longer of the two names.
    longest: dict[str, str] = {}
    for lst in out:
        if len(lst.name) > len(longest.get(lst.isin, "")):
            longest[lst.isin] = lst.name
    return [Listing(**{**lst.__dict__, "name": longest[lst.isin]}) for lst in out]


# --- Fundamentals ------------------------------------------------------------------------

_MONTHS = {
    m: i
    for i, m in enumerate(
        ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
        start=1,
    )
}


def period_end(label: str) -> date:
    """'Mar 2026' -> 2026-03-31."""
    mon, year = label.split()
    m, y = _MONTHS[mon[:3].title()], int(year)
    return date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)


def estimated_available(period: date, kind: Literal["results", "shareholding"]) -> datetime:
    """SEBI deadline after the period end, at 18:00 IST (after market close)."""
    days = 21 if kind == "shareholding" else (60 if period.month == 3 else 45)
    return datetime.combine(period + timedelta(days=days), dtime(18, 0), tzinfo=IST)


def _scale(data: dict[str, Any]) -> Decimal:
    unit = str(data.get("units_in") or "crore").lower()
    if unit not in UNIT_PAISE:
        raise UpstoxError(f"unknown units_in {unit!r}")
    return UNIT_PAISE[unit]


def _history(items: list[dict[str, Any]], key: str, name: str) -> dict[date, Decimal]:
    for item in items or []:
        if item.get(key) == name:
            return {
                period_end(h["period"]): Decimal(str(h["value"]))
                for h in item.get("history", [])
                if h.get("value") is not None
            }
    return {}


@dataclass
class UpstoxFundamentals:
    income_quarterly: dict[str, Any] | None = None
    income_yearly: dict[str, Any] | None = None
    balance_sheet: dict[str, Any] | None = None
    cash_flow: dict[str, Any] | None = None
    share_holdings: list[dict[str, Any]] | None = None


def fundamental_rows(isin: str, f: UpstoxFundamentals) -> list[FundamentalRow]:
    """Canonical rows (definitions.yaml `fields`) with estimated available_from."""
    rows: list[FundamentalRow] = []

    def add(
        stmt: Statement,
        ptype: PeriodType,
        fld: str,
        period: date,
        value: Decimal,
        unit: Unit,
        kind: Literal["results", "shareholding"] = "results",
    ) -> None:
        rows.append(
            FundamentalRow(
                isin,
                period,
                ptype,
                stmt,
                fld,
                value,
                unit,
                estimated_available(period, kind),
                estimated=True,
            )
        )

    # Current shares from the latest year with both PAT and basic EPS.
    shares: Decimal | None = None
    if f.income_yearly:
        scale = _scale(f.income_yearly)
        fs = f.income_yearly.get("full_statement") or []
        pat_y = _history(fs, "particular", "Profit After Tax") or _history(
            f.income_yearly.get("income_statement") or [], "category", "net_profit"
        )
        eps_y = _history(fs, "particular", "EPS - Basic")
        both = sorted(set(pat_y) & set(eps_y))
        if both and eps_y[both[-1]] > 0:
            latest = both[-1]
            shares = (pat_y[latest] * scale / 100 / eps_y[latest]).quantize(Decimal(1))
            add("BS", "FY", "shares_outstanding", latest, shares, "shares")

    statements: list[tuple[dict[str, Any] | None, PeriodType]] = [
        (f.income_quarterly, "Q"),
        (f.income_yearly, "FY"),
    ]
    for data, ptype in statements:
        if not data:
            continue
        scale = _scale(data)
        summary = data.get("income_statement") or []
        fs = data.get("full_statement") or []
        revenue = _history(fs, "particular", "Revenue") or _history(summary, "category", "revenue")
        pat = _history(fs, "particular", "Profit After Tax") or _history(
            summary, "category", "net_profit"
        )
        ebitda = _history(summary, "category", "operating_profit")
        for period, v in revenue.items():
            add("PL", ptype, "revenue", period, v * scale, "paise")
        for period, v in ebitda.items():
            add("PL", ptype, "ebitda", period, v * scale, "paise")
        for period, v in pat.items():
            add("PL", ptype, "pat", period, v * scale, "paise")

    if f.balance_sheet:
        scale = _scale(f.balance_sheet)
        for h in f.balance_sheet.get("history", []):
            if h.get("total_asset") is not None and h.get("total_liability") is not None:
                equity = Decimal(str(h["total_asset"])) - Decimal(str(h["total_liability"]))
                add("BS", "FY", "equity", period_end(h["period"]), equity * scale, "paise")

    if f.cash_flow:
        scale = _scale(f.cash_flow)
        fs = f.cash_flow.get("full_statement") or []
        cfo = _history(fs, "particular", "Cash flow from Operations") or _history(
            f.cash_flow.get("cash_flow") or [], "category", "operating"
        )
        for period, v in cfo.items():
            add("CF", "FY", "cfo", period, v * scale, "paise")
        for period, v in _history(fs, "particular", "Cash (End of the year)").items():
            add("BS", "FY", "cash", period, v * scale, "paise")

    if f.share_holdings:
        promoters = _history(f.share_holdings, "category", "promoters")
        fii = _history(f.share_holdings, "category", "fii")
        mf = _history(f.share_holdings, "category", "mutual_funds")
        other_dii = _history(f.share_holdings, "category", "other_dii")
        for period, v in promoters.items():
            add("SHAREHOLDING", "Q", "promoter_pct", period, v, "percent", "shareholding")
        for period, v in fii.items():
            add("SHAREHOLDING", "Q", "fii_pct", period, v, "percent", "shareholding")
        for period in set(mf) & set(other_dii):
            add(
                "SHAREHOLDING",
                "Q",
                "dii_pct",
                period,
                mf[period] + other_dii[period],
                "percent",
                "shareholding",
            )
    return rows


# --- Corporate actions -----------------------------------------------------------------------

_DATE_FMT = "%d %b %Y"


def _detail(event: dict[str, Any], *names: str) -> str | None:
    for d in event.get("event_details") or []:
        if str(d.get("name", "")).strip().lower() in names:
            return str(d.get("value"))
    return None


def corporate_actions_from(
    isin: str, events: Iterable[dict[str, Any]]
) -> tuple[list[CorporateAction], int]:
    """Dividends and bonuses. Returns (actions, events skipped).

    Splits and rights are skipped: their ratio format is not documented, and a
    misread factor would corrupt total returns. Upstox candles are already
    split-adjusted, so totals use prices_split_adjusted=True.
    """
    out: list[CorporateAction] = []
    skipped = 0
    for e in events:
        kind = str(e.get("name", "")).strip().lower()
        ex_raw = _detail(e, "ex dividend date", "ex date", "ex-date") or e.get("expiry_date")
        announced_raw = _detail(e, "announcement date")
        try:
            ex = datetime.strptime(str(ex_raw), _DATE_FMT).date()
            announced = (
                datetime.strptime(announced_raw, _DATE_FMT).replace(tzinfo=IST)
                if announced_raw
                else datetime.combine(ex, dtime(0), tzinfo=IST) - timedelta(days=1)
            )
        except (TypeError, ValueError):
            skipped += 1
            continue
        if kind == "dividend" and e.get("amount") is not None:
            out.append(
                CorporateAction(
                    isin,
                    "DIVIDEND",
                    ex,
                    announced,
                    cash_paise_per_share=to_paise(e["amount"]),
                    description=_detail(e, "details"),
                )
            )
        elif kind == "bonus" and e.get("ratio"):
            m = re.fullmatch(r"\s*(\d+)\s*:\s*(\d+)\s*", str(e["ratio"]))
            if not m:
                skipped += 1
                continue
            new, held = int(m.group(1)), int(m.group(2))
            out.append(
                CorporateAction(
                    isin,
                    "BONUS",
                    ex,
                    announced,
                    shares_before=held,
                    shares_after=held + new,
                    description=f"Bonus {new}:{held}",
                )
            )
        else:
            skipped += 1
    return out, skipped


def make_upstox_client(settings: "Settings") -> UpstoxClient:
    token = settings.upstox_analytics_token
    if token is None or not token.get_secret_value().strip():
        raise UpstoxNotConfigured("UPSTOX_ANALYTICS_TOKEN is not set in .env")
    return UpstoxClient(
        token.get_secret_value(), limiter=RateLimiter(settings.upstox.requests_per_second)
    )
