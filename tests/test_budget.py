"""Budget caps (CLAUDE.md rule 7), Phase 6: /settings overrides, the database kill switch,
and holds that make concurrent runs see each other's in-flight spend."""

import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from psycopg.rows import TupleRow

from services.config import Settings
from services.db import connect
from services.llm.costs import (
    BudgetExceeded,
    Usage,
    check_budget,
    cost_usd,
    effective_caps,
    priced_model,
    record_unconfirmed,
    record_usage,
    release,
    reserve,
    reserved_usd,
)

Conn = psycopg.Connection[TupleRow]
NOW = datetime(2026, 12, 15, 12, tzinfo=UTC)
HOUR = timedelta(hours=1)


def settings(**over: Any) -> Settings:
    return Settings(_env_file=None, **over)


def test_one_hour_cache_writes_cost_twice_the_input_price() -> None:
    s = settings()
    sonnet = "claude-sonnet-5-5"  # $2 per million input
    five_min = cost_usd(s, sonnet, Usage(cache_write_tokens=1_000_000), batch=False)
    one_hour = cost_usd(
        s, sonnet, Usage(cache_write_tokens=1_000_000, cache_write_1h_tokens=1_000_000), batch=False
    )
    mixed = cost_usd(
        s, sonnet, Usage(cache_write_tokens=1_000_000, cache_write_1h_tokens=400_000), batch=True
    )
    assert (five_min, one_hour) == (Decimal("2.5"), Decimal("4"))
    assert mixed == (Decimal("0.6") * Decimal("2.5") + Decimal("0.4") * 4) / 2


@pytest.mark.integration
def test_settings_can_lower_caps_but_never_raise_them(db: Conn) -> None:
    s = settings(budget={"per_run_usd": 50, "per_day_usd": 25, "per_month_usd": 300})
    caps = effective_caps(db, s)
    assert (caps.per_run_usd, caps.per_day_usd, caps.per_month_usd) == tuple(
        map(Decimal, (50, 25, 300))
    )
    db.execute("UPDATE app_settings SET per_day_usd = 10, per_month_usd = 900, per_run_usd = 80")
    caps = effective_caps(db, s)
    assert (caps.per_run_usd, caps.per_day_usd, caps.per_month_usd) == tuple(
        map(Decimal, (50, 10, 300))
    )
    with pytest.raises(BudgetExceeded, match=r"daily cap \$10"):
        check_budget(db, s, Decimal("10.01"), now=NOW)
    db.execute("UPDATE app_settings SET per_run_usd = 2")
    with pytest.raises(BudgetExceeded, match=r"per-run cap \$2"):
        check_budget(db, s, Decimal("2.01"), now=NOW)


@pytest.mark.integration
def test_kill_switch_from_settings_or_env(db: Conn) -> None:
    check_budget(db, settings(), Decimal(0), now=NOW)
    with pytest.raises(BudgetExceeded, match=r"kill switch is on \(.env\)"):
        check_budget(db, settings(kill_switch=True), Decimal(0), now=NOW)
    db.execute("UPDATE app_settings SET kill_switch = true")
    with pytest.raises(BudgetExceeded, match=r"kill switch is on \(Settings\)"):
        check_budget(db, settings(), Decimal(0), now=NOW)
    caps = effective_caps(db, settings())
    assert (caps.kill_switch, caps.db_kill_switch, caps.env_kill_switch) == (True, True, False)


@pytest.mark.integration
def test_holds_count_against_the_daily_cap_across_connections(db: Conn, schema_url: str) -> None:
    s = settings(budget={"per_run_usd": 100, "per_day_usd": 25})
    first = reserve(db, s, Decimal(20), now=NOW, ref="run1-a", ttl=HOUR)
    with connect(schema_url) as other:
        other.autocommit = True
        with pytest.raises(BudgetExceeded, match="daily cap"):
            reserve(other, s, Decimal(6), now=NOW, ref="run2-a", ttl=HOUR)
        second = reserve(other, s, Decimal(5), now=NOW, ref="run2-b", ttl=HOUR)
    assert reserved_usd(db, now=NOW) == 25
    release(db, first)
    release(db, second)
    assert reserved_usd(db, now=NOW) == 0


