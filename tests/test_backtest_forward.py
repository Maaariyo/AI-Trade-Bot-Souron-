"""Forward evaluation (SPEC "Success test"): which verdict counts on an evaluation date,
IC of C against S on the same names, the date bar, baskets, bands, Brier, calibration
and ablations. The report maths is checked on hand-built observations; the selection
rules and the stored run on the synthetic market with seeded verdicts."""

import hashlib
from dataclasses import asdict
from datetime import UTC, date, datetime, time
from typing import Any

import psycopg
import pytest
from psycopg.rows import TupleRow
from psycopg.types.json import Jsonb

from services.backtest.factor import costs_of
from services.backtest.forward import (
    Basket,
    Observation,
    _analysts,
    _members,
    build_report,
    evaluate,
    run_track_record,
    variant_scores,
    verdicts_for,
)
from services.backtest.stats import paired_t, spearman
from services.config import Settings, TrackRecordConfig
from services.council.aggregate import AnalystInput, aggregate
from services.council.orchestrator import run_full
from services.council.schemas import ADVOCATES, ANALYSTS
from services.factors.compute import run_screen
from services.factors.definitions import load_presets
from services.money import IST
from tests.fake_claude import StatelessAPI
from tests.synthetic import AS_OF, seed_market

Conn = psycopg.Connection[TupleRow]
NOW = datetime(2026, 11, 21, 2, 0, tzinfo=UTC)
W: dict[str, float] = {a: load_presets().agent_weights[a] for a in ANALYSTS}

# --- The report, on hand-built observations ----------------------------------------------

EXCESS = (0.01, 0.02, 0.03)
# Orders of S against the excess order [1, 2, 3] and their Spearman IC.
S_FOR_IC = {1.0: (1, 2, 3), -1.0: (3, 2, 1), 0.5: (1, 3, 2), -0.5: (2, 3, 1)}


def _cfg(**over: Any) -> TrackRecordConfig:
    base: dict[str, Any] = {"min_names": 3, "date_bar": 4, "interim_at": 2}
    return TrackRecordConfig(**(base | over))


def _date_obs(month: int, ic_s: float, *, c_up: bool = True) -> list[Observation]:
    """Three names on one date. C ranks with the excess (IC 1) or against it (IC -1)."""
    out = []
    for i, (x, s) in enumerate(zip(EXCESS, S_FOR_IC[ic_s], strict=True)):
        c = (10.0 * (i + 1)) if c_up else (30.0 - 10.0 * i)
        o = Observation(
            date(2026, month, 1), f"S{i}", i, i, date(2026, month, 1), "HOLD", c, 0.5, float(s)
        )
        o.excess = {1: x, 3: None}
        o.ret = {1: x, 3: None}
        out.append(o)
    return out


def test_ic_is_paired_on_the_same_names() -> None:
    obs = _date_obs(1, -1.0)
    extra = Observation(date(2026, 1, 1), "S9", 9, 9, date(2026, 1, 1), "HOLD", -50.0, 0.5, None)
    extra.excess, extra.ret = {1: 0.5, 3: None}, {1: 0.5, 3: None}
    obs.append(extra)  # not ranked that day: left out of both ICs, so C stays perfect
    rep = build_report(obs, [], _cfg())
    row = rep["per_date"][0]["1m"]
    assert row["scored"] == 3 and rep["per_date"][0]["names"] == 4
    assert row["ic_c"] == pytest.approx(1.0) and row["ic_s"] == pytest.approx(-1.0)
    assert row["counted"] is True
    assert build_report(obs, [], _cfg(min_names=4))["per_date"][0]["1m"]["counted"] is False


