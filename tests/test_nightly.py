"""The nightly pipeline and the on-demand queue (Phase 6), on the fake API and batches.

Done when: a nightly run on 70 stocks finishes inside the budget cap, every verdict has a
complete audit row, and a run without a valid Kite token is skipped with an alert.
"""

from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from psycopg.rows import TupleRow

from services.alerts import UPSTOX_TOKEN_REJECTED, open_alerts, raise_alert
from services.config import Settings
from services.council.audit import export, list_runs, missing_parts, run_audit
from services.council.orchestrator import run_full
from services.db import connect
from services.factors.compute import run_screen
from services.worker import nightly
from services.worker import queue as q
from services.worker.nightly import Hooks, Pick, council_list, next_deadline, run_nightly
from services.worker.runs import record_run
from tests.fake_claude import StatelessAPI
from tests.synthetic import AS_OF, seed_market

Conn = psycopg.Connection[TupleRow]
NOW = datetime(2026, 11, 18, 17, 45, tzinfo=UTC)  # 23:15 IST on AS_OF
FAST = {"gather_s": 0.05, "max_gather_s": 0.5, "poll_s": 0.05}


def settings(**over: Any) -> Settings:
    base: dict[str, Any] = {
        "price_source": "upstox",
        "upstox_analytics_token": "test-token",
        "budget": {"per_run_usd": 5, "per_day_usd": 60, "per_month_usd": 300},
    }
    nightly_over = FAST | over.pop("nightly", {})
    return Settings(_env_file=None, nightly=nightly_over, **(base | over))


def hooks(schema_url: str, *, prices_ok: bool = True) -> Hooks:
    def prices(conn: Conn, at: datetime) -> str:
        if prices_ok:
            record_run(conn, "prices", "succeeded", "{}", at=at)
            return "succeeded"
        return "failed"

    def screen(conn: Conn, as_of: date) -> str:
        return "screen already run by the fixture"

    def connect_run() -> Conn:
        c = connect(schema_url)
        c.autocommit = True
        return c

    return Hooks(prices=prices, news=lambda conn, at: None, screen=screen, connect_run=connect_run)


@pytest.fixture
def market(db: Conn) -> list[str]:
    isins = seed_market(db, per_industry=3)
    run_screen(db, AS_OF)
    return isins


def go(
    db: Conn,
    schema_url: str,
    s: Settings,
    api: StatelessAPI | None = None,
    *,
    now: Callable[[], datetime] = lambda: NOW,
    **kw: Any,
) -> nightly.NightlyResult:
    prices_ok = kw.pop("prices_ok", True)
    return run_nightly(db, s, now=now, hooks=hooks(schema_url, prices_ok=prices_ok), api=api, **kw)


def alert_kinds(db: Conn) -> set[str]:
    return {a.kind for a in open_alerts(db)}


# --- Done when -----------------------------------------------------------------------------------


@pytest.mark.integration
def test_nightly_on_70_stocks_stays_inside_the_cap_with_complete_audits(
    db: Conn, schema_url: str
) -> None:
    isins = seed_market(db, per_industry=18)  # 72 stocks
    run_screen(db, AS_OF)
    for isin in isins:
        db.execute("INSERT INTO watchlist (isin) VALUES (%s)", (isin,))
    s = settings(nightly={"max_stocks": 70, "top_n": 0, "parallel_stocks": 40})
    api = StatelessAPI()
    result = go(db, schema_url, s, api)

    assert result.status == "succeeded", result.steps
    assert [x["step"] for x in result.steps] == [
        "token",
        "ingest",
        "screen",
        "council list",
        "admission",
        "council",
    ]
    assert len(result.stocks) == 70 and {x.status for x in result.stocks} == {"done"}
    verdicts = db.execute("SELECT run_id FROM council_verdicts").fetchall()
    assert len(verdicts) == 70
    for (run_id,) in verdicts:
        assert missing_parts(db, run_id) == [], run_id
    spent = db.execute("SELECT sum(cost_usd) FROM llm_usage").fetchone()
    assert spent is not None and Decimal(0) < spent[0] <= Decimal(60)
    row = db.execute("SELECT status, cost_usd, deadline_hit FROM nightly_runs").fetchone()
    assert row == ("succeeded", spent[0], False)
    assert db.execute("SELECT count(*) FROM llm_holds").fetchone() == (0,)
    batched = db.execute("SELECT bool_and(batch) FROM council_runs").fetchone()
    assert batched == (True,)
    # One stream of batches for all 70 stocks: far fewer batches than calls.
    calls = db.execute("SELECT count(*) FROM council_calls").fetchone()
    assert calls is not None and len(api.batches.created) * 20 < calls[0]
    assert db.execute(
        "SELECT count(*) FROM council_requests WHERE source = 'nightly' AND status = 'done'"
    ).fetchone() == (70,)


