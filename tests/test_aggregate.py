"""aggregate.py (SPEC sections 7 and 13): the three worked examples to 2 decimals, the
edge cases, the band boundaries, and 100% line coverage."""

import math
from datetime import date
from typing import Any

import pytest

from services.council.aggregate import (
    AllocationParams,
    AnalystInput,
    ablation_conviction,
    action_for,
    advocate_gap,
    aggregate,
    allocation_pct,
    flip_points,
)
from services.council.schemas import ANALYSTS
from services.factors.definitions import load_presets

AS_OF = date(2026, 11, 20)
ISIN = "INE000X01010"
WEIGHTS = {
    "deep_reasoner": 1.5,
    "news_catalyst": 1.0,
    "company_peers": 1.0,
    "industry_macro": 1.0,
    "management_governance": 1.5,
}
EQUAL: dict[str, float] = dict.fromkeys(ANALYSTS, 1.0)
ADVOCATES = {"risk_on": 70, "capital_preserver": -20}
SIGMA = 0.32


def example1(**over: dict[str, Any]) -> list[AnalystInput]:
    rows = {
        "deep_reasoner": (35, 0.65),
        "news_catalyst": (50, 0.50),
        "company_peers": (40, 0.70),
        "industry_macro": (25, 0.60),
        "management_governance": (10, 0.80),
    }
    out = []
    for agent, (score, conf) in rows.items():
        extra = over.get(agent, {})
        out.append(AnalystInput(agent, score, conf, **extra))  # type: ignore[arg-type]
    return out


def r2(x: float | None) -> float:
    assert x is not None
    return round(x, 2)


def test_default_preset_weights_match_the_worked_examples() -> None:
    weights = load_presets().agent_weights
    assert {a: weights[a] for a in ANALYSTS} == WEIGHTS


def test_worked_example_1() -> None:
    v = aggregate(ISIN, AS_OF, example1(), WEIGHTS, advocates=ADVOCATES, sigma_stock=SIGMA)
    assert (
        r2(v.conviction),
        r2(v.dispersion),
        round(v.consensus or 0, 3),
        round(v.confidence or 0, 3),
    ) == (28.71, 14.03, 0.860, 0.570)
    assert v.action == "ACCUMULATE"
    assert r2(v.allocation_pct) == 1.12
    assert v.advocate_gap == 90
    assert v.analysts_counted == 5
    assert sum(v.weights_used.values()) == pytest.approx(3.975)
    assert v.weights_used["deep_reasoner"] == pytest.approx(0.975)


def test_worked_example_2_verifier_penalty_on_news() -> None:
    inputs = example1(news_catalyst={"false_share": 0.25})
    v = aggregate(ISIN, AS_OF, inputs, WEIGHTS, advocates=ADVOCATES, sigma_stock=SIGMA)
    assert v.weights_used["news_catalyst"] == pytest.approx(0.375)
    assert (
        r2(v.conviction),
        r2(v.dispersion),
        round(v.consensus or 0, 3),
        round(v.confidence or 0, 3),
    ) == (28.02, 13.72, 0.863, 0.554)
    assert v.action == "ACCUMULATE" and r2(v.allocation_pct) == 1.09


def test_worked_example_3_management_dropped() -> None:
    inputs = example1(management_governance={"false_share": 0.6})
    v = aggregate(ISIN, AS_OF, inputs, WEIGHTS, advocates=ADVOCATES, sigma_stock=SIGMA)
    assert sum(v.weights_used.values()) == pytest.approx(2.775)
    assert v.weights_used["management_governance"] == 0
    assert (
        r2(v.conviction),
        r2(v.dispersion),
        round(v.consensus or 0, 3),
        round(v.confidence or 0, 3),
    ) == (36.80, 8.08, 0.919, 0.425)
    assert v.action == "ACCUMULATE" and r2(v.allocation_pct) == 1.44
    assert v.analysts_counted == 4


def test_verifier_penalty_always_lowers_confidence() -> None:
    base = aggregate(ISIN, AS_OF, example1(), WEIGHTS)
    for f in (0.1, 0.25, 0.5):
        hit = aggregate(ISIN, AS_OF, example1(company_peers={"false_share": f}), WEIGHTS)
        assert (hit.confidence or 0) < (base.confidence or 0)


def test_exactly_half_false_still_counts() -> None:
    v = aggregate(ISIN, AS_OF, example1(news_catalyst={"false_share": 0.5}), WEIGHTS)
    assert v.weights_used["news_catalyst"] == pytest.approx(0.25)


# --- SPEC edge cases ----------------------------------------------------------------------


def _all(score: float, weights: dict[str, float] = WEIGHTS) -> list[AnalystInput]:
    return [AnalystInput(a, score, 0.7) for a in ANALYSTS]


def test_all_analysts_at_plus_60_is_buy() -> None:
    v = aggregate(ISIN, AS_OF, _all(60), WEIGHTS, sigma_stock=0.25)
    assert (r2(v.conviction), v.dispersion, v.consensus, v.action) == (60.0, 0.0, 1.0, "BUY")
    assert r2(v.allocation_pct) == 3.0  # 5% x 0.60 x 25/25


