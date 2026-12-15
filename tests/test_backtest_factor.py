"""The factor backtest on the synthetic market: point in time, status as it was, net of
costs, the summary maths, the analog lookup and pruning."""

from datetime import UTC, date, datetime, time
from typing import Any

import psycopg
import pytest
from psycopg.rows import TupleRow

from services.backtest.factor import (
    Obs,
    analog_for,
    costs_of,
    prune,
    run_backtest,
    summarise,
)
from services.config import Settings
from services.factors.compute import compute_screen, run_screen
from services.factors.definitions import load_definitions, load_presets
from services.factors.engine import score_universe
from services.money import IST
from tests.synthetic import AS_OF, seed_market

Conn = psycopg.Connection[TupleRow]
NOW = datetime(2026, 11, 21, 3, 0, tzinfo=UTC)


def _settings(**track: object) -> Settings:
    return Settings(_env_file=None, track_record=track)


def _tri(conn: Conn) -> None:
    """A licensed-looking TRI: the synthetic Nifty 500 times 1.5."""
    conn.execute(
        "INSERT INTO benchmark_values (code, trade_date, value, is_approximate, method, source) "
        "SELECT 'NIFTY500_TRI', trade_date, close * 1.5, false, 'licensed', 'synthetic' "
        "FROM index_prices WHERE index_code = 'NIFTY 500'"
    )


@pytest.fixture
def market(db: Conn) -> list[str]:
    isins = seed_market(db)
    _tri(db)
    return isins


def _obs(conn: Conn, run_id: int) -> dict[tuple[date, str], tuple[float, int, float | None]]:
    rows = conn.execute(
        "SELECT eval_date, isin, composite, decile, ret_1m FROM backtest_observations "
        "WHERE run_id = %s",
        (run_id,),
    ).fetchall()
    return {(e, i): (c, d, r) for e, i, c, d, r in rows}


def test_backtest_runs_monthly_net_of_costs_against_the_tri(db: Conn, market: list[str]) -> None:
    settings = _settings()
    run_id = run_backtest(db, settings, now=NOW, months=4)
    run = db.execute(
        "SELECT status, dates, observations, first_date, last_date, survivorship_bias, "
        "benchmark_approximate, summary FROM backtest_runs WHERE id = %s",
        (run_id,),
    ).fetchone()
    assert run is not None
    status, dates, n_obs, first, last, surv, approx, summary = run
    assert (status, dates, surv, approx) == ("done", 4, True, False)
    # The last four first-trading-days of a month before 18 Nov 2026.
    assert (first, last) == (date(2026, 8, 3), date(2026, 11, 2))
    obs = _obs(db, run_id)
    assert len(obs) == n_obs > 0
    assert {d for (_, _), (_, d, _) in obs.items()} <= set(range(1, 11))

    # Hand-check one finished 1-month window: the synthetic stocks open at the close and
    # pay no dividends, and the index's open equals its close, so the benchmark is the TRI
    # from the August 3 close to the August 31 close.
    e, x = date(2026, 8, 3), date(2026, 8, 31)
    isin = next(i for (d, i) in obs if d == e)
    close: dict[date, int] = dict(
        db.execute(
            "SELECT trade_date, close_paise FROM daily_prices WHERE isin = %s "
            "AND trade_date IN (%s, %s)",
            (isin, e, x),
        ).fetchall()
    )
    tri: dict[date, Any] = dict(
        db.execute(
            "SELECT trade_date, value FROM benchmark_values WHERE trade_date IN (%s, %s)", (e, x)
        ).fetchall()
    )
    net = costs_of(settings).net(close[x] / close[e] - 1)
    excess = db.execute(
        "SELECT ret_1m, excess_1m FROM backtest_observations WHERE run_id = %s AND isin = %s "
        "AND eval_date = %s",
        (run_id, isin, e),
    ).fetchone()
    assert excess is not None
    assert excess[0] == pytest.approx(net)
    assert excess[1] == pytest.approx(net - (float(tri[x]) / float(tri[e]) - 1))

    # November's window has not finished, so its returns are empty.
    assert all(r is None for (d, _), (_, _, r) in obs.items() if d == date(2026, 11, 2))
    assert set(summary) == {"deciles", "per_date", "spread", "rolling", "analog"}
    assert summary["analog"]["10"]["3m"]["n"] >= 0
    assert [r["decile"] for r in summary["deciles"]["1m"]] == list(range(1, 11))