@pytest.mark.integration
def test_concurrent_reservations_never_pass_the_cap(db: Conn, schema_url: str) -> None:
    """Twelve runs on their own connections race for $3 each under a $25 daily cap:
    exactly eight get through, whatever the order."""
    s = settings(budget={"per_day_usd": 25})
    go = threading.Barrier(12)
    won: list[bool] = []
    lock = threading.Lock()

    def race(n: int) -> None:
        with connect(schema_url) as conn:
            conn.autocommit = True
            go.wait()
            try:
                reserve(conn, s, Decimal(3), now=NOW, ref=f"run{n}", ttl=HOUR)
                ok = True
            except BudgetExceeded:
                ok = False
        with lock:
            won.append(ok)

    threads = [threading.Thread(target=race, args=(n,)) for n in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(won) == 8
    assert reserved_usd(db, now=NOW) == 24


@pytest.mark.integration
def test_expired_holds_stop_counting(db: Conn) -> None:
    s = settings(budget={"per_run_usd": 100, "per_day_usd": 25})
    reserve(db, s, Decimal(24), now=NOW, ref="crashed", ttl=HOUR)
    with pytest.raises(BudgetExceeded):
        check_budget(db, s, Decimal(2), now=NOW)
    check_budget(db, s, Decimal(2), now=NOW + HOUR + timedelta(seconds=1))


@pytest.mark.integration
def test_reserve_needs_autocommit(schema_url: str, db: Conn) -> None:
    with connect(schema_url) as conn, pytest.raises(ValueError, match="autocommit"):
        reserve(conn, settings(), Decimal(1), now=NOW, ref="x", ttl=HOUR)


# --- Recording a billed call never fails for want of a price ----------------------------------


def test_priced_model_matches_snapshots_then_requested_then_dearest() -> None:
    s = settings()
    assert priced_model(s, "claude-haiku-5-5") == "claude-haiku-5-5"
    assert priced_model(s, "claude-sonnet-5-5-20261201") == "claude-sonnet-5-5"
    assert priced_model(s, "claude-mystery-9", "claude-haiku-5-5") == "claude-haiku-5-5"
    assert priced_model(s, None, "claude-sonnet-5-5") == "claude-sonnet-5-5"
    assert priced_model(s, "claude-mystery-9") == "claude-opus-5-5"  # the dearest


@pytest.mark.integration
def test_unpriced_served_model_is_still_recorded(db: Conn) -> None:
    s = settings()
    usage = Usage(input_tokens=1_000_000, output_tokens=100_000)
    cost = record_usage(
        db,
        s,
        purpose="t",
        request_ref="r",
        model_requested="claude-sonnet-5-5",
        model_served="claude-mystery-9",
        usage=usage,
        batch=False,
        at=NOW,
    )
    assert cost == cost_usd(s, "claude-sonnet-5-5", usage, batch=False)
    row = db.execute("SELECT model_served, cost_usd FROM llm_usage").fetchone()
    assert row == ("claude-mystery-9", cost)


@pytest.mark.integration
def test_unconfirmed_spend_counts_against_the_caps(db: Conn) -> None:
    s = settings(budget={"per_run_usd": 5, "per_day_usd": 1, "per_month_usd": 300})
    record_unconfirmed(
        db,
        purpose="council:deep_reasoner",
        request_ref="r",
        model_requested="claude-sonnet-5-5",
        cost=Decimal("0.90"),
        batch=False,
        at=NOW,
    )
    row = db.execute("SELECT purpose, input_tokens, cost_usd FROM llm_usage").fetchone()
    assert row == ("council:deep_reasoner:unconfirmed", 0, Decimal("0.900000"))
    with pytest.raises(BudgetExceeded, match="daily cap"):
        check_budget(db, s, Decimal("0.20"), now=NOW)