@pytest.mark.integration
def test_no_valid_kite_token_skips_the_run_with_an_alert(db: Conn, schema_url: str) -> None:
    api = StatelessAPI()
    result = go(db, schema_url, settings(price_source="kite"), api)
    assert result.status == "skipped" and result.detail == "Kite was not connected at 23:15 IST"
    assert result.steps[0]["step"] == "token" and result.steps[0]["status"] == "failed"
    alerts = {a.kind: a.message for a in open_alerts(db)}
    assert alerts[nightly.NIGHTLY_SKIPPED] == (
        "Nightly run for 18-Nov-2026 skipped: Kite was not connected at 23:15 IST."
    )
    assert api.requests == [] and api.batches.created == []
    assert db.execute("SELECT count(*) FROM council_runs").fetchone() == (0,)
    assert db.execute("SELECT status FROM nightly_runs").fetchone() == ("skipped",)


@pytest.mark.integration
def test_kite_session_lets_the_run_through(db: Conn, schema_url: str, market: list[str]) -> None:
    db.execute(
        "INSERT INTO broker_sessions (broker, access_token, login_time, expires_at) "
        "VALUES ('kite', 'tok', %s, %s)",
        (NOW - timedelta(hours=10), NOW + timedelta(hours=7)),
    )
    result = go(db, schema_url, settings(price_source="kite"), None)
    assert result.steps[0] == {
        "step": "token",
        "status": "ok",
        "detail": "Kite session valid",
        "at": NOW.isoformat(),
    }


@pytest.mark.integration
def test_rejected_upstox_token_or_failed_prices_skip(db: Conn, schema_url: str) -> None:
    raise_alert(db, UPSTOX_TOKEN_REJECTED, "rejected")
    assert go(db, schema_url, settings()).detail == "Upstox rejected the Analytics Token"
    db.execute("UPDATE alerts SET resolved_at = now()")
    out = go(db, schema_url, settings(), prices_ok=False)
    assert out.status == "skipped" and out.detail is not None
    assert "price update did not succeed" in out.detail
    assert nightly.NIGHTLY_SKIPPED in alert_kinds(db)


@pytest.mark.integration
def test_turned_off_in_settings_skips_quietly(db: Conn, schema_url: str) -> None:
    db.execute("UPDATE app_settings SET nightly_enabled = false")
    out = go(db, schema_url, settings())
    assert out.status == "skipped" and alert_kinds(db) == set()


# --- Council step guards --------------------------------------------------------------------------


@pytest.mark.integration
def test_kill_switch_or_missing_key_skips_the_council(
    db: Conn, schema_url: str, market: list[str]
) -> None:
    db.execute("INSERT INTO watchlist (isin) VALUES (%s)", (market[0],))
    db.execute("UPDATE app_settings SET kill_switch = true")
    api = StatelessAPI()
    out = go(db, schema_url, settings(), api)
    assert out.status == "skipped" and out.steps[-1]["detail"] == "the kill switch is on"
    assert api.requests == []
    db.execute("UPDATE app_settings SET kill_switch = false")
    out = go(db, schema_url, settings(), None)
    assert out.detail == "no API key" and nightly.COUNCIL_NOT_CONFIGURED in alert_kinds(db)


@pytest.mark.integration
def test_admission_defers_what_the_cap_cant_cover(
    db: Conn, schema_url: str, market: list[str]
) -> None:
    """$4 a day at an estimated $0.60 a stock admits 6 ($3.60 of room after the 10%
    margin); the rest are deferred, recorded and alerted, and spend stays under $4."""
    for isin in market[:9]:
        db.execute("INSERT INTO watchlist (isin) VALUES (%s)", (isin,))
    s = settings(
        budget={"per_run_usd": 2, "per_day_usd": 4, "per_month_usd": 300},
        nightly={"top_n": 0},
    )
    out = go(db, schema_url, s, StatelessAPI())
    assert out.admission is not None
    assert (len(out.admission.admitted), len(out.admission.deferred)) == (6, 3)
    assert out.status == "partial"
    assert {x.status for x in out.stocks} == {"done"}
    deferred = db.execute("SELECT jsonb_array_length(deferred) FROM nightly_runs").fetchone()
    assert deferred == (3,)
    assert nightly.COST_CAP_HIT in alert_kinds(db)
    spent = db.execute("SELECT sum(cost_usd) FROM llm_usage").fetchone()
    assert spent is not None and spent[0] <= 4


