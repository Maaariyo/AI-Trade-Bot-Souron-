"""Validator (SPEC section 6, rules 1-5) and the calc tool.

The SPEC testing bar: of 30 hand-written valid claims at least 28 pass, and
all 30 planted fakes are rejected. Phase 3 also requires: a planted number is
rejected; "Met 4 of 7 margin targets since FY22" with pack evidence passes;
a derived percentage passes only with a calc reference.
"""

from typing import Any

import pytest

from services.council.schemas import OpinionOut, stance_for
from services.council.tools.calc import Calculator
from services.council.validator import PackIndex, Sources, find_numbers, validate

NUMBERS = {
    "mgmt.guidance.margin_targets": 7.0,
    "mgmt.guidance.margin_hits": 4.0,
    "mgmt.guidance.revenue_targets": 5.0,
    "mgmt.guidance.revenue_hits": 3.0,
    "mgmt.guidance.targets": 12.0,
    "mgmt.guidance.hits": 7.0,
    "mgmt.guidance.human_reviewed": 2.0,
    "financials.annual.FY25.revenue_cr": 12345.67,
    "financials.annual.FY24.revenue_cr": 11000.0,
    "financials.annual.FY25.pat_cr": 1520.4,
    "financials.annual.FY25.ebitda_margin_pct": 18.42,
    "financials.annual.FY24.ebitda_margin_pct": 17.1,
    "shareholding.Q2FY26.promoter_pct": 52.35,
    "factors.percentile.roe": 81.0,
}
TEXTS = {"filings.f1.title": "Board approves capex of Rs 450 crore for new plant"}
PACK_URL = "https://www.bseindia.com/xml-data/corpfiling/AttachLive/abc.pdf"
SOURCE_URL = "https://ir.example.com/q2-results"
PACK = PackIndex(NUMBERS, TEXTS, frozenset({PACK_URL.lower()}))


def _calcs() -> dict[str, float]:
    calc = Calculator(NUMBERS)
    calc.evaluate("ratio(mgmt.guidance.margin_hits, mgmt.guidance.margin_targets) * 100")
    calc.evaluate(
        "pct_change(financials.annual.FY24.revenue_cr, financials.annual.FY25.revenue_cr)"
    )
    return calc.results


def _sources() -> Sources:
    s = Sources()
    s.add(SOURCE_URL, "Revenue for Q2 rose 14.2% to ₹3,210 crore on strong volumes")
    return s


def d(path: str) -> dict[str, str]:
    return {"type": "data", "field": path}


def c(cid: str) -> dict[str, str]:
    return {"type": "calc", "id": cid}


def u(url: str) -> dict[str, str]:
    return {"type": "url", "url": url}


G = "mgmt.guidance."
REV25, REV24 = "financials.annual.FY25.revenue_cr", "financials.annual.FY24.revenue_cr"
PAT, M25, M24 = (
    "financials.annual.FY25.pat_cr",
    "financials.annual.FY25.ebitda_margin_pct",
    "financials.annual.FY24.ebitda_margin_pct",
)
PROM = "shareholding.Q2FY26.promoter_pct"


def opinion(**over: Any) -> OpinionOut:
    base: dict[str, Any] = {
        "score": 10,
        "stance": "HOLD",
        "confidence": 0.8,
        "horizon_months": 12,
        "thesis": "Delivery on guidance is mixed; governance shows no red flags in the pack.",
        "key_points": [],
        "risks": ["Margin guidance slips again"],
        "would_change_my_mind": ["Two more quarters of hitting margin guidance"],
        "data_gaps": [],
    }
    base.update(over)
    return OpinionOut.model_validate(base)


def check(claim: str, evidence: list[dict[str, str]], **over: Any) -> list[str]:
    out = opinion(key_points=[{"claim": claim, "direction": "-", "evidence": evidence}], **over)
    return validate(
        out, agent_id="management_governance", pack=PACK, calcs=_calcs(), sources=_sources()
    ).errors


# --- Phase 3 done-when ---------------------------------------------------------------------


def test_met_4_of_7_since_fy22_with_pack_evidence_passes() -> None:
    claim = "Met 4 of 7 margin targets since FY22"
    assert check(claim, [d(G + "margin_hits"), d(G + "margin_targets")]) == []


