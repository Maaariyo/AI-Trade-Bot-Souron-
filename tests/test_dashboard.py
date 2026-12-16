"""The dashboard panels and the verdict alerts (SPEC section 8)."""

import hashlib
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from itertools import count

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import TupleRow
from psycopg.types.json import Jsonb

from services.alerts import open_alerts
from services.api import dashboard as dashboard_api
from services.api.main import app
from services.config import Settings, get_settings
from services.council.schemas import DISCLAIMER
from services.dashboard import (
    NO_CONSENSUS,
    RATING_FLIP,
    _months_back,
    index_panels,
    is_flip,
    sector_codes,
    todays_verdicts,
    verdict_alerts,
    watchlist_changes,
)
from services.db import connect
from services.worker import nightly
from tests.synthetic import isin_for

LOCAL = "http://localhost"  # the API answers only to local host names

Conn = psycopg.Connection[TupleRow]
D1, D2 = date(2026, 11, 17), date(2026, 11, 18)
_n = count(1)


def _security(conn: Conn, i: int) -> str:
    isin = isin_for(i)
    conn.execute(
        "INSERT INTO securities (isin, name, nse_symbol, status, first_seen, last_seen) "
        "VALUES (%s, %s, %s, 'ACTIVE', %s, %s) ON CONFLICT DO NOTHING",
        (isin, f"Stock {i} Ltd", f"STK{i}", D1, D1),
    )
    return isin


def _verdict(
    conn: Conn, isin: str, as_of: date, action: str, c: float | None, minute: int = 0
) -> int:
    """A verdict row with the minimum audit rows its foreign keys need."""
    n = next(_n)
    sha = hashlib.sha256(f"{isin}{as_of}{n}".encode()).hexdigest()
    at = datetime(as_of.year, as_of.month, as_of.day, 18, minute, tzinfo=UTC)
    conn.execute(
        "INSERT INTO council_packs (sha256, isin, as_of, pack, token_estimate) "
        "VALUES (%s, %s, %s, '{}', 1)",
        (sha, isin, as_of),
    )
    row = conn.execute(
        "INSERT INTO council_runs (isin, as_of, pack_sha256, setup, agents, batch, started_at) "
        "VALUES (%s, %s, %s, 'standard', '{}', true, %s) RETURNING id",
        (isin, as_of, sha, at),
    ).fetchone()
    assert row is not None
    conn.execute(
        """
        INSERT INTO council_verdicts (run_id, isin, as_of, action, conviction, consensus,
            confidence, allocation_pct, analysts_counted, weights, weights_used, inputs,
            advocates, rounds, mode, chair_status, cost_usd, at)
        VALUES (%s, %s, %s, %s, %s, 0.8, 0.5, 0, 5, %s, %s, '{}', '{}', 2, 'personal',
            'VALID', 0.4, %s)
        """,
        (row[0], isin, as_of, action, c, Jsonb({}), Jsonb({}), at),
    )
    return int(row[0])


def test_months_back_clamps_to_month_end() -> None:
    assert _months_back(date(2026, 3, 31), 1) == date(2026, 2, 28)
    assert _months_back(date(2024, 3, 30), 1) == date(2024, 2, 29)
    assert _months_back(date(2026, 1, 15), 1) == date(2025, 12, 15)
    assert _months_back(date(2026, 11, 18), 12) == date(2025, 11, 18)


def test_flips_are_bullish_against_bearish_only() -> None:
    assert is_flip("BUY", "REDUCE") and is_flip("AVOID", "ACCUMULATE")
    assert not is_flip("BUY", "HOLD") and not is_flip("HOLD", "AVOID")
    assert not is_flip("NO CONSENSUS", "BUY") and not is_flip(None, "BUY")
    assert sector_codes(["NIFTY 50", "NIFTY IT", "NIFTY 500", "NIFTY BANK"]) == [
        "NIFTY IT",
        "NIFTY BANK",
    ]


def test_index_panels(db: Conn) -> None:
    rows = [
        (date(2025, 11, 14), 100.0),  # on or before 18-Nov-2025: the 1Y base
        (date(2025, 11, 19), 999.0),  # after it: ignored for 1Y
        (date(2026, 10, 16), 110.0),  # on or before 18-Oct-2026 (a Sunday): the 1M base
        (date(2026, 11, 17), 118.0),
        (D2, 120.0),
    ]
    for d, c in rows:
        db.execute(
            "INSERT INTO index_prices (index_code, trade_date, open, high, low, close, source) "
            "VALUES ('NIFTY 50', %s, %s, %s, %s, %s, 't')",
            (d, c, c, c, c),
        )
    nifty, empty = index_panels(db, ["NIFTY 50", "NIFTY 500"])
    assert (nifty.as_of, nifty.close) == (D2, 120.0)
    assert nifty.change_1d == pytest.approx(120 / 118 - 1)
    assert nifty.change_1m == pytest.approx(120 / 110 - 1)
    assert nifty.change_1y == pytest.approx(0.2)
    assert empty.as_of is None and empty.close is None and empty.change_1d is None