def test_stages_and_the_paired_t() -> None:
    # Collecting: one date.
    rep = build_report(_date_obs(1, 0.5), [], _cfg())
    assert rep["date_count"]["stage"] == "collecting" and rep["date_count"]["counted"] == 1

    # Decision, passed: diffs 2, 1.5, 2, 1.5 (IC of C is 1 every date).
    obs = [
        o
        for m, ic in zip((1, 2, 3, 4), (-1.0, -0.5, -1.0, -0.5), strict=True)
        for o in _date_obs(m, ic)
    ]
    rep = build_report(obs, [], _cfg())
    assert rep["primary"]["1m"]["diff"] == asdict(paired_t([2, 1.5, 2, 1.5]))
    assert rep["primary"]["1m"]["mean_ic_c"] == pytest.approx(1.0)
    assert rep["date_count"]["stage"] == "decision"
    assert rep["date_count"]["reading"].startswith("Passed")

    # Decision, not passed: diffs 0, 0, 0.5, 0 give t = 1.
    obs = [
        o
        for m, ic in zip((1, 2, 3, 4), (1.0, 1.0, 0.5, 1.0), strict=True)
        for o in _date_obs(m, ic)
    ]
    rep = build_report(obs, [], _cfg())
    assert rep["primary"]["1m"]["diff"]["t"] == pytest.approx(1.0)
    assert rep["date_count"]["reading"].startswith("Not passed")

    # Interim with the stop rule: C ranks backwards, so incremental IC is negative.
    obs = [
        o
        for m, ic in zip((1, 2, 3), (1.0, 0.5, 1.0), strict=True)
        for o in _date_obs(m, ic, c_up=False)
    ]
    rep = build_report(obs, [], _cfg())
    assert rep["date_count"]["stage"] == "interim"
    assert "Lean" in rep["date_count"]["reading"]
    obs = [o for m, ic in zip((1, 2, 3), (-1.0, 0.5, -0.5), strict=True) for o in _date_obs(m, ic)]
    assert "Directional only" in build_report(obs, [], _cfg())["date_count"]["reading"]


def test_three_month_ic_uses_newey_west() -> None:
    obs = [o for m, ic in zip((1, 2, 3), (-1.0, 0.5, -0.5), strict=True) for o in _date_obs(m, ic)]
    for o in obs:
        o.excess[3] = o.excess[1]
    rep = build_report(obs, [], _cfg())
    assert rep["primary"]["3m"]["diff"]["lag"] == 2
    assert rep["primary"]["3m"]["dates"] == 3
    assert rep["date_count"]["pending"] == 0


def _o(action: str, c: float, q: float | None, x: float | None, **kw: Any) -> Observation:
    o = Observation(
        date(2026, 1, 1), kw.get("isin", "X"), 1, 1, date(2026, 1, 1), action, c, q, None
    )
    o.excess = {1: x, 3: x}
    o.ret = {1: x, 3: x}
    o.analysts = kw.get("analysts", [])
    return o


def test_bands_hit_rates_and_brier() -> None:
    obs = [
        _o("BUY", 50, 0.8, 0.05),
        _o("BUY", 45, 0.6, -0.02),
        _o("AVOID", -50, 0.7, -0.03),
        _o("HOLD", 5, 0.5, 0.01),
        _o("ACCUMULATE", 20, None, 0.02),  # no Q: not in the Brier score
        _o("REDUCE", -20, 0.4, 0.0),  # flat: no direction either way
        _o("BUY", 41, 0.9, None),  # pending
    ]
    rep = build_report(obs, [], _cfg())
    bands = {b["action"]: b["1m"] for b in rep["bands"]}
    assert bands["BUY"]["n"] == 2 and bands["BUY"]["hit_rate"] == 0.5
    assert bands["AVOID"]["hit_rate"] == 1.0 and bands["AVOID"]["share_beating_tri"] == 0.0
    assert bands["HOLD"]["hit_rate"] is None and bands["HOLD"]["share_beating_tri"] == 1.0
    assert bands["REDUCE"]["hit_rate"] is None and bands["NO CONSENSUS"]["n"] == 0
    # Brier over BUY 0.8 (hit), BUY 0.6 (miss), AVOID 0.7 (hit).
    b = rep["brier"]
    assert b["n"] == 3
    assert b["brier"] == pytest.approx((0.2**2 + 0.6**2 + 0.3**2) / 3)
    assert b["base_rate"] == pytest.approx(2 / 3)
    assert b["reference"] == pytest.approx(2 / 9)


