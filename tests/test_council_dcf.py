"""Deep Reasoner valuation tools (SPEC section 6, rule 5): closed-form checks, bounds, and
the validator rules that make DCF numbers come only from these tools."""

from typing import Any

import pytest

from services.council.schemas import OpinionOut
from services.council.tools.dcf import (
    REVERSE_DCF,
    REVERSE_PB,
    SCENARIOS,
    TOOL_DEFINITIONS,
    DcfTools,
    present_value,
)
from services.council.validator import PackIndex, Sources, dcf_possible, validate

PACK = {
    "price.mcap_cr": 1300.0,
    "financials.annual.FY26.fcf_cr": 100.0,
    "financials.annual.FY26.pat_cr": 120.0,
    "financials.annual.FY25.fcf_cr": -40.0,
    "factors.values.pb": 3.0,
    "factors.values.roe": 18.0,
}
BASE = {
    "cash_flow_field": "financials.annual.FY26.fcf_cr",
    "market_value_field": "price.mcap_cr",
    "cost_of_equity_pct": 12.0,
    "terminal_growth_pct": 4.0,
    "years": 10,
}


def tools() -> DcfTools:
    return DcfTools(dict(PACK))


def test_present_value_by_hand() -> None:
    # CF 100 growing 10% for 3 years at 10%: each year is worth 100 today, and the
    # terminal value is 133.1 / 0.1 discounted 3 years = 1000.
    assert present_value(100, 0.10, 0.10, 0.0, 3) == pytest.approx(1300)


def test_gordon_identity() -> None:
    """Growing at the terminal rate throughout, PV = CF0 (1+g) / (r - g)."""
    assert present_value(100, 0.04, 0.12, 0.04, 10) == pytest.approx(100 * 1.04 / 0.08)


def test_reverse_dcf_recovers_the_growth() -> None:
    t = tools()
    t.values["price.mcap_cr"] = 100 * 1.04 / 0.08
    r = t.run(REVERSE_DCF, BASE)
    assert r.error is None and r.id == "dcf_1"
    assert r.outputs["implied_growth_pct"] == pytest.approx(4.0, abs=1e-6)
    t.values["price.mcap_cr"] = present_value(100, 0.15, 0.12, 0.04, 10)
    r2 = t.run(REVERSE_DCF, BASE)
    assert r2.id == "dcf_2" and r2.outputs["implied_growth_pct"] == pytest.approx(15, abs=1e-6)
    assert r2.facts == {
        "financials.annual.FY26.fcf_cr": 100.0,
        "price.mcap_cr": t.values["price.mcap_cr"],
    }
    assert r2.assumptions == {"cost_of_equity_pct": 12.0, "terminal_growth_pct": 4.0, "years": 10.0}


def test_scenarios_value_and_probability_weight() -> None:
    req = BASE | {
        "scenarios": [
            {"name": "bear", "probability": 0.25, "growth_pct": 0.0},
            {"name": "base", "probability": 0.5, "growth_pct": 10.0},
            {"name": "bull", "probability": 0.25, "growth_pct": 20.0},
        ]
    }
    r = tools().run(SCENARIOS, req)
    assert r.error is None
    values = {
        n: present_value(100, g / 100, 0.12, 0.04, 10)
        for n, g in (("bear", 0), ("base", 10), ("bull", 20))
    }
    for n, v in values.items():
        assert r.outputs[f"{n}_value_cr"] == pytest.approx(v)
        assert r.outputs[f"{n}_upside_pct"] == pytest.approx((v / 1300 - 1) * 100)
    expected = 0.25 * values["bear"] + 0.5 * values["base"] + 0.25 * values["bull"]
    assert r.outputs["expected_value_cr"] == pytest.approx(expected)
    assert r.headline == pytest.approx((expected / 1300 - 1) * 100)
    assert r.assumptions["base_probability"] == 0.5


def test_reverse_pb() -> None:
    r = tools().run(
        REVERSE_PB,
        {
            "pb_field": "factors.values.pb",
            "roe_field": "factors.values.roe",
            "cost_of_equity_pct": 12,
        },
    )
    # (12 x 3 - 18) / (3 - 1) = 9, and (18 - 9) / (12 - 9) = 3 checks back.
    assert r.outputs == {"implied_growth_pct": 9.0, "roe_minus_cost_of_equity_pp": 6.0}