def test_todays_verdicts_latest_night_by_conviction(db: Conn) -> None:
    a, b, c, d = (_security(db, i) for i in range(1, 5))
    db.execute("INSERT INTO watchlist (isin) VALUES (%s)", (b,))
    assert todays_verdicts(db) == (None, [])
    _verdict(db, a, D1, "BUY", 70)  # yesterday: not shown
    _verdict(db, a, D2, "HOLD", 5)
    _verdict(db, b, D2, "ACCUMULATE", 30, minute=1)
    _verdict(db, b, D2, "BUY", 45, minute=5)  # re-run later the same day: this one counts
    _verdict(db, c, D2, "INSUFFICIENT EVIDENCE", None)
    _verdict(db, d, D2, "AVOID", -60)
    as_of, rows = todays_verdicts(db)
    assert as_of == D2
    assert [(r["isin"], r["action"]) for r in rows] == [
        (b, "BUY"),
        (a, "HOLD"),
        (d, "AVOID"),
        (c, "INSUFFICIENT EVIDENCE"),
    ]
    assert rows[0]["watched"] is True and rows[1]["watched"] is False
    assert len(todays_verdicts(db, limit=2)[1]) == 2


def test_watchlist_changes(db: Conn) -> None:
    flip, same, once, never = (_security(db, i) for i in range(1, 5))
    for isin in (flip, same, once, never):
        db.execute("INSERT INTO watchlist (isin) VALUES (%s)", (isin,))
    _verdict(db, flip, D1, "BUY", 50)
    _verdict(db, flip, D2, "REDUCE", -20)
    _verdict(db, same, D1, "HOLD", 2)
    _verdict(db, same, D2, "HOLD", 9)
    _verdict(db, once, D2, "ACCUMULATE", 20)
    rows = {r["isin"]: r for r in watchlist_changes(db)}
    assert rows[flip]["changed"] and rows[flip]["flip"]
    assert rows[flip]["previous_action"] == "BUY" and rows[flip]["conviction_change"] == -70
    assert not rows[same]["changed"] and rows[same]["conviction_change"] == 7
    assert rows[once]["previous_action"] is None and not rows[once]["changed"]
    assert rows[never]["action"] is None and rows[never]["conviction_change"] is None


def test_verdict_alerts_raise_and_resolve(db: Conn) -> None:
    isins = [_security(db, i) for i in range(1, 12)]
    _verdict(db, isins[0], D1, "BUY", 50)
    _verdict(db, isins[0], D2, "AVOID", -55)  # a flip
    _verdict(db, isins[1], D1, "HOLD", 0)
    _verdict(db, isins[1], D2, "BUY", 45)  # a change, not a flip
    for i in isins[2:]:
        _verdict(db, i, D2, "NO CONSENSUS", 10)
    assert verdict_alerts(db, D2) == (1, 9)
    alerts = {a.kind: a.message for a in open_alerts(db)}
    assert alerts[RATING_FLIP] == "1 rating flip on 18-Nov-2026: STK1 BUY → AVOID."
    assert alerts[NO_CONSENSUS].startswith("9 NO CONSENSUS verdicts on 18-Nov-2026: STK3, STK4")
    assert "and 1 more. Research further" in alerts[NO_CONSENSUS]
    # The next night has no flip and no NO CONSENSUS: both alerts close.
    nxt = D2 + timedelta(days=1)
    _verdict(db, isins[0], nxt, "AVOID", -50)
    assert verdict_alerts(db, nxt) == (0, 0)
    assert {a.kind for a in open_alerts(db)} == set()


def test_nightly_never_fails_on_verdict_alerts(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(conn: object, as_of: date) -> None:
        raise psycopg.OperationalError("gone")

    monkeypatch.setattr(nightly, "verdict_alerts", boom)
    nightly._verdict_alerts(None, D2)  # type: ignore[arg-type]  # logged, not raised


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, schema_url: str, db: Conn) -> Iterator[TestClient]:
    monkeypatch.setattr(dashboard_api, "connect", lambda url=None, **kw: connect(schema_url, **kw))
    app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None)
    yield TestClient(app, base_url=LOCAL)
    app.dependency_overrides.clear()


def test_dashboard_api(client: TestClient, db: Conn) -> None:
    for code, closes in (("NIFTY IT", (100.0, 102.0)), ("NIFTY BANK", (100.0, 97.0))):
        for d, c in zip((D1, D2), closes, strict=True):
            db.execute(
                "INSERT INTO index_prices (index_code, trade_date, open, high, low, close, "
                "source) VALUES (%s, %s, %s, %s, %s, %s, 't')",
                (code, d, c, c, c, c),
            )
    isin = _security(db, 1)
    db.execute("INSERT INTO watchlist (isin) VALUES (%s)", (isin,))
    _verdict(db, isin, D2, "BUY", 44)
    body = client.get("/dashboard").json()
    assert [i["code"] for i in body["indices"]] == ["NIFTY 50", "NIFTY 500"]
    assert body["indices"][0]["close"] is None  # no prices loaded for it
    sectors = [s["code"] for s in body["sectors"]]
    assert sectors[:2] == ["NIFTY IT", "NIFTY BANK"]  # best day first, empty ones last
    assert len(sectors) == 12
    assert body["verdicts_as_of"] == D2.isoformat()
    assert body["verdicts"][0]["action"] == "BUY" and body["watchlist"][0]["isin"] == isin
    assert body["disclaimer"] == DISCLAIMER