def test_calibration_pools_until_each_agent_has_enough() -> None:
    obs = []
    for i in range(20):
        x = 0.01 if i % 4 else -0.01  # 3 in 4 up
        analysts = [
            AnalystInput(a, 30.0 if j % 2 == 0 else -30.0, 0.4 + 0.02 * i)
            for j, a in enumerate(ANALYSTS)
        ]
        obs.append(_o("HOLD", 1, 0.5, x, isin=f"N{i}", analysts=analysts))
    rep = build_report(obs, [], _cfg(calibration_min_pooled=10))
    pooled = rep["calibration"]["pooled"]
    assert pooled["n"] == 100 and pooled["fit"] is not None and pooled["needs"] == 0
    assert len(pooled["bins"]) == 5
    per = rep["calibration"]["per_agent"]["deep_reasoner"]
    assert per["n"] == 20 and per["fit"] is None and per["needs"] == 280
    assert per["hit_rate"] == pytest.approx(0.75)  # always +30: right when the stock rose


def test_baskets_compare_council_top_n_and_tri() -> None:
    baskets = [
        Basket(date(2026, 1, 1), 0.04, 2, 0.02, 50, 0.01),
        Basket(date(2026, 2, 1), -0.01, 1, 0.00, 50, -0.02),
        Basket(date(2026, 3, 1), None, 0, 0.01, 50, 0.01),  # no BUY or ACCUMULATE that month
    ]
    rep = build_report([], baskets, _cfg())["baskets"]
    assert rep["dates"] == 2 and rep["dates_without_council_basket"] == 1
    assert rep["mean"]["council"] == pytest.approx(0.015)
    assert rep["cumulative"]["council"] == pytest.approx(1.04 * 0.99 - 1)
    assert rep["council_minus_tri"]["mean"] == pytest.approx(0.02)
    assert rep["council_minus_top"]["mean"] == pytest.approx(0.005)


def test_ablation_readings() -> None:
    obs: list[Observation] = []
    for m in range(1, 5):
        for o in _date_obs(m, 0.5):
            # Dropping Deep makes the ranking backwards; dropping News changes nothing.
            o.variants = {
                "council_off": o.composite,
                "drop_deep_reasoner": -o.conviction + (0.1 * m if o.isin == "S0" else 0),
                "drop_news_catalyst": o.conviction,
                "advocates_vote": None,
                "round1": o.conviction,
            }
            obs.append(o)
    rep = build_report(obs, [], _cfg())
    ab = {a["variant"]: a for a in rep["ablations"]}
    assert ab["council"]["mean_ic"] == pytest.approx(1.0)
    assert ab["drop_deep_reasoner"]["mean_ic"] == pytest.approx(-1.0)
    assert ab["drop_deep_reasoner"]["reading"] is not None
    assert ab["drop_news_catalyst"]["diff"]["mean"] == 0
    assert ab["drop_news_catalyst"]["reading"].startswith("No evidence news_catalyst")
    assert ab["advocates_vote"]["dates"] == 0
    assert ab["advocates_vote"]["reading"] == "0 of 4 dates: no reading yet."
    assert ab["round1"]["reading"].startswith("No evidence the debate")
    assert ab["council_off"]["mean_ic"] == pytest.approx(0.5)
    assert ab["council_off"]["reading"] == "See the primary test."


def test_ablation_reading_when_a_drop_hurts() -> None:
    obs: list[Observation] = []
    for m, flip in zip(range(1, 5), ((3, 2, 1), (1, 3, 2), (3, 2, 1), (2, 3, 1)), strict=True):
        for o, v in zip(_date_obs(m, 0.5), flip, strict=True):
            o.variants = {"drop_deep_reasoner": float(v), "advocates_vote": o.conviction + v * 0.0}
            obs.append(o)
    ab = {a["variant"]: a for a in build_report(obs, [], _cfg())["ablations"]}
    assert ab["drop_deep_reasoner"]["diff"]["t"] <= -2
    assert ab["drop_deep_reasoner"]["reading"] == "deep_reasoner adds IC (t <= -2 when dropped)."
    assert ab["advocates_vote"]["reading"] == "No evidence the advocates' votes help: keep D2."


# --- Selection rules and the stored run, on the synthetic market -----------------------------

DECISIONS = (date(2026, 7, 31), date(2026, 8, 31), date(2026, 9, 30), date(2026, 10, 30))
EVALS = (date(2026, 8, 3), date(2026, 9, 1), date(2026, 10, 1), date(2026, 11, 2))
_seq = iter(range(1, 10_000))


