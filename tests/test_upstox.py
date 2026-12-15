"""Upstox connector tests. Fixtures in tests/fixtures/upstox are the documented example
responses, copied verbatim from Upstox's developer docs (4 Dec 2026)."""

import io
import json
import urllib.error
import urllib.request
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import psycopg
import pytest
from psycopg.rows import TupleRow

from services.config import Settings
from services.ingest.prices import RateLimiter
from services.ingest.upstox import (
    UpstoxAuthError,
    UpstoxClient,
    UpstoxError,
    UpstoxFundamentals,
    UpstoxNotConfigured,
    candles_from_upstox,
    corporate_actions_from,
    estimated_available,
    fundamental_rows,
    listings_from_instruments,
    period_end,
)
from services.ingest.upstox_ingest import ingest_upstox_fundamentals
from services.money import IST
from services.worker.prices_job import ClientFactory, run_prices
from tests.conftest import FIXTURES

Conn = psycopg.Connection[TupleRow]
UP = FIXTURES / "upstox"
NO_KITE = cast(ClientFactory, None)  # the Kite path is not used in these tests
CRORE = Decimal(10**9)  # paise


def doc(name: str) -> Any:
    return json.loads((UP / f"{name}.json").read_text())["data"]


# --- Parsing documented responses ----------------------------------------------------------


def test_candles_parse_and_sort_oldest_first() -> None:
    rows = doc("historical_candles_v3")["candles"]
    candles = candles_from_upstox(list(reversed(rows)))
    assert [c.trade_date for c in candles] == [date(2025, 1, 1), date(2025, 2, 1)]
    assert (candles[0].open_paise, candles[0].close_paise, candles[0].volume) == (
        5310,
        5205,
        235519861,
    )


def test_period_labels_and_estimated_dates() -> None:
    assert period_end("Mar 2026") == date(2026, 3, 31)
    assert period_end("Dec 2025") == date(2025, 12, 31)
    assert period_end("Feb 2024") == date(2024, 2, 29)
    assert estimated_available(date(2026, 3, 31), "results").date() == date(2026, 5, 30)
    assert estimated_available(date(2026, 6, 30), "results").date() == date(2026, 8, 14)
    assert estimated_available(date(2026, 6, 30), "shareholding").date() == date(2026, 7, 21)


def test_fundamentals_mapping_without_unadjusted_eps() -> None:
    f = UpstoxFundamentals(
        income_yearly=doc("income_statement_yearly"),
        balance_sheet=doc("balance_sheet"),
        cash_flow=doc("cash_flow"),
        share_holdings=doc("share_holdings"),
    )
    rows = fundamental_rows("INE002A01018", f)
    by = {(r.field, r.period_type, r.period_end): r for r in rows}
    assert all(r.estimated and r.available_from.date() > r.period_end for r in rows)

    fy25, fy23 = date(2025, 3, 31), date(2023, 3, 31)
    # Revenue is the "Revenue" line (operations), not "Total Revenue": 964693 crore.
    assert by[("revenue", "FY", fy25)].value == 964693 * CRORE
    # Current shares = FY25 PAT / FY25 basic EPS.
    shares = by[("shares_outstanding", "FY", fy25)].value
    pat = {p: by[("pat", "FY", p)].value for p in (fy23, fy25)}
    basic = next(
        Decimal(str(h["value"]))
        for item in doc("income_statement_yearly")["full_statement"]
        if item["particular"] == "EPS - Basic"
        for h in item["history"]
        if h["period"] == "Mar 2025"
    )
    assert shares == (pat[fy25] / 100 / basic).quantize(Decimal(1))
    # Raw EPS isn't bonus-adjusted (98.59 -> 51.47 after a 1:1 bonus), so none is stored.
    assert not [r for r in rows if r.field == "eps"]
    # Net worth = total assets - total liabilities: 1950121 - 940495 crore.
    assert by[("equity", "FY", fy25)].value == (1950121 - 940495) * CRORE
    assert ("cfo", "FY", fy25) in by and ("cash", "FY", fy25) in by
    promoters = by[("promoter_pct", "Q", date(2026, 3, 31))]
    assert promoters.value == Decimal("50.0") and promoters.unit == "percent"
    dii = [r for r in rows if r.field == "dii_pct"]
    assert dii, "DII = mutual funds + other DII"