def test_planted_fake_number_is_rejected() -> None:
    errors = check(
        "Met 5 of 7 margin targets since FY22", [d(G + "margin_hits"), d(G + "margin_targets")]
    )
    assert len(errors) == 1 and "'5'" in errors[0]


def test_derived_percentage_needs_a_calc_reference() -> None:
    claim = "Delivered 57.1% of margin targets since FY22"
    assert check(claim, [d(G + "margin_hits"), d(G + "margin_targets")]) != []
    assert check(claim, [d(G + "margin_hits"), d(G + "margin_targets"), c("calc_1")]) == []


# --- SPEC bar: 30 valid claims, 30 planted fakes ---------------------------------------------

VALID: list[tuple[str, list[dict[str, str]]]] = [
    ("Met 4 of 7 margin targets since FY22", [d(G + "margin_hits"), d(G + "margin_targets")]),
    ("Delivered 57.1% of margin targets", [c("calc_1")]),
    ("Revenue grew 12.2% in FY25", [c("calc_2")]),
    ("FY25 revenue was ₹12,345.7 crore", [d(REV25)]),
    ("Revenue of ₹12,346 crore in FY25", [d(REV25)]),
    ("PAT of ₹1,520 crore in FY25", [d(PAT)]),
    ("EBITDA margin was 18.4% in FY25, up from 17.1% in FY24", [d(M25), d(M24)]),
    ("Promoters hold 52.35% as of Q2FY26", [d(PROM)]),
    ("Board approved capex of Rs 450 crore", [d("filings.f1.title")]),
    ("Board approved ₹450 crore of capex", [d("filings.f1")]),
    ("Q2 revenue rose 14.2% according to the company", [u(SOURCE_URL)]),
    ("Q2 revenue was ₹3,210 crore", [u(SOURCE_URL)]),
    ("Met 7 of 12 targets over 3-5 years", [d(G + "hits"), d(G + "targets")]),
    ("ROE sits at the 81st percentile of its industry", [d("factors.percentile.roe")]),
    ("Revenue crossed ₹123.5 bn in FY25", [d(REV25)]),
    ("Met 3 of 5 revenue targets since FY2022", [d(G + "revenue_hits"), d(G + "revenue_targets")]),
    ("12 targets given, 2 of them human-reviewed", [d("mgmt.guidance")]),
    ("Promoter stake held at 52.35% over 12 months", [d(PROM)]),
    ("No pledge data is available", []),
    ("Margin improved in Q2FY26 against Q2FY25", []),
    ("Met 4 of 7 margin targets", [d("mgmt.guidance")]),
    ("Revenue up 12.23% between FY24 and FY25", [c("calc_2")]),
    ("On 18 Nov 2026 the scorecard showed 4 of 7 margin targets met", [d("mgmt.guidance")]),
    ("FY25 PAT ₹1,520.4 cr", [d(PAT)]),
    ("PAT of ₹1,52,040 lakh in FY25", [d(PAT)]),
    ("Revenue of ₹123,456.7 million in FY25", [d(REV25)]),
    ("A 57% hit rate on margin guidance", [c("calc_1")]),
    ("EBITDA margin of 18.42% in FY2024-25", [d(M25)]),
    ("Promoters own over half the company (52.4%)", [d(PROM)]),
    (f"Q2 revenue rose 14.2%, per {SOURCE_URL}", [u(SOURCE_URL)]),
]