def test_all_analysts_at_minus_60_is_avoid() -> None:
    v = aggregate(ISIN, AS_OF, _all(-60), WEIGHTS, sigma_stock=0.25)
    assert (r2(v.conviction), v.consensus, v.action) == (-60.0, 1.0, "AVOID")
    assert v.allocation_pct == 0


def test_split_council_is_no_consensus() -> None:
    scores = dict(zip(ANALYSTS, (100, 100, 100, -100, -100), strict=True))
    inputs = [AnalystInput(a, s, 0.8) for a, s in scores.items()]
    v = aggregate(ISIN, AS_OF, inputs, EQUAL, sigma_stock=0.25)
    assert (r2(v.conviction), r2(v.dispersion)) == (20.0, 97.98)
    assert v.action == "NO CONSENSUS" and v.allocation_pct == 0


def test_two_valid_analysts_is_insufficient_evidence() -> None:
    inputs = [
        AnalystInput("deep_reasoner", 80, 0.9),
        AnalystInput("news_catalyst", 70, 0.9),
        AnalystInput("company_peers", 60, 0.9, valid=False),
        AnalystInput("industry_macro", 60, 0.0),  # zero confidence: v = 0
        AnalystInput("management_governance", 60, 0.9, false_share=0.75),
    ]
    v = aggregate(ISIN, AS_OF, inputs, WEIGHTS, advocates=ADVOCATES, sigma_stock=0.2)
    assert v.action == "INSUFFICIENT EVIDENCE" and v.analysts_counted == 2
    assert (v.conviction, v.dispersion, v.consensus, v.confidence) == (None,) * 4
    assert v.allocation_pct == 0 and v.advocate_gap == 90


def test_missing_analysts_count_as_zero_but_keep_their_weight() -> None:
    three = example1()[:3]
    v = aggregate(ISIN, AS_OF, three, WEIGHTS)
    assert v.analysts_counted == 3 and v.weights_used["management_governance"] == 0
    assert v.confidence == pytest.approx((v.consensus or 0) * (0.975 + 0.5 + 0.7) / 6.0)
    assert aggregate(ISIN, AS_OF, [], WEIGHTS).action == "INSUFFICIENT EVIDENCE"


@pytest.mark.parametrize(
    "advocates",
    [
        {"risk_on": 100, "capital_preserver": -100},
        {"risk_on": -100, "capital_preserver": 100},
        None,
    ],
)
def test_advocates_change_nothing_but_the_gap(advocates: dict[str, float] | None) -> None:
    base = aggregate(ISIN, AS_OF, example1(), WEIGHTS, sigma_stock=SIGMA)
    with_adv = aggregate(ISIN, AS_OF, example1(), WEIGHTS, advocates=advocates, sigma_stock=SIGMA)
    assert with_adv.model_dump(exclude={"advocate_gap"}) == base.model_dump(
        exclude={"advocate_gap"}
    )
    assert advocate_gap({"risk_on": 10}) is None


def test_advocates_are_refused_as_analysts() -> None:
    with pytest.raises(ValueError, match="advocates never enter"):
        aggregate(ISIN, AS_OF, [AnalystInput("risk_on", 90, 1.0)], WEIGHTS)


@pytest.mark.parametrize(
    ("inputs", "weights", "message"),
    [
        ([AnalystInput("deep_reasoner", 1, 0.5)] * 2, WEIGHTS, "twice"),
        ([AnalystInput("deep_reasoner", 101, 0.5)], WEIGHTS, "score"),
        ([AnalystInput("deep_reasoner", 1, 1.5)], WEIGHTS, "confidence"),
        ([AnalystInput("deep_reasoner", 1, 0.5, false_share=-0.1)], WEIGHTS, "false share"),
        ([], {"deep_reasoner": 1.0}, "no weight"),
        ([], WEIGHTS | {"news_catalyst": 0.0}, "positive"),
    ],
)
def test_bad_inputs_are_refused(
    inputs: list[AnalystInput], weights: dict[str, float], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        aggregate(ISIN, AS_OF, inputs, weights)


def test_aggregate_is_deterministic_and_order_free() -> None:
    a = aggregate(ISIN, AS_OF, example1(), WEIGHTS, sigma_stock=SIGMA)
    b = aggregate(ISIN, AS_OF, list(reversed(example1())), WEIGHTS, sigma_stock=SIGMA)
    assert a == b


# --- Bands and allocation -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("c", "k", "action"),
    [
        (40, 0.6, "BUY"),
        (40, 0.59, "ACCUMULATE"),
        (39.99, 0.9, "ACCUMULATE"),
        (15, 0.9, "ACCUMULATE"),
        (14.99, 0.9, "HOLD"),
        (-14.99, 0.9, "HOLD"),
        (-15, 0.9, "REDUCE"),
        (-39.99, 0.9, "REDUCE"),
        (-40, 0.6, "AVOID"),
        (-40, 0.59, "REDUCE"),
        (90, 0.4999, "NO CONSENSUS"),
        (0, 0.5, "HOLD"),
    ],
)
def test_action_bands(c: float, k: float, action: str) -> None:
    assert action_for(c, k) == action