def test_backtest_ranks_on_the_previous_close_only(db: Conn, market: list[str]) -> None:
    """A result published before the evaluation date's open, but after the previous
    close, must not move that date's composite (CLAUDE.md rule 4)."""
    settings = _settings()
    e, d = date(2026, 10, 1), date(2026, 9, 30)
    before = _obs(db, run_backtest(db, settings, now=NOW, months=2, end=date(2026, 11, 13)))
    target = next(i for (dd, i) in before if dd == e)
    # 08:00 IST on the evaluation date: public before the open, after the decision close.
    leak = datetime.combine(e, time(8, 0), tzinfo=IST)
    db.execute(
        "INSERT INTO fundamentals (isin, period_end, period_type, statement, field, value, "
        "unit, available_from, source) VALUES (%s, %s, 'Q', 'PL', 'pat', %s, 'paise', %s, 'leak')",
        (target, date(2026, 9, 30), 1e15, leak),
    )
    after = _obs(db, run_backtest(db, settings, now=NOW, months=2, end=date(2026, 11, 13)))
    assert after[(e, target)][0] == before[(e, target)][0]

    # And the stored composite is exactly the screen as of the previous close.
    defs, presets = load_definitions(), load_presets()
    stocks, values = compute_screen(db, d, defs, point_in_time_status=True)
    res = score_universe(
        stocks,
        values,
        defs,
        presets.presets[presets.default],
        presets.gates,
        coverage_min=presets.coverage_min,
        min_group_size=presets.min_group_size,
    )
    assert {s.isin: s.composite for s in res.ranked} == {
        i: c for (dd, i), (c, _, _) in after.items() if dd == e
    }


def test_backtest_uses_status_as_it_was(db: Conn, market: list[str]) -> None:
    """A stock delisted in October is ranked in September and not after; a stock put
    under GSM in October drops out the same way. Today's status does not leak back."""
    settings = _settings()
    baseline = _obs(db, run_backtest(db, settings, now=NOW, months=3))
    sep, nov = date(2026, 9, 1), date(2026, 11, 2)
    ranked_both = [i for (d, i) in baseline if d == sep and (nov, i) in baseline]
    gone, gsm = ranked_both[0], ranked_both[1]
    db.execute("UPDATE securities SET status = 'DELISTED' WHERE isin = %s", (gone,))
    db.execute("UPDATE securities SET surveillance = 'GSM' WHERE isin = %s", (gsm,))
    db.cursor().executemany(
        "INSERT INTO security_status_history (isin, as_of, status, surveillance, source) "
        "VALUES (%s, %s, %s, %s, 't')",
        [
            (gone, date(2021, 1, 1), "ACTIVE", "NONE"),
            (gone, date(2026, 10, 15), "DELISTED", "NONE"),
            (gsm, date(2021, 1, 1), "ACTIVE", "NONE"),
            (gsm, date(2026, 10, 15), "ACTIVE", "GSM"),
        ],
    )
    run_id = run_backtest(db, settings, now=NOW, months=3)
    obs = _obs(db, run_id)
    assert (sep, gone) in obs and (sep, gsm) in obs
    assert (nov, gone) not in obs and (nov, gsm) not in obs
    row = db.execute(
        "SELECT delisted_ranked, status_history_from FROM backtest_runs WHERE id = %s", (run_id,)
    ).fetchone()
    assert row == (1, date(2021, 1, 1))


def test_backtest_without_a_tri_fails_and_says_why(db: Conn) -> None:
    with pytest.raises(ValueError, match="TRI"):
        run_backtest(db, _settings(), now=NOW, months=3)
    row = db.execute("SELECT status, error FROM backtest_runs").fetchone()
    assert row is not None and row[0] == "failed" and "TRI" in row[1]


def _o(d: int, decile: int, ret: float | None, excess: float | None) -> Obs:
    return Obs(
        date(2026, d, 1),
        f"S{d}{decile}",
        50.0,
        1,
        10,
        decile,
        {1: ret, 3: ret, 6: ret},
        {1: excess, 3: excess, 6: excess},
    )


