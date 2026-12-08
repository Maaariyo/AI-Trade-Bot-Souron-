"""Round 1 eval (Phase 4): the fixed stock list, the per-agent summary, the seeded lens
sample and the report, against the fake Claude API. No real money is spent here."""

import argparse
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.rows import TupleRow

from services.config import Settings
from services.council import __main__ as cli
from services.council.agent import COUNCIL
from services.council.eval import (
    EVAL_STOCKS_PATH,
    lens_sample,
    load_symbols,
    render,
    resolve,
    run_eval,
    summarise,
)
from services.council.schemas import DISCLAIMER
from services.factors.compute import run_screen
from tests.fake_claude import SCORES, SONNET, Router, Step, round1_scripts
from tests.synthetic import AS_OF, seed_market

Conn = psycopg.Connection[TupleRow]
NOW = datetime(2026, 11, 20, 12, tzinfo=UTC)


def settings(**over: Any) -> Settings:
    return Settings(_env_file=None, **over)


def scripts_for(stocks: int) -> dict[str, list[Step]]:
    """Each agent's script repeated once per stock."""
    return {a: steps * stocks for a, steps in round1_scripts().items()}


@pytest.fixture
def market(db: Conn) -> list[str]:
    isins = seed_market(db, per_industry=3)
    run_screen(db, AS_OF)
    return isins


def symbol_of(db: Conn, isin: str) -> str:
    row = db.execute("SELECT nse_symbol FROM securities WHERE isin = %s", (isin,)).fetchone()
    assert row is not None
    return str(row[0])


def test_the_eval_list_is_ten_fixed_symbols() -> None:
    symbols = load_symbols()
    assert len(symbols) == 10 and len(set(symbols)) == 10
    assert all(s == s.upper() and s.isascii() for s in symbols)


def test_duplicate_symbols_are_refused(tmp_path: Path) -> None:
    path = tmp_path / "stocks.yaml"
    path.write_text("stocks:\n  - symbol: infy\n  - symbol: INFY\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        load_symbols(path)


@pytest.mark.integration
def test_resolve_needs_one_active_security(db: Conn, market: list[str]) -> None:
    assert resolve(db, symbol_of(db, market[1])) == market[1]
    assert resolve(db, "NOPE") is None
    db.execute("UPDATE securities SET nse_symbol = 'DUP' WHERE isin = ANY(%s)", (market[:2],))
    assert resolve(db, "DUP") is None  # ambiguous: never guess
    db.execute("UPDATE securities SET status = 'DELISTED' WHERE isin = %s", (market[0],))
    assert resolve(db, "DUP") == market[1]


@pytest.mark.integration
def test_eval_runs_each_stock_and_reports_per_agent(db: Conn, market: list[str]) -> None:
    symbols = [symbol_of(db, market[1]), "NOPE", symbol_of(db, market[2])]
    seen: list[str] = []
    runs = run_eval(
        db,
        Router(scripts_for(2)),
        settings(),
        symbols,
        AS_OF,
        now=lambda: NOW,
        progress=lambda run: seen.append(run.symbol),
    )
    assert seen == symbols
    first, missing, second = runs
    assert missing.isin is None and missing.error is not None and missing.results == []
    for run in (first, second):
        assert run.error is None and run.run_id is not None
        assert [r.status for r in run.results] == ["VALID"] * len(COUNCIL)
        assert run.cost_usd > 0 and run.wall_s >= 0

    stats = summarise(runs)
    assert [s.agent_id for s in stats] == list(COUNCIL)
    by_agent = {s.agent_id: s for s in stats}
    deep = by_agent["deep_reasoner"]
    assert (deep.runs, deep.statuses["VALID"], deep.invalid_rate) == (2, 2, 0.0)
    assert deep.usage.thinking_tokens == 2 * 14_000
    assert deep.served == Counter({SONNET: 2})
    assert deep.per_run(deep.usage.thinking_tokens) == 14_000
    assert deep.scores == {first.symbol: -30, second.symbol: -30}
    assert len(deep.elapsed_s) == 2
    assert by_agent["risk_on"].usage.thinking_tokens == 800

    sample = lens_sample(runs, n=20, seed=7)
    assert len(sample) == 14  # every valid output, since there are fewer than 20
    assert Counter(r.agent_id for _, r in sample) == Counter(dict.fromkeys(COUNCIL, 2))
    seven = lens_sample(runs, n=7, seed=7)
    assert sorted(r.agent_id for _, r in seven) == sorted(COUNCIL)  # one per agent first
    assert [(s, r.agent_id) for s, r in seven] == [
        (s, r.agent_id) for s, r in lens_sample(runs, n=7, seed=7)
    ]

    report = render(runs, stats, sample, as_of=AS_OF, settings=settings(), generated_at=NOW)
    assert report.startswith(f"# Round 1 eval, as of {AS_OF.isoformat()}")
    assert f"| deep_reasoner | {SONNET} (2) | 2 / 2 | 0% | -30.0 |" in report
    assert "| 14,000 |" in report  # thinking tokens per Deep Reasoner run
    assert "2 of 3 stocks ran" in report
    row = " | ".join(f"{SCORES[a]:+d}" for a in COUNCIL)
    assert f"| {first.symbol} | {row} |" in report
    assert "| NOPE | - | - |" in report and "no single ACTIVE security" in report
    assert report.count("- [ ] in lens") == 14
    assert "## Not valid" not in report
    assert report.rstrip().endswith(DISCLAIMER)


@pytest.mark.integration
def test_eval_stops_after_a_stock_hits_the_budget_cap(db: Conn, market: list[str]) -> None:
    symbols = [symbol_of(db, market[1]), symbol_of(db, market[2])]
    runs = run_eval(
        db, Router(scripts_for(2)), settings(kill_switch=True), symbols, AS_OF, now=lambda: NOW
    )
    assert len(runs) == 1
    assert {r.status for r in runs[0].results} == {"BUDGET"}
    stats = summarise(runs)
    assert all(s.invalid_rate is None and s.counted == 0 for s in stats)
    report = render(runs, stats, [], as_of=AS_OF, settings=settings(), generated_at=NOW)
    assert "| risk_on | - | 0 / 1 | - | - |" in report
    assert "## Not valid" in report and "kill switch" in report


@pytest.mark.integration
def test_invalid_outputs_count_against_the_agent(db: Conn, market: list[str]) -> None:
    scripts = scripts_for(1)
    scripts["risk_on"] = [
        {**step, "content": [{"type": "text", "text": "not json"}]}
        for step in scripts["risk_on"] * 2
        if isinstance(step, dict)
    ]
    runs = run_eval(
        db, Router(scripts), settings(), [symbol_of(db, market[1])], AS_OF, now=lambda: NOW
    )
    stats = {s.agent_id: s for s in summarise(runs)}
    assert stats["risk_on"].invalid_rate == 1.0 and stats["risk_on"].scores == {}
    assert stats["capital_preserver"].invalid_rate == 0.0
    report = render(
        runs, list(stats.values()), [], as_of=AS_OF, settings=settings(), generated_at=NOW
    )
    assert "| risk_on | claude-haiku-5-5 (1) | 0 / 1 | 100% | - |" in report
    assert "risk_on: INVALID. the reply was not a JSON object" in report


@pytest.mark.integration
def test_eval_command_needs_yes(db: Conn) -> None:
    args = argparse.Namespace(
        stocks=str(EVAL_STOCKS_PATH),
        as_of=AS_OF.isoformat(),
        yes=False,
        out=None,
        sample=20,
        seed=0,
    )
    with pytest.raises(SystemExit, match="--yes"):
        cli.cmd_eval(db, args)