def seed_verdict(
    conn: Conn,
    isin: str,
    as_of: date,
    at: datetime,
    score: float,
    *,
    round1: float | None = None,
    advocates: tuple[float, float] | None = (60.0, -40.0),
    insufficient: bool = False,
) -> int:
    """A council run with real-shaped audit rows: every analyst scores `score` with
    confidence 0.7 in its final round (2), `round1` in Round 1, and the advocates
    their own scores. The verdict comes from aggregate()."""
    n = next(_seq)
    sha = hashlib.sha256(f"{isin}{as_of}{n}".encode()).hexdigest()
    conn.execute(
        "INSERT INTO council_packs (sha256, isin, as_of, pack, token_estimate) "
        "VALUES (%s, %s, %s, '{}', 1)",
        (sha, isin, as_of),
    )
    row = conn.execute(
        "INSERT INTO council_runs (isin, as_of, pack_sha256, setup, agents, batch, started_at) "
        "VALUES (%s, %s, %s, 'standard', %s, true, %s) RETURNING id",
        (isin, as_of, sha, list(ANALYSTS + ADVOCATES), at),
    ).fetchone()
    assert row is not None
    run_id = int(row[0])
    final = [] if insufficient else [AnalystInput(a, score, 0.7) for a in ANALYSTS]
    v = aggregate(isin, as_of, final, W)
    outputs = [(a, 1, round1 if round1 is not None else score, 0.7) for a in ANALYSTS]
    outputs += [(a, 2, score, 0.7) for a in ANALYSTS] if not insufficient else []
    if advocates:
        outputs += [(ADVOCATES[0], 2, advocates[0], 0.6), (ADVOCATES[1], 2, advocates[1], 0.8)]
    for agent, rnd, s, c in outputs:
        conn.execute(
            "INSERT INTO agent_outputs (run_id, agent_id, round, status, opinion, attempts, "
            "prompt_sha256, model_requested, cost_usd, at) "
            "VALUES (%s, %s, %s, 'VALID', %s, 1, 'p', 'm', 0, %s)",
            (run_id, agent, rnd, Jsonb({"score": s, "confidence": c}), at),
        )
    # One false key point out of two for the Capital Preserver: f = 0.5.
    for idx, label in ((1, "false"), (2, "verified")):
        conn.execute(
            "INSERT INTO council_claim_labels (run_id, agent_id, round, kind, idx, claim, label, "
            "reason, labelled_by, at) VALUES (%s, 'capital_preserver', 2, 'key_point', %s, 'c', "
            "%s, 'r', 'verifier', %s)",
            (run_id, idx, label, at),
        )
    inputs = {
        a: {"round": 2, "score": score, "confidence": 0.7, "false_share": 0.0, "valid": True}
        if not insufficient
        else {"valid": False}
        for a in ANALYSTS
    }
    adv = {a: {"round": 2, "score": s} for a, s in zip(ADVOCATES, advocates or (), strict=False)}
    row = conn.execute(
        """
        INSERT INTO council_verdicts (run_id, isin, as_of, action, conviction, dispersion,
            consensus, confidence, allocation_pct, advocate_gap, analysts_counted, weights,
            weights_used, inputs, advocates, rounds, mode, chair_status, cost_usd, at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 0, NULL, %s, %s, %s, %s, %s, 2, 'personal',
            'VALID', 0.5, %s) RETURNING id
        """,
        (
            run_id,
            isin,
            as_of,
            v.action,
            v.conviction,
            v.dispersion,
            v.consensus,
            v.confidence,
            v.analysts_counted,
            Jsonb(W),
            Jsonb(v.weights_used),
            Jsonb(inputs),
            Jsonb({a: adv.get(a) for a in ADVOCATES}),
            at,
        ),
    ).fetchone()
    assert row is not None
    return int(row[0])


def _close(conn: Conn, isin: str, d: date) -> float:
    row = conn.execute(
        "SELECT close_paise FROM daily_prices WHERE isin = %s AND trade_date = %s", (isin, d)
    ).fetchone()
    assert row is not None
    return float(row[0])


@pytest.fixture
def council_market(db: Conn) -> list[str]:
    isins = seed_market(db, per_industry=6)
    db.execute(
        "INSERT INTO benchmark_values (code, trade_date, value, is_approximate, method, source) "
        "SELECT 'NIFTY500_TRI', trade_date, close * 1.5, false, 'licensed', 'synthetic' "
        "FROM index_prices WHERE index_code = 'NIFTY 500'"
    )
    for d in DECISIONS:
        run_screen(db, d)
    return isins