FAKES: list[tuple[str, list[dict[str, str]]]] = [
    ("Met 5 of 7 margin targets since FY22", [d(G + "margin_hits"), d(G + "margin_targets")]),
    ("Delivered 57.1% of margin targets", [d(G + "margin_hits"), d(G + "margin_targets")]),
    ("Revenue grew 15% in FY25", [d(REV25), d(REV24)]),
    ("FY25 revenue was ₹13,000 crore", [d(REV25)]),
    ("PAT of ₹1,600 crore", [d(PAT)]),
    ("EBITDA margin of 19.5%", [d(M25)]),
    ("Promoters hold 55%", [d(PROM)]),
    ("Capex of ₹500 crore approved", [d("filings.f1.title")]),
    ("Q2 revenue rose 16% according to the company", [u(SOURCE_URL)]),
    ("Revenue grew 12.2%", [c("calc_9")]),
    ("Revenue grew 12.2%", []),
    ("Met 4 of 7 margin targets", [d(REV25)]),
    ("Revenue of ₹12,345 crore", [d("financials.annual.FY26.revenue_cr")]),
    ("Q2 revenue was ₹3,210 crore", [u("https://other.example.com/x")]),
    ("Order book of ₹25,000 crore", []),
    ("ROE of 22%", [d("factors.percentile.roe")]),
    ("Margins expanded 120 bps", [d(M25), d(M24)]),
    ("Met 4 of 8 margin targets", [d(G + "margin_hits"), d(G + "margin_targets")]),
    ("Revenue of ₹1.5 lakh crore", [d(REV25)]),
    ("PAT rose 25% in FY25", [d(PAT)]),
    ("Market share of 31%", []),
    ("Revenue grew 12.2%, per the filing", [u(PACK_URL)]),
    ("Dividend payout of 35%", [d(PAT)]),
    ("Promoter pledge at 4.5%", [d(PROM)]),
    ("Met 4 of 7 margin targets", [u(SOURCE_URL)]),
    ("Revenue of ₹12,500 crore", [d(REV25)]),
    ("Revenue grew 12.5%", [c("calc_2")]),
    ("Board approved capex of Rs 4,500 crore", [d("filings.f1.title")]),
    ("EBITDA of ₹2,274 crore", [d(M25)]),
    ("Q2 revenue was ₹3.5 bn", [u(SOURCE_URL)]),
]


def test_corpus_sizes() -> None:
    assert len(VALID) == 30 and len(FAKES) == 30


def test_at_least_28_of_30_valid_claims_pass() -> None:
    failures = {claim: errs for claim, ev in VALID if (errs := check(claim, ev))}
    assert len(failures) <= 2, failures


@pytest.mark.parametrize(("claim", "evidence"), FAKES)
def test_every_planted_fake_is_rejected(claim: str, evidence: list[dict[str, str]]) -> None:
    assert check(claim, evidence), claim


# --- Rule 1 in the thesis, and rule 2 exemptions ----------------------------------------------


def test_thesis_numbers_need_support_somewhere_in_the_output() -> None:
    kp = [
        {"claim": "Met 4 of 7 margin targets", "direction": "-", "evidence": [d("mgmt.guidance")]}
    ]
    ok = opinion(thesis="Hit 4 of 7 margin targets; 57.1% delivery.", key_points=kp)
    assert validate(ok, agent_id="x", pack=PACK, calcs=_calcs(), sources=_sources()).ok
    bad = opinion(thesis="Hit 4 of 9 margin targets.", key_points=kp)
    errs = validate(bad, agent_id="x", pack=PACK, calcs=_calcs(), sources=_sources()).errors
    assert len(errs) == 1 and "thesis" in errs[0] and "'9'" in errs[0]


def test_own_score_confidence_and_horizon_are_exempt() -> None:
    out = opinion(thesis="Score 10 at 80% confidence over a 12-month view; confidence 0.8.")
    assert validate(out, agent_id="x", pack=PACK, calcs={}, sources=Sources()).ok


def test_exemptions_years_labels_durations_dates() -> None:
    text = (
        "In 2024 and FY2021-22, Q2FY26, H1 FY25, 9MFY26, Q3 and H2, over 3-5 years, "
        "12 months, a 90-day window, on 18 Nov 2026 and 2026-11-18, against the Nifty 500"
    )
    assert find_numbers(text) == []


def test_amounts_and_years_are_told_apart() -> None:
    assert [m.text for m in find_numbers("₹2,030 crore in 2030")] == ["₹ 2,030 crore"]
    assert [m.text for m in find_numbers("Rs.500 and INR 2030")] == ["₹ 500", "₹ 2030"]


# --- Rules 3 to 5 ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("score", "stance"),
    [
        (100, "BUY"),
        (40, "BUY"),
        (39, "ACCUMULATE"),
        (15, "ACCUMULATE"),
        (14, "HOLD"),
        (-14, "HOLD"),
        (-15, "REDUCE"),
        (-39, "REDUCE"),
        (-40, "AVOID"),
        (-100, "AVOID"),
    ],
)
def test_stance_bands(score: int, stance: str) -> None:
    assert stance_for(score) == stance


def test_rule_3_stance_must_match_score() -> None:
    errs = validate(
        opinion(score=20, stance="HOLD"), agent_id="x", pack=PACK, calcs={}, sources=Sources()
    ).errors
    assert errs == ["stance HOLD does not match score 20 (band ACCUMULATE)"]