def test_corporate_actions_dividend_bonus_and_skips() -> None:
    events = [
        *doc("corporate_actions"),
        {
            "name": "Bonus",
            "expiry_date": "28 Oct 2024",
            "amount": None,
            "ratio": "1:1",
            "event_details": [{"name": "Announcement date", "value": "05 Sep 2024"}],
        },
        {
            "name": "Split",
            "expiry_date": "01 Jan 2024",
            "amount": None,
            "ratio": "10:2",
            "event_details": [],
        },
    ]
    actions, skipped = corporate_actions_from("INE002A01018", events)
    div, bonus = actions
    assert (div.action_type, div.ex_date, div.cash_paise_per_share) == (
        "DIVIDEND",
        date(2025, 8, 14),
        550,
    )
    assert div.available_from == datetime(2025, 4, 25, tzinfo=IST)
    assert (bonus.shares_before, bonus.shares_after) == (1, 2)
    assert bonus.share_factor == Decimal(2)
    assert skipped == 1  # the split: its ratio format is undocumented


def _inst(
    seg: str, isin: str, sym: str, kind: str, token: str = "1", name: str = "X Ltd"
) -> dict[str, Any]:
    return {
        "segment": seg,
        "exchange": seg.split("_")[0],
        "isin": isin,
        "trading_symbol": sym,
        "instrument_type": kind,
        "exchange_token": token,
        "name": name,
        "instrument_key": f"{seg}|{isin}",
    }


def test_listings_from_instrument_files() -> None:
    nse = [
        _inst("NSE_EQ", "INE002A01018", "RELIANCE", "EQ", name="RELIANCE INDUSTRIES LTD"),
        _inst("NSE_EQ", "INE0KCM01010", "SMEONE", "SM"),
        _inst("NSE_EQ", "IN0020240019", "GSEC", "GS"),  # government bond
        _inst("NSE_INDEX", "", "Nifty 50", "INDEX"),
    ]
    bse = [
        _inst("BSE_EQ", "INE002A01018", "RELIANCE", "A", "500325", "Reliance Industries Limited"),
        _inst("BSE_EQ", "INE0QXT01018", "DKUAL", "MT", "544170"),
        _inst("BSE_EQ", "INE053F08270", "775IRFC33", "F", "974629"),  # bond: "08" security type
    ]
    suspended = [
        _inst("NSE_EQ", "INE111A01019", "OLDCO", "BE"),
        _inst("NSE_EQ", "INE999Z01013", "DEAD", "EQ"),
    ]
    out = listings_from_instruments(nse, bse, suspended, known_isins={"INE111A01019"})
    got = {(x.exchange, x.isin): x for x in out}
    assert set(got) == {
        ("NSE", "INE002A01018"),
        ("NSE", "INE0KCM01010"),
        ("BSE", "INE002A01018"),
        ("BSE", "INE0QXT01018"),
        ("NSE", "INE111A01019"),
    }
    assert got[("NSE", "INE0KCM01010")].is_sme and got[("BSE", "INE0QXT01018")].is_sme
    assert got[("BSE", "INE002A01018")].bse_code == "500325"
    assert got[("NSE", "INE111A01019")].status == "SUSPENDED"
    assert got[("NSE", "INE002A01018")].name == "Reliance Industries Limited"  # longer name wins


# --- HTTP client ------------------------------------------------------------------------------


class FakeResponse(io.BytesIO):
    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *a: object) -> None:
        self.close()


def _http_error(code: int, body: dict[str, Any]) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("u", code, "err", {}, io.BytesIO(json.dumps(body).encode()))  # type: ignore[arg-type]


def _client(responses: list[Any], seen: list[urllib.request.Request]) -> UpstoxClient:
    def opener(req: urllib.request.Request, timeout: float) -> Any:
        seen.append(req)
        r = responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return FakeResponse(json.dumps(r).encode())

    return UpstoxClient("tok", limiter=RateLimiter(1e6), opener=opener, sleep=lambda s: None)


def test_client_builds_documented_url_and_parses() -> None:
    seen: list[urllib.request.Request] = []
    client = _client([json.loads((UP / "historical_candles_v3.json").read_text())], seen)
    rows = client.daily_candles("NSE_EQ|INE848E01016", date(2025, 1, 1), date(2025, 1, 2))
    assert len(rows) == 2
    assert seen[0].full_url == (
        "https://api.upstox.com/v3/historical-candle/NSE_EQ%7CINE848E01016/days/1/2025-01-02/2025-01-01"
    )
    assert seen[0].get_header("Authorization") == "Bearer tok"


def test_client_retries_429_and_stops_on_401() -> None:
    seen: list[urllib.request.Request] = []
    ok = {"status": "success", "data": []}
    client = _client([_http_error(429, {}), ok], seen)
    assert client.fundamentals("INE002A01018", "corporate-actions") == []
    assert len(seen) == 2
    client = _client([_http_error(401, {})], [])
    with pytest.raises(UpstoxAuthError):
        client.fundamentals("INE002A01018", "corporate-actions")
    bad = {"status": "error", "errors": [{"errorCode": "UDAPI1206", "message": "Invalid ISIN"}]}
    client = _client([_http_error(400, bad)], [])
    with pytest.raises(UpstoxError, match="UDAPI1206"):
        client.fundamentals("BAD", "corporate-actions")
    with pytest.raises(UpstoxNotConfigured):
        UpstoxClient("  ")