@pytest.mark.parametrize(
    ("tool", "change", "message"),
    [
        (REVERSE_DCF, {"cost_of_equity_pct": 30}, "outside 6 to 25"),
        (REVERSE_DCF, {"terminal_growth_pct": 9}, "outside 0 to 8"),
        (REVERSE_DCF, {"cost_of_equity_pct": 7, "terminal_growth_pct": 6.5}, "at least 1 point"),
        (REVERSE_DCF, {"years": 2}, "years"),
        (REVERSE_DCF, {"years": True}, "years"),
        (REVERSE_DCF, {"years": 7.5}, "years"),
        (REVERSE_DCF, {"cost_of_equity_pct": "12"}, "must be a number"),
        (REVERSE_DCF, {"cash_flow_field": "financials.annual.FY25.fcf_cr"}, "positive"),
        (REVERSE_DCF, {"cash_flow_field": "made.up.field"}, "not a numeric data-pack field"),
        (REVERSE_DCF, {"market_value_field": 1300}, "not a numeric data-pack field"),
        (SCENARIOS, {"scenarios": []}, "exactly one bull"),
        (
            SCENARIOS,
            {
                "scenarios": [
                    {"name": n, "probability": 0.3, "growth_pct": 5}
                    for n in ("bull", "base", "bear")
                ]
            },
            "sum to 0.9000",
        ),
        (
            SCENARIOS,
            {
                "scenarios": [
                    {"name": n, "probability": 1 / 3, "growth_pct": 90}
                    for n in ("bull", "base", "bear")
                ]
            },
            "outside -30 to 60",
        ),
        (REVERSE_PB, {"cost_of_equity_pct": 20}, "growth at or above"),  # ROE 18 <= 20
        (REVERSE_PB, {"cost_of_equity_pct": 40}, "outside 6 to 25"),
        ("npv", {}, "unknown tool"),
    ],
)
def test_bad_requests_are_refused(tool: str, change: dict[str, Any], message: str) -> None:
    t = tools()
    base: dict[str, Any] = (
        {
            "pb_field": "factors.values.pb",
            "roe_field": "factors.values.roe",
            "cost_of_equity_pct": 12,
        }
        if tool == REVERSE_PB
        else dict(BASE)
    )
    r = t.run(tool, base | change)
    assert r.id is None and r.error is not None and message in r.error, r.error
    assert t.results == {}
    assert '"error"' in r.tool_result()


def test_solver_limits() -> None:
    t = tools()
    t.values["price.mcap_cr"] = 10_000_000.0
    assert "above 100%" in (t.run(REVERSE_DCF, BASE).error or "")
    t.values["price.mcap_cr"] = 1.0
    assert "falling faster" in (t.run(REVERSE_DCF, BASE).error or "")
    t.values["factors.values.pb"] = 1.005
    req = {
        "pb_field": "factors.values.pb",
        "roe_field": "factors.values.roe",
        "cost_of_equity_pct": 12,
    }
    assert "undefined" in (t.run(REVERSE_PB, req).error or "")
    t.values["factors.values.pb"] = -1.0
    assert "positive" in (t.run(REVERSE_PB, req).error or "")
    t.values["price.mcap_cr"] = 0.0
    assert "market value" in (t.run(REVERSE_DCF, BASE).error or "")


def test_tool_definitions_are_strict() -> None:
    def closed(schema: dict[str, Any]) -> None:
        if schema.get("type") == "object":
            assert schema["additionalProperties"] is False
            assert sorted(schema["required"]) == sorted(schema["properties"])
            for sub in schema["properties"].values():
                closed(sub)
        if schema.get("type") == "array":
            closed(schema["items"])

    assert [d["name"] for d in TOOL_DEFINITIONS] == [REVERSE_DCF, SCENARIOS, REVERSE_PB]
    for d in TOOL_DEFINITIONS:
        assert d["strict"] is True
        closed(d["input_schema"])


def test_results_cite_facts_assumptions_and_outputs() -> None:
    t = tools()
    r = t.run(REVERSE_DCF, BASE)
    assert t.results["dcf_1"] == r.numbers()
    assert 100.0 in r.numbers() and 12.0 in r.numbers()
    assert '"facts"' in r.tool_result() and '"assumptions"' in r.tool_result()