def test_rule_4_counts() -> None:
    kp = {"claim": "No numbers here", "direction": "0", "evidence": []}
    out = opinion(key_points=[kp] * 7, risks=[" "], would_change_my_mind=[])
    errs = validate(out, agent_id="x", pack=PACK, calcs={}, sources=Sources()).errors
    assert len(errs) == 3


def test_rule_5_deep_reasoner_scenarios() -> None:
    def sc(p: tuple[float, float, float]) -> list[dict[str, Any]]:
        return [
            {"name": n, "probability": q, "thesis": "x"}
            for n, q in zip(("bull", "base", "bear"), p, strict=True)
        ]

    ok = opinion(scenarios=sc((0.25, 0.5, 0.25)))
    assert validate(ok, agent_id="deep_reasoner", pack=PACK, calcs={}, sources=Sources()).ok
    bad = opinion(scenarios=sc((0.3, 0.5, 0.3)))
    assert validate(bad, agent_id="deep_reasoner", pack=PACK, calcs={}, sources=Sources()).errors
    missing = opinion()
    assert validate(
        missing, agent_id="deep_reasoner", pack=PACK, calcs={}, sources=Sources()
    ).errors
    assert validate(ok, agent_id="news_catalyst", pack=PACK, calcs={}, sources=Sources()).errors


def test_schema_ranges_are_checked_after_parsing() -> None:
    with pytest.raises(ValueError):
        opinion(score=150)
    with pytest.raises(ValueError):
        opinion(confidence=1.2)
    with pytest.raises(ValueError):
        opinion(thesis="word " * 121)


# --- calc tool -------------------------------------------------------------------------------


def test_calc_functions() -> None:
    calc = Calculator({"a.x": 100.0, "a.y": 150.0, "a.z": 50.0})
    assert calc.evaluate("pct_change(a.x, a.y)").value == pytest.approx(50.0)
    assert calc.evaluate("ratio(a.z, a.x) * 100").value == pytest.approx(50.0)
    assert calc.evaluate("cagr(a.x, a.y, 3)").value == pytest.approx((1.5 ** (1 / 3) - 1) * 100)
    assert calc.evaluate("mean(a.x, a.y, a.z)").value == pytest.approx(100.0)
    assert calc.evaluate("median(a.x, a.y, a.z)").value == pytest.approx(100.0)
    assert calc.evaluate("(a.y - a.x) / a.x * 100").value == pytest.approx(50.0)
    assert calc.evaluate("-a.x / 1000").value == pytest.approx(-0.1)
    assert [r.id for r in calc.log] == [f"calc_{i}" for i in range(1, 8)]
    assert calc.log[0].inputs == {"a.x": 100.0, "a.y": 150.0}


@pytest.mark.parametrize(
    "expr",
    [
        "1234",  # no field
        "a.x + 5",  # literal added
        "a.x * 3",  # literal not a power of ten
        "100 * 100 + a.x",  # literal-only operation
        "100 / a.x",  # literal divided by a field
        "a.x ** 2",
        "a.x % 7",
        "__import__('os').system('true')",
        "a.x.__class__",
        "open('f')",
        "ratio(a.x)",
        "ratio(a.x, a.zero)",
        "a.x / a.zero",
        "pct_change(a.zero, a.x)",
        "cagr(a.x, a.y, 2.5)",
        "cagr(a.x, a.y, 50)",
        "cagr(a.neg, a.y, 3)",
        "mean()",
        "lambda: 1",
        "[a.x][0]",
        "a.missing",
        "",
        "a.x if a.y else a.z",
        "a." + "x + a." * 200 + "x",
    ],
)
def test_calc_rejects(expr: str) -> None:
    calc = Calculator({"a.x": 100.0, "a.y": 150.0, "a.zero": 0.0, "a.neg": -5.0})
    record = calc.evaluate(expr)
    assert record.error is not None and record.id is None and record.value is None
    assert calc.results == {}


def test_calc_ids_count_only_successes() -> None:
    calc = Calculator({"a.x": 2.0})
    calc.evaluate("a.x + 7")
    ok = calc.evaluate("a.x * 10")
    assert ok.id == "calc_1" and len(calc.log) == 2
    assert '"id": "calc_1"' in ok.tool_result()
    assert "error" in calc.log[0].tool_result()