# --- Jobs against the database ------------------------------------------------------------------


class FakeUpstox:
    """Serves the documented fixtures for any ISIN, and a flat candle series."""

    def __init__(self) -> None:
        self.requests = 0

    def daily_candles(self, key: str, start: date, end: date) -> list[list[Any]]:
        self.requests += 1
        days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
        return [
            [f"{d.isoformat()}T00:00:00+05:30", 100, 101, 99, 100, 1000, 0]
            for d in days
            if d.weekday() < 5
        ][-30:]

    def fundamentals(self, isin: str, endpoint: str, **params: str) -> Any:
        self.requests += 1
        name = {
            "income-statement": "income_statement_yearly",
            "balance-sheet": "balance_sheet",
            "cash-flow": "cash_flow",
            "share-holdings": "share_holdings",
            "corporate-actions": "corporate_actions",
            "company-profile": "company_profile",
        }[endpoint]
        return doc(name)


def _instrument_files(name: str) -> list[dict[str, Any]]:
    if name == "NSE":
        return [_inst("NSE_EQ", f"INE{i:04d}01A0{i % 10}", f"S{i}", "EQ") for i in range(1200)]
    if name == "BSE":
        return [_inst("BSE_EQ", "INE000101A01", "S1", "A", "500001")]
    return []


@pytest.mark.integration
def test_upstox_price_job_end_to_end(db: Conn) -> None:
    settings = Settings(_env_file=None, price_source="upstox", kite={"index_codes": ["NIFTY 500"]})
    now = datetime(2026, 11, 18, 13, 0, tzinfo=UTC)  # 18:30 IST

    def missing(s: Settings) -> UpstoxClient:
        raise UpstoxNotConfigured("no token")

    assert (
        run_prices(
            db,
            settings,
            now=now,
            client_factory=NO_KITE,
            upstox_factory=missing,
            instruments=_instrument_files,
        )
        == "not-configured"
    )
    assert db.execute("SELECT kind FROM alerts WHERE resolved_at IS NULL").fetchall() == [
        ("upstox_not_configured",)
    ]

    fake = FakeUpstox()
    out = run_prices(
        db,
        settings,
        now=now,
        client_factory=NO_KITE,
        upstox_factory=lambda s: cast(UpstoxClient, fake),
        instruments=_instrument_files,
    )
    assert out == "succeeded"
    assert db.execute("SELECT count(*) FROM securities WHERE status = 'ACTIVE'").fetchone() == (
        1200,
    )
    n = db.execute("SELECT count(DISTINCT isin), min(source) FROM daily_prices").fetchone()
    assert n == (1200, "upstox")
    idx = db.execute("SELECT count(*) FROM index_prices WHERE index_code = 'NIFTY 500'").fetchone()
    assert idx is not None and idx[0] > 0
    assert db.execute("SELECT kind FROM alerts WHERE resolved_at IS NULL").fetchall() == []


@pytest.mark.integration
def test_too_small_instrument_file_is_refused(db: Conn) -> None:
    settings = Settings(_env_file=None, price_source="upstox")
    now = datetime(2026, 11, 18, 13, 0, tzinfo=UTC)
    with pytest.raises(UpstoxError, match="refusing a snapshot"):
        run_prices(
            db,
            settings,
            now=now,
            client_factory=NO_KITE,
            upstox_factory=lambda s: cast(UpstoxClient, FakeUpstox()),
            instruments=lambda n: [],
        )


@pytest.mark.integration
def test_upstox_fundamentals_job(db: Conn) -> None:
    db.execute(
        "INSERT INTO securities (isin, name, nse_symbol, status, first_seen, last_seen) "
        "VALUES ('INE002A01018', 'Reliance', 'RELIANCE', 'ACTIVE', '2026-11-01', '2026-11-01')"
    )
    res = ingest_upstox_fundamentals(db, cast(UpstoxClient, FakeUpstox()), ["INE002A01018"])
    assert res.failures == {} and res.rows > 20 and res.actions == 1 and res.classified == 1
    row = db.execute("SELECT industry, financial_type FROM securities").fetchone()
    assert row == ("Refineries", "NONE")
    est = db.execute(
        "SELECT bool_and(available_from_estimated), count(*) FROM fundamentals"
    ).fetchone()
    assert est is not None and est[0] is True and est[1] == res.rows