def test_allocation_rules() -> None:
    p = AllocationParams()
    assert allocation_pct("BUY", 100, 0.05, p) == 8.0  # capped
    assert allocation_pct("ACCUMULATE", 20, None, p) == 0.0  # no volatility, no size
    assert allocation_pct("ACCUMULATE", 20, 0.0, p) == 0.0
    assert allocation_pct("HOLD", 10, 0.25, p) == 0.0
    assert allocation_pct("BUY", 60, 0.25, AllocationParams(base_pct=10)) == pytest.approx(6.0)


def test_publish_mode_never_sizes_a_position() -> None:
    v = aggregate(ISIN, AS_OF, _all(60), WEIGHTS, sigma_stock=0.25, mode="publish")
    assert v.action == "BUY" and v.allocation_pct == 0


@pytest.mark.parametrize(
    ("c", "k", "flips"),
    [
        (-5.0, 0.85, [("up", 15.0, "ACCUMULATE"), ("down", -15.0, "REDUCE")]),
        (28.71, 0.86, [("up", 40.0, "BUY"), ("down", 15.0, "HOLD")]),
        (15.0, 0.9, [("up", 40.0, "BUY"), ("down", 15.0, "HOLD")]),  # on the edge
        (-15.0, 0.9, [("up", -15.0, "HOLD"), ("down", -40.0, "AVOID")]),
        (50.0, 0.55, [("down", 15.0, "HOLD")]),  # ACCUMULATE: K too low for BUY
        (-50.0, 0.55, [("up", -15.0, "HOLD")]),  # REDUCE: K too low for AVOID
        (-50.0, 0.7, [("up", -40.0, "REDUCE")]),
        (60.0, 0.4, []),  # NO CONSENSUS: no C flips it
    ],
)
def test_flip_points(c: float, k: float, flips: list[tuple[str, float, str]]) -> None:
    got = flip_points(c, k)
    assert [(f.direction, f.at, f.action) for f in got] == flips
    for f in got:  # each flip agrees with the bands just past the edge
        step = math.inf if f.direction == "up" else -math.inf
        probe = f.at if action_for(f.at, k) == f.action else math.nextafter(f.at, step)
        assert action_for(probe, k) == f.action != action_for(c, k)


# --- Phase 7 ablations ------------------------------------------------------------------

ADVOCATE_WEIGHTS = {"risk_on": 1.0, "capital_preserver": 1.0}


def test_ablation_conviction_matches_aggregate_over_all_five() -> None:
    full = aggregate(ISIN, AS_OF, example1(), WEIGHTS)
    assert ablation_conviction(example1(), WEIGHTS) == full.conviction
    assert r2(ablation_conviction(example1(), WEIGHTS)) == 28.71


def test_ablation_conviction_drop_one_and_advocates_voting() -> None:
    # Example 1 without News: (34.125 + 28 + 15 + 12) / (0.975 + 0.7 + 0.6 + 1.2).
    dropped = [a for a in example1() if a.agent_id != "news_catalyst"]
    assert r2(ablation_conviction(dropped, WEIGHTS)) == 25.65
    # Advocates voting: + 0.6 x 70 and + 0.7 x -20 over sum(v) 3.975 + 0.6 + 0.7.
    with_adv = [
        *example1(),
        AnalystInput("risk_on", 70, 0.60),
        AnalystInput("capital_preserver", -20, 0.70),
    ]
    assert r2(ablation_conviction(with_adv, WEIGHTS | ADVOCATE_WEIGHTS)) == 26.94
    # The verifier penalty applies the same way: f > 0.5 drops the member.
    penalised = example1(management_governance={"false_share": 0.6})
    assert r2(ablation_conviction(penalised, WEIGHTS)) == 36.80


def test_ablation_conviction_needs_three_members() -> None:
    two = example1()[:2]
    assert ablation_conviction(two, WEIGHTS) is None
    keep = ("deep_reasoner", "news_catalyst")
    invalid = [
        AnalystInput(a.agent_id, a.score, a.confidence, valid=a.agent_id in keep)
        for a in example1()
    ]
    assert ablation_conviction(invalid, WEIGHTS) is None


def test_ablation_conviction_rejects_bad_input() -> None:
    with pytest.raises(ValueError, match="twice"):
        ablation_conviction([*example1(), AnalystInput("news_catalyst", 1, 0.5)], WEIGHTS)
    with pytest.raises(ValueError, match="no weight for risk_on"):
        ablation_conviction([*example1(), AnalystInput("risk_on", 1, 0.5)], WEIGHTS)
    with pytest.raises(ValueError, match="positive"):
        ablation_conviction(example1(), WEIGHTS | {"news_catalyst": 0.0})
    with pytest.raises(ValueError, match="outside"):
        ablation_conviction([AnalystInput("risk_on", 101, 0.5)], ADVOCATE_WEIGHTS)