@pytest.mark.integration
def test_measured_cost_replaces_the_estimate(db: Conn, schema_url: str, market: list[str]) -> None:
    for isin in market[:3]:
        db.execute("INSERT INTO watchlist (isin) VALUES (%s)", (isin,))
    s = settings(nightly={"top_n": 0, "measured_min_runs": 3})
    go(db, schema_url, s, StatelessAPI())
    per_stock, measured = nightly.expected_cost(db, s)
    assert measured and Decimal(0) < per_stock < Decimal("0.6")


@pytest.mark.integration
def test_dry_run_lists_and_admits_without_calls(
    db: Conn, schema_url: str, market: list[str]
) -> None:
    api = StatelessAPI()
    out = go(db, schema_url, settings(nightly={"top_n": 5}), api, dry_run=True)
    assert out.status == "skipped" and out.detail == "dry run"
    assert api.requests == [] and out.admission is not None
    assert len(out.admission.admitted) == 5


# --- The list ------------------------------------------------------------------------------------


@pytest.mark.integration
def test_council_list_order_and_exclusions(db: Conn, market: list[str]) -> None:
    s = settings(nightly={"top_n": 4})
    watch, event, done = market[-1], market[-2], market[-3]
    db.execute("INSERT INTO watchlist (isin) VALUES (%s)", (watch,))
    for isin, title, hours in (
        (event, "Outcome of Board Meeting", 3),
        (market[-4], "Change in registered office", 2),  # not material
        (market[-5], "Financial Results Q2", 40),  # outside the lookback
    ):
        db.execute(
            "INSERT INTO filings (isin, filed_at, category, title, url, source) "
            "VALUES (%s, %s, 'Corporate', %s, %s, 'test')",
            (isin, NOW - timedelta(hours=hours), title, f"https://example.com/{isin}"),
        )
    top = nightly.top_of_screen(db, s, AS_OF)
    assert [r for _, r in top] == [1, 2, 3, 4]
    picks = council_list(db, s, as_of=AS_OF, now=NOW)
    assert picks[:2] == [Pick(watch, "watchlist"), Pick(event, "event: Outcome of Board Meeting")]
    assert [p.reason for p in picks[2:]] == [f"top {r}" for r, _ in enumerate(top, 1)][
        : len(picks) - 2
    ]
    assert market[-4] not in {p.isin for p in picks}
    # A stock with a verdict for today drops off.
    db.execute("INSERT INTO watchlist (isin) VALUES (%s)", (done,))
    run_full(db, StatelessAPI(), s, done, AS_OF, now=lambda: NOW)
    assert done not in {p.isin for p in council_list(db, s, as_of=AS_OF, now=NOW)}


def test_next_deadline_is_the_coming_0600_ist() -> None:
    six = time(6, 0)
    at_2315 = datetime(2026, 11, 18, 17, 45, tzinfo=UTC)
    assert next_deadline(at_2315, six) == datetime(2026, 11, 19, 0, 30, tzinfo=UTC)
    at_0300 = datetime(2026, 11, 18, 21, 30, tzinfo=UTC)  # 03:00 IST on the 19th
    assert next_deadline(at_0300, six) == datetime(2026, 11, 19, 0, 30, tzinfo=UTC)


# --- The queue -----------------------------------------------------------------------------------