def _settings(**track: Any) -> Settings:
    return Settings(_env_file=None, track_record={"min_names": 4} | track)


def test_forward_evaluation_end_to_end(db: Conn, council_market: list[str]) -> None:
    isins = council_market[:10]
    exits = (date(2026, 8, 31), date(2026, 9, 30), date(2026, 10, 30))
    for k, (e, d) in enumerate(zip(EVALS, DECISIONS, strict=True)):
        evening = datetime.combine(d, time(23, 30), tzinfo=IST)
        for i, isin in enumerate(isins):
            # C ranks exactly with the coming month's price move, so IC of C is 1.
            move = _close(db, isin, exits[k]) / _close(db, isin, e) - 1 if k < 3 else 0.0
            seed_verdict(db, isin, d, evening, max(-90.0, min(90.0, move * 500)), round1=-10.0 * i)
    # Noise that must not count:
    target = isins[0]
    late = seed_verdict(  # written after the October open
        db, target, DECISIONS[2], datetime.combine(EVALS[2], time(10, 0), tzinfo=IST), -95
    )
    stale = seed_verdict(db, isins[1], date(2026, 6, 1), datetime(2026, 6, 1, tzinfo=UTC), 80)
    insufficient = seed_verdict(  # newer but invalid: the older valid one counts
        db,
        isins[2],
        DECISIONS[1],
        datetime.combine(DECISIONS[1], time(23, 50), tzinfo=IST),
        0,
        insufficient=True,
    )

    settings = _settings()
    obs, baskets, last_day, approx = evaluate(db, settings)
    assert last_day == AS_OF and approx is False
    used = {o.verdict_id for o in obs}
    assert late not in used and insufficient not in used
    # The June verdict counts on 1 July (within 31 days of the 30 June close), never after.
    assert [o.eval_date for o in obs if o.verdict_id == stale] == [date(2026, 7, 1)]
    obs = [o for o in obs if o.eval_date != date(2026, 7, 1)]
    baskets = [b for b in baskets if b.eval_date != date(2026, 7, 1)]
    assert len(obs) == len(isins) * 4  # one per (ISIN, evaluation date)
    assert len({(o.isin, o.eval_date) for o in obs}) == len(obs)

    rep = build_report(obs, baskets, settings.track_record)
    by_date = {r["eval_date"]: r for r in rep["per_date"]}
    for e in EVALS[:3]:
        assert by_date[e.isoformat()]["1m"]["ic_c"] == pytest.approx(1.0)
    assert by_date[EVALS[3].isoformat()]["1m"]["scored"] == 0  # November not finished
    assert rep["date_count"]["counted"] == 3
    assert rep["date_count"]["pending"] == len(isins)
    assert rep["primary"]["1m"]["mean_ic_c"] == pytest.approx(1.0)
    assert rep["primary"]["3m"]["dates"] == 1  # only August's 3-month window has finished

    # S is the screen as of the previous close; unranked names have none.
    aug = [o for o in obs if o.eval_date == EVALS[0]]
    assert any(o.composite is not None for o in aug)

    # Ablations: every analyst said the same, so dropping one changes nothing; Round 1
    # ranked by list position instead; the advocates' votes shift C.
    o = aug[3]
    assert o.variants["drop_deep_reasoner"] == pytest.approx(o.conviction)
    assert o.variants["round1"] == pytest.approx(-30.0)
    # Advocates: 0.6 x 60 and 0.8 x (1 - 0.5) x -40 join five analysts at 0.7 x w.
    sum_v = sum(0.7 * w for w in W.values())
    expected = (sum_v * o.conviction + 0.6 * 60 + 0.4 * -40) / (sum_v + 0.6 + 0.4)
    assert o.variants["advocates_vote"] == pytest.approx(expected)

    # The council basket for August is the equal-weight net return of its BUY/ACCUMULATE.
    aug_b = next(b for b in baskets if b.eval_date == EVALS[0])
    buys = [x for x in aug if x.action in ("BUY", "ACCUMULATE")]
    assert aug_b.council_n == len(buys)
    if buys:
        expected_ret = sum(
            costs_of(settings).net(_close(db, x.isin, exits[0]) / _close(db, x.isin, EVALS[0]) - 1)
            for x in buys
        ) / len(buys)
        assert aug_b.council == pytest.approx(expected_ret)
    assert aug_b.top_n > 0 and aug_b.tri is not None

    # The stored run.
    run_id = run_track_record(db, settings, now=NOW)
    row = db.execute(
        "SELECT status, as_of, report FROM track_record_runs WHERE id = %s", (run_id,)
    ).fetchone()
    assert row is not None and row[0] == "done" and row[1] == AS_OF
    assert row[2]["date_count"]["counted"] == 3 and row[2]["benchmark_approximate"] is False
    n = db.execute(
        "SELECT count(*) FROM track_record_observations WHERE run_id = %s", (run_id,)
    ).fetchone()
    assert n == (len(obs) + 1,)  # plus the July observation


