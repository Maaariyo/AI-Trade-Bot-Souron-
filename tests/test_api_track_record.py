"""The Phase 7 API: /track-record, its observations, /backtest and the card's analog."""

from collections.abc import Iterator
from datetime import UTC, date, datetime, time
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import TupleRow

from services.api import track_record as tr_api
from services.api.main import app
from services.backtest.factor import run_backtest
from services.backtest.forward import run_track_record
from services.config import Settings, get_settings
from services.council.schemas import DISCLAIMER
from services.db import connect
from services.factors.compute import run_screen
from services.money import IST
from tests.synthetic import AS_OF, seed_market
from tests.test_backtest_forward import DECISIONS, seed_verdict

LOCAL = "http://localhost"  # the API answers only to local host names

Conn = psycopg.Connection[TupleRow]
NOW = datetime(2026, 11, 21, 2, 0, tzinfo=UTC)
SETTINGS = Settings(_env_file=None, track_record={"min_names": 4})


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, schema_url: str, db: Conn) -> Iterator[TestClient]:
    monkeypatch.setattr(tr_api, "connect", lambda url=None, **kw: connect(schema_url, **kw))
    app.dependency_overrides[get_settings] = lambda: SETTINGS
    yield TestClient(app, base_url=LOCAL)
    app.dependency_overrides.clear()


def test_empty_track_record_and_backtest(client: TestClient, db: Conn) -> None:
    body = client.get("/track-record").json()
    assert body["run"] is None and body["report"] is None and body["last_failure"] is None
    assert body["disclaimer"] == DISCLAIMER
    page = client.get("/track-record/observations").json()
    assert page == {
        "run_id": None,
        "total": 0,
        "items": [],
        "eval_dates": [],
        "disclaimer": DISCLAIMER,
    }
    assert client.get("/backtest").json()["run"] is None
    assert client.get("/backtest/analog/INE000X01010").status_code == 404


def test_a_failed_refresh_is_shown(client: TestClient, db: Conn) -> None:
    with pytest.raises(ValueError):
        run_track_record(db, SETTINGS, now=NOW)
    with pytest.raises(ValueError):
        run_backtest(db, SETTINGS, now=NOW)
    fail = client.get("/track-record").json()["last_failure"]
    assert fail["status"] == "failed" and "TRI" in fail["error"]
    assert "TRI" in client.get("/backtest").json()["last_failure"]["error"]


def test_track_record_observations_backtest_and_analog(client: TestClient, db: Conn) -> None:
    isins = seed_market(db, per_industry=6)
    db.execute(
        "INSERT INTO benchmark_values (code, trade_date, value, is_approximate, method, source) "
        "SELECT 'NIFTY500_TRI', trade_date, close * 1.5, false, 'licensed', 'synthetic' "
        "FROM index_prices WHERE index_code = 'NIFTY 500'"
    )
    for d in DECISIONS:
        run_screen(db, d)
    run_screen(db, AS_OF)
    for d in DECISIONS:
        for i, isin in enumerate(isins[:8]):
            at = datetime.combine(d, time(23, 30), tzinfo=IST)
            seed_verdict(db, isin, d, at, 60.0 - 15 * i)
    run_track_record(db, SETTINGS, now=NOW)
    run_backtest(db, SETTINGS, now=NOW, months=6)

    body = client.get("/track-record").json()
    assert body["run"]["status"] == "done" and body["as_of"] == AS_OF.isoformat()
    assert body["report"]["date_count"]["bar"] == 24
    assert body["params"]["min_names"] == 4
    assert body["last_failure"] is None

    page = client.get("/track-record/observations", params={"limit": 5}).json()
    assert page["total"] == 32 and len(page["items"]) == 5
    assert page["eval_dates"][0] == "2026-11-02"
    first: dict[str, Any] = page["items"][0]
    assert first["eval_date"] == "2026-11-02" and first["name"].startswith("Synthetic")
    assert first["excess_1m"] is None  # November has not finished
    buys = client.get(
        "/track-record/observations", params={"action": "BUY", "eval_date": "2026-09-01"}
    ).json()
    assert buys["total"] == 2 and {r["action"] for r in buys["items"]} == {"BUY"}
    assert client.get("/track-record/observations", params={"limit": 500}).status_code == 422

    bt = client.get("/backtest").json()
    assert bt["run"]["status"] == "done" and bt["dates"] == 6
    assert bt["survivorship_bias"] is True and bt["summary"]["rolling"]["months"] == 12

    analog = client.get(f"/backtest/analog/{isins[0].lower()}", params={"as_of": "2026-11-18"})
    assert analog.status_code == 200
    assert analog.json()["status"] in ("ok", "not_ranked")
    assert client.get(f"/backtest/analog/{isins[0]}").json()["status"] in ("ok", "not_ranked")
    assert date.fromisoformat(page["eval_dates"][-1]) == date(2026, 8, 3)