def test_summarise_rolling_windows_and_deciles() -> None:
    # Top decile 10%, -20%, 30%; bottom flat. 2-month windows: 1.1 x 0.8 = 0.88 loses,
    # 0.8 x 1.3 = 1.04 wins: half the windows, under a 60% bar.
    obs = [
        _o(1, 10, 0.10, 0.05),
        _o(2, 10, -0.20, -0.25),
        _o(3, 10, 0.30, 0.20),
        _o(1, 1, 0.0, -0.05),
        _o(2, 1, 0.0, 0.05),
        _o(3, 1, 0.0, -0.10),
        _o(4, 1, None, None),  # unfinished window: listed per date, excluded from stats
    ]
    s = summarise(obs, rolling_months=2, pass_share=0.6)
    assert s["rolling"] == {
        "months": 2,
        "windows": 2,
        "top_beat_bottom": 1,
        "share": 0.5,
        "pass_share": 0.6,
        "passed": False,
    }
    top = s["deciles"]["1m"][9]
    assert top["n"] == 3 and top["mean_return"] == pytest.approx(0.20 / 3)
    assert top["median_excess"] == pytest.approx(0.05)
    assert top["share_beating_tri"] == pytest.approx(2 / 3)
    assert s["deciles"]["1m"][4]["n"] == 0 and s["deciles"]["1m"][4]["mean_return"] is None
    assert [p["spread"] for p in s["per_date"]] == pytest.approx([0.10, -0.20, 0.30, None])
    assert s["spread"]["n"] == 3
    assert s["analog"]["1"]["6m"]["median"] == pytest.approx(-0.05)
    assert summarise([], rolling_months=12, pass_share=0.6)["rolling"]["share"] is None


def test_analog_for_the_verdict_card(db: Conn, market: list[str]) -> None:
    settings = _settings()
    assert analog_for(db, settings, market[0], AS_OF) == {"status": "no_backtest"}
    run_backtest(db, settings, now=NOW, months=8)
    run_screen(db, AS_OF)
    defs, presets = load_definitions(), load_presets()
    stocks, values = compute_screen(db, AS_OF, defs)
    res = score_universe(
        stocks,
        values,
        defs,
        presets.presets[presets.default],
        presets.gates,
        coverage_min=presets.coverage_min,
        min_group_size=presets.min_group_size,
    )
    best = res.ranked[0]
    got = analog_for(db, settings, best.isin, AS_OF)
    assert got["status"] == "ok" and got["decile"] == 10 and got["rank"] == 1
    assert set(got["horizons"]) == {"3m", "6m"}
    assert got["backtest"]["survivorship_bias"] is True
    unranked = next(s.isin for s in res.stocks if s.rank is None)
    assert analog_for(db, settings, unranked, AS_OF)["status"] == "not_ranked"
    assert analog_for(db, settings, best.isin, date(2020, 1, 1))["status"] == "not_ranked"


def test_prune_keeps_the_newest_finished_runs(db: Conn) -> None:
    for status in ("done", "failed", "done", "running", "done"):
        db.execute(
            "INSERT INTO backtest_runs (started_at, status, definitions_sha, family_weights, "
            "gates, costs, benchmark, survivorship_bias) "
            "VALUES (now(), %s, 'x', '{}', '{}', '{}', 'b', true)",
            (status,),
        )
    prune(db, "backtest_runs", 2)
    left = db.execute("SELECT status FROM backtest_runs ORDER BY id").fetchall()
    assert [r[0] for r in left] == ["done", "running", "done"]  # ids 3, 4 and 5
    with pytest.raises(ValueError):
        prune(db, "council_verdicts", 1)


def test_runs_use_the_same_weights_as_the_nightly_list(db: Conn, market: list[str]) -> None:
    db.execute(
        "INSERT INTO weight_profiles (name, family_weights, gates, agent_weights) "
        "VALUES ('momo', %s, %s, '{}')",
        (
            psycopg.types.json.Jsonb({"momentum": 10}),
            psycopg.types.json.Jsonb(dict(vars(load_presets().gates))),
        ),
    )
    settings = Settings(_env_file=None, nightly={"profile": "momo"})
    run_id = run_backtest(db, settings, now=NOW, months=2)
    row = db.execute(
        "SELECT profile, family_weights FROM backtest_runs WHERE id = %s", (run_id,)
    ).fetchone()
    assert row == ("momo", {"momentum": 10.0})


def test_cli_prints_the_backtest(
    db: Conn, schema_url: str, market: list[str], monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    from services.backtest import __main__ as cli

    monkeypatch.setattr(
        cli, "get_settings", lambda: Settings(_env_file=None, database_url=schema_url)
    )
    cli.main(["backtest", "--months", "3"])
    out = capsys.readouterr().out
    assert "3 dates 2026-09-01..2026-11-02" in out
    assert "survivorship bias: no licensed delisted history (D5)" in out
    assert "rolling 12-month windows (n/a; bar 60%)" in out