def test_track_record_with_no_verdicts_still_reports_the_bar(
    db: Conn, council_market: list[str]
) -> None:
    run_id = run_track_record(db, _settings(), now=NOW)
    report = db.execute("SELECT report FROM track_record_runs WHERE id = %s", (run_id,)).fetchone()
    assert report is not None
    dc = report[0]["date_count"]
    assert (dc["counted"], dc["bar"], dc["stage"]) == (0, 24, "collecting")


def test_track_record_without_a_tri_fails(db: Conn) -> None:
    with pytest.raises(ValueError, match="TRI"):
        run_track_record(db, _settings(), now=NOW)
    row = db.execute("SELECT status FROM track_record_runs").fetchone()
    assert row == ("failed",)


def test_variants_read_a_real_council_run(db: Conn) -> None:
    """The stored shapes from run_full: verdict inputs, advocates and audit rows."""
    isins = seed_market(db, per_industry=3)
    run_screen(db, AS_OF)
    s = Settings(
        _env_file=None,
        price_source="upstox",
        upstox_analytics_token="t",
        budget={"per_run_usd": 5, "per_day_usd": 60, "per_month_usd": 300},
    )
    run = run_full(db, StatelessAPI(), s, isins[0], AS_OF, now=lambda: NOW)
    row = db.execute(
        "SELECT conviction, inputs, weights, advocates FROM council_verdicts WHERE run_id = %s",
        (run.run_id,),
    ).fetchone()
    assert row is not None
    c, inputs, weights, advocates = row
    analysts = _analysts(inputs)
    assert len(analysts) == 5
    outputs, false_share = _members(db, [run.run_id])
    got = variant_scores(
        analysts,
        weights,
        {a: (advocates.get(a) or {}).get("round") for a in ADVOCATES},
        load_presets().agent_weights,
        outputs,
        false_share,
        run.run_id,
    )
    assert set(got) == {*(f"drop_{a}" for a in ANALYSTS), "advocates_vote", "round1"}
    assert got["advocates_vote"] is not None and got["round1"] is not None
    assert spearman([1, 2, 3], [1, 2, 3]) == pytest.approx(1.0)
    assert c is not None


def test_cli_prints_the_track_record(
    db: Conn,
    schema_url: str,
    council_market: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
) -> None:
    from services.backtest import __main__ as cli

    monkeypatch.setattr(
        cli, "get_settings", lambda: Settings(_env_file=None, database_url=schema_url)
    )
    cli.main(["track-record"])
    out = capsys.readouterr().out
    assert "0 observations" in out
    assert "dates counted 0 of 24 (collecting): Too few dates for any reading." in out
    assert "mean IC of C n/a" in out


def test_a_verdict_counts_on_one_evaluation_date_only(db: Conn, council_market: list[str]) -> None:
    """30 Sep is under 31 days before 30 Oct, so without the previous-decision bound the
    same verdict would count on 1 Oct and again on 2 Nov (found by a full-size timing run)."""
    once = council_market[0]
    vid = seed_verdict(
        db, once, DECISIONS[2], datetime.combine(DECISIONS[2], time(23, 30), tzinfo=IST), 40
    )
    assert [r[0] for r in verdicts_for(db, EVALS[3], DECISIONS[3], 31)] == [vid]  # the old rule
    assert verdicts_for(db, EVALS[3], DECISIONS[3], 31, DECISIONS[2]) == []
    obs, _, _, _ = evaluate(db, _settings())
    assert [o.eval_date for o in obs if o.verdict_id == vid] == [EVALS[2]]