@pytest.mark.integration
def test_queue_runs_on_demand_requests_on_the_standard_api(
    db: Conn, schema_url: str, market: list[str]
) -> None:
    rid = q.enqueue(db, market[1], source="ui", reason="re-run")
    with pytest.raises(q.AlreadyQueued):
        q.enqueue(db, market[1], source="ui")
    with pytest.raises(q.UnknownStock):
        q.enqueue(db, "INE999Z99999", source="ui")
    api = StatelessAPI()
    s = settings()
    connect_run = hooks(schema_url).connect_run
    assert q.run_queue(db, s, now=lambda: NOW, api=None, connect_run=connect_run) == []
    assert nightly.COUNCIL_NOT_CONFIGURED in alert_kinds(db)
    db.execute("UPDATE app_settings SET kill_switch = true")
    assert q.run_queue(db, s, now=lambda: NOW, api=api, connect_run=connect_run) == []
    db.execute("UPDATE app_settings SET kill_switch = false")
    done = q.run_queue(db, s, now=lambda: NOW, api=api, connect_run=connect_run)
    assert [(r.request_id, r.status) for r in done] == [(rid, "done")]
    assert api.batches.created == [] and api.requests
    row = db.execute(
        "SELECT r.status, c.batch FROM council_requests r JOIN council_runs c ON c.id = r.run_id"
    ).fetchone()
    assert row == ("done", False)
    q.enqueue(db, market[1], source="ui")  # allowed again once the first is done


@pytest.mark.integration
def test_recover_stale_marks_dead_work_failed(db: Conn, market: list[str]) -> None:
    rid = q.enqueue(db, market[0], source="cli")
    q.claim(db, now=NOW - timedelta(hours=4))
    db.execute(
        "INSERT INTO nightly_runs (ist_date, started_at, status) VALUES (%s, %s, 'running')",
        (AS_OF, NOW - timedelta(hours=13)),
    )
    assert q.recover_stale(db, now=NOW) == (1, 1)
    assert db.execute("SELECT status FROM council_requests WHERE id = %s", (rid,)).fetchone() == (
        "failed",
    )


# --- Audit views ---------------------------------------------------------------------------------


@pytest.mark.integration
def test_audit_views_cover_a_run(db: Conn, market: list[str]) -> None:
    run = run_full(db, StatelessAPI(), settings(), market[1], AS_OF, now=lambda: NOW)
    audit = run_audit(db, run.run_id)
    assert audit is not None and audit.missing == []
    assert audit.outcome == "completed" and audit.action == run.verdict.action
    assert audit.models_served == ["claude-haiku-5-5", "claude-sonnet-5-5"]
    assert "deep_reasoner r1" in audit.prompts and audit.labels > 0 and audit.calc_calls == 2
    assert [r.run_id for r in list_runs(db)] == [run.run_id]
    dump = export(db, run.run_id)
    assert dump is not None and dump["pack"]["sha256"] == run.pack.sha256
    assert len(dump["calls"]) == audit.calls and dump["outcome"]["status"] == "completed"
    assert run_audit(db, 999_999) is None and export(db, 999_999) is None


@pytest.mark.integration
def test_a_request_that_cannot_start_is_failed_not_stuck(
    db: Conn, schema_url: str, market: list[str]
) -> None:
    """If the run's connection fails right after the claim, the request is marked failed
    at once; left 'running', the one-open-request rule would refuse every re-run."""
    rid = q.enqueue(db, market[1], source="ui")

    def no_connection() -> Conn:
        raise psycopg.OperationalError("database restarting")

    [res] = q.run_queue(
        db, settings(), now=lambda: NOW, api=StatelessAPI(), connect_run=no_connection
    )
    assert (res.request_id, res.status) == (rid, "failed")
    row = db.execute("SELECT status, detail FROM council_requests WHERE id = %s", (rid,)).fetchone()
    assert row is not None and row[0] == "failed" and "could not start" in row[1]
    assert q.enqueue(db, market[1], source="ui") > rid  # re-runs are accepted again


@pytest.mark.integration
def test_stale_on_demand_requests_clear_every_tick(db: Conn, market: list[str]) -> None:
    """On-demand requests 'running' for over 2 hours are cleared by the queue job itself,
    not only at a worker restart. Nightly requests are left alone: they run until 06:00."""
    ui = q.enqueue(db, market[0], source="ui")
    q.claim(db, now=NOW - timedelta(hours=2, minutes=5))
    db.execute(
        "INSERT INTO council_requests (isin, source, status, started_at) "
        "VALUES (%s, 'nightly', 'running', %s)",
        (market[1], NOW - timedelta(hours=5)),
    )
    fresh = q.enqueue(db, market[2], source="cli")
    q.claim(db, now=NOW - timedelta(minutes=30))
    assert q.run_queue(db, settings(), now=lambda: NOW, api=None, connect_run=lambda: db) == []
    status: dict[int, str] = dict(db.execute("SELECT id, status FROM council_requests").fetchall())
    assert status[ui] == "failed" and status[fresh] == "running"
    assert sorted(status.values()) == ["failed", "running", "running"]