# --- Validator rule 5 ---------------------------------------------------------------------


def deep(
    key_points: list[dict[str, Any]],
    scenarios: list[dict[str, Any]] | None = None,
    thesis: str = "The price asks for more growth than most companies deliver.",
) -> OpinionOut:
    return OpinionOut.model_validate(
        {
            "score": -20,
            "stance": "REDUCE",
            "confidence": 0.6,
            "horizon_months": 24,
            "thesis": thesis,
            "key_points": key_points,
            "risks": ["Growth surprises upward"],
            "would_change_my_mind": ["Free cash flow compounding above the implied rate"],
            "data_gaps": [],
            "scenarios": scenarios
            if scenarios is not None
            else [
                {"name": "bull", "probability": 0.2, "thesis": "Growth holds up."},
                {"name": "base", "probability": 0.5, "thesis": "Growth slows."},
                {"name": "bear", "probability": 0.3, "thesis": "Margins compress."},
            ],
        }
    )


def check(out: OpinionOut, calcs: dict[str, Any], pack: dict[str, float] = PACK) -> list[str]:
    index = PackIndex(pack, {}, frozenset())
    return validate(
        out, agent_id="deep_reasoner", pack=index, calcs=calcs, sources=Sources()
    ).errors


def test_deep_reasoner_must_cite_a_valuation_result() -> None:
    t = tools()
    r = t.run(REVERSE_DCF, BASE)
    growth = r.outputs["implied_growth_pct"]
    claim = f"The price implies {growth:.1f}% annual cash-flow growth for 10 years"
    no_dcf = deep(
        [
            {
                "claim": "Free cash flow is positive",
                "direction": "0",
                "evidence": [{"type": "data", "field": "financials.annual.FY26.fcf_cr"}],
            }
        ]
    )
    assert any("valuation-tool result" in e for e in check(no_dcf, t.results))
    with_dcf = deep(
        [{"claim": claim, "direction": "-", "evidence": [{"type": "calc", "id": "dcf_1"}]}]
    )
    assert check(with_dcf, t.results) == []
    # An assumption cited through the tool is supported too (the verifier judges framing).
    at_coe = deep(
        [
            {
                "claim": claim + " at a 12% cost of equity",
                "direction": "-",
                "evidence": [{"type": "calc", "id": "dcf_1"}],
            }
        ]
    )
    assert check(at_coe, t.results) == []


def test_no_valuation_inputs_no_dcf_requirement() -> None:
    bare = {"financials.annual.FY26.revenue_cr": 500.0}
    assert not dcf_possible(PackIndex(bare, {}, frozenset()))
    assert dcf_possible(PackIndex(PACK, {}, frozenset()))
    out = deep(
        [
            {
                "claim": "Revenue was 500 crore in FY26",
                "direction": "0",
                "evidence": [{"type": "data", "field": "financials.annual.FY26.revenue_cr"}],
            }
        ]
    )
    assert check(out, {}, bare) == []


def test_scenario_theses_are_checked() -> None:
    t = tools()
    t.run(REVERSE_DCF, BASE)
    kp = [
        {
            "claim": "Valuation leaves little room",
            "direction": "-",
            "evidence": [{"type": "calc", "id": "dcf_1"}],
        }
    ]
    planted = deep(
        kp,
        [
            {"name": "bull", "probability": 0.2, "thesis": "Growth of 37% a year continues."},
            {"name": "base", "probability": 0.5, "thesis": "Growth slows; 50% probability."},
            {"name": "bear", "probability": 0.3, "thesis": "Margins compress."},
        ],
    )
    errors = check(planted, t.results)
    assert len(errors) == 1 and "bull scenario" in errors[0] and "'37%'" in errors[0]


def test_scenario_probabilities_must_sum_to_one() -> None:
    t = tools()
    t.run(REVERSE_DCF, BASE)
    kp = [
        {
            "claim": "Valuation is demanding",
            "direction": "-",
            "evidence": [{"type": "calc", "id": "dcf_1"}],
        }
    ]
    bad = deep(
        kp, [{"name": n, "probability": 0.3, "thesis": "x"} for n in ("bull", "base", "bear")]
    )
    assert any("sum to 0.9000" in e for e in check(bad, t.results))
