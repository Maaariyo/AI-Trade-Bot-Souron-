"""The Deep Reasoner's valuation tools (SPEC section 6, rule 5): reverse DCF, bull/base/bear
scenarios, and a reverse justified P/B for banks and NBFCs.

Facts come only from data-pack fields, named by their dotted path (a cash flow such as
`financials.annual.FY26.fcf_cr`, the market value `price.mcap_cr`). The model supplies
only assumptions (cost of equity, terminal growth, years, scenario growth and
probabilities), each bounded, and every result records which numbers were facts and
which were assumptions. Results get ids (`dcf_1`, ...) that are cited as calc evidence.

The model is an equity DCF: cash flow grows at g for N years, then at the terminal rate
for ever, all discounted at the cost of equity:

    PV(g) = sum_{t=1..N} CF0 (1+g)^t / (1+r)^t  +  CF0 (1+g)^N (1+gT) / ((r - gT)(1+r)^N)

The reverse DCF solves PV(g) = market value for g by bisection. The reverse P/B solves
the Gordon form P/B = (ROE - g) / (r - g) for g.
"""

import json
import math
from dataclasses import dataclass, field
from typing import Any

COST_OF_EQUITY = (6.0, 25.0)  # percent
TERMINAL_GROWTH = (0.0, 8.0)
MIN_SPREAD = 1.0  # the cost of equity must exceed terminal growth by this many points
YEARS = (3, 15)
SCENARIO_GROWTH = (-30.0, 60.0)
SOLVE_RANGE = (-50.0, 100.0)  # implied growth, percent a year
PROBABILITY_TOLERANCE = 0.001
SCENARIO_NAMES = ("bull", "base", "bear")

REVERSE_DCF, SCENARIOS, REVERSE_PB = "reverse_dcf", "dcf_scenarios", "reverse_pb"
TOOL_NAMES = (REVERSE_DCF, SCENARIOS, REVERSE_PB)


class DcfError(ValueError):
    pass


_COMMON: dict[str, Any] = {
    "cash_flow_field": {
        "type": "string",
        "description": "Pack path of the base-year cash flow to equity, in crore, for example "
        "financials.annual.FY26.fcf_cr (or pat_cr when free cash flow is not meaningful)",
    },
    "market_value_field": {
        "type": "string",
        "description": "Pack path of the market value in crore, normally price.mcap_cr",
    },
    "cost_of_equity_pct": {"type": "number", "description": "Assumption, 6 to 25"},
    "terminal_growth_pct": {
        "type": "number",
        "description": "Assumption, 0 to 8, at least 1 point below the cost of equity",
    },
    "years": {"type": "integer", "description": "Explicit growth years, 3 to 15"},
}


def _schema(props: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": props,
        "required": list(props),
        "additionalProperties": False,
    }


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": REVERSE_DCF,
        "description": (
            "Reverse DCF: the annual growth in the base cash flow, over the explicit years, "
            "that today's market value implies at your cost of equity and terminal growth. "
            'Returns an id to cite as {"type": "calc", "id": ...}. Facts come from pack '
            "fields; the rates and years are your assumptions and are recorded as such."
        ),
        "strict": True,
        "input_schema": _schema(dict(_COMMON)),
    },
    {
        "name": SCENARIOS,
        "description": (
            "Value the equity under bull, base and bear growth assumptions, with "
            "probabilities that must sum to 1. Returns each scenario's value and upside "
            "against the market value, and the probability-weighted value and upside, "
            "under one id to cite."
        ),
        "strict": True,
        "input_schema": _schema(
            {
                **_COMMON,
                "scenarios": {
                    "type": "array",
                    "description": "Exactly one each of bull, base and bear",
                    "items": _schema(
                        {
                            "name": {"type": "string", "enum": list(SCENARIO_NAMES)},
                            "probability": {"type": "number"},
                            "growth_pct": {
                                "type": "number",
                                "description": "Assumption, -30 to 60, a year",
                            },
                        }
                    ),
                },
            }
        ),
    },
    {
        "name": REVERSE_PB,
        "description": (
            "For banks and NBFCs: the long-run growth today's P/B implies, from the "
            "justified P/B = (ROE - g) / (cost of equity - g). Returns an id to cite."
        ),
        "strict": True,
        "input_schema": _schema(
            {
                "pb_field": {
                    "type": "string",
                    "description": "Pack path of P/B, e.g. factors.values.pb",
                },
                "roe_field": {"type": "string", "description": "Pack path of ROE in percent"},
                "cost_of_equity_pct": {"type": "number", "description": "Assumption, 6 to 25"},
            }
        ),
    },
]


@dataclass(frozen=True)
class DcfRecord:
    id: str | None  # None when the call failed
    tool: str
    request: dict[str, Any]
    facts: dict[str, float]  # pack field -> value
    assumptions: dict[str, float]
    outputs: dict[str, float]
    error: str | None

    @property
    def headline(self) -> float | None:
        return next(iter(self.outputs.values()), None)

    def numbers(self) -> tuple[float, ...]:
        return (*self.outputs.values(), *self.facts.values(), *self.assumptions.values())

    def tool_result(self) -> str:
        if self.error is not None:
            return json.dumps({"error": self.error})
        return json.dumps(
            {
                "id": self.id,
                "outputs": {k: _round(v) for k, v in self.outputs.items()},
                "facts": self.facts,
                "assumptions": self.assumptions,
            }
        )


def _round(x: float) -> float:
    return float(f"{x:.6g}")


def present_value(cf0: float, growth: float, r: float, terminal: float, years: int) -> float:
    """PV of the equity; rates as fractions."""
    pv = 0.0
    cf = cf0
    for t in range(1, years + 1):
        cf *= 1 + growth
        pv += cf / (1 + r) ** t
    return pv + cf * (1 + terminal) / ((r - terminal) * (1 + r) ** years)


def implied_growth(market_value: float, cf0: float, r: float, terminal: float, years: int) -> float:
    """g (fraction) with PV(g) = market value, by bisection; PV rises with g when CF0 > 0."""
    lo, hi = SOLVE_RANGE[0] / 100, SOLVE_RANGE[1] / 100
    if present_value(cf0, lo, r, terminal, years) > market_value:
        raise DcfError(
            f"the price implies cash flow falling faster than {SOLVE_RANGE[0]:.0f}% a year"
        )
    if present_value(cf0, hi, r, terminal, years) < market_value:
        raise DcfError(f"the price implies growth above {SOLVE_RANGE[1]:.0f}% a year")
    for _ in range(200):
        mid = (lo + hi) / 2
        if present_value(cf0, mid, r, terminal, years) < market_value:
            lo = mid
        else:
            hi = mid
        if hi - lo < 1e-12:
            break
    return (lo + hi) / 2


def _bounded(name: str, value: Any, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise DcfError(f"{name} must be a number")
    if not lo <= value <= hi:
        raise DcfError(f"{name} {value} is outside {lo:g} to {hi:g}")
    return float(value)


@dataclass
class DcfTools:
    """Runs the valuation tools against one data pack's numeric fields and logs every call."""

    values: dict[str, float]
    log: list[DcfRecord] = field(default_factory=list)

    @property
    def results(self) -> dict[str, tuple[float, ...]]:
        return {r.id: r.numbers() for r in self.log if r.id is not None}

    def run(self, tool: str, request: dict[str, Any]) -> DcfRecord:
        facts: dict[str, float] = {}
        assumptions: dict[str, float] = {}
        try:
            if tool == REVERSE_DCF:
                outputs = self._reverse_dcf(request, facts, assumptions)
            elif tool == SCENARIOS:
                outputs = self._scenarios(request, facts, assumptions)
            elif tool == REVERSE_PB:
                outputs = self._reverse_pb(request, facts, assumptions)
            else:
                raise DcfError(f"unknown tool {tool}")
        except DcfError as e:
            record = DcfRecord(None, tool, request, facts, assumptions, {}, str(e))
        else:
            n = sum(1 for r in self.log if r.id is not None) + 1
            record = DcfRecord(f"dcf_{n}", tool, request, facts, assumptions, outputs, None)
        self.log.append(record)
        return record

    def _fact(self, request: dict[str, Any], key: str, facts: dict[str, float]) -> float:
        path = request.get(key)
        if not isinstance(path, str) or path not in self.values:
            raise DcfError(f"{key}: {path!r} is not a numeric data-pack field")
        facts[path] = self.values[path]
        return self.values[path]

    def _rates(
        self, request: dict[str, Any], assumptions: dict[str, float]
    ) -> tuple[float, float, int]:
        r = _bounded("cost_of_equity_pct", request.get("cost_of_equity_pct"), *COST_OF_EQUITY)
        gt = _bounded("terminal_growth_pct", request.get("terminal_growth_pct"), *TERMINAL_GROWTH)
        if r - gt < MIN_SPREAD:
            raise DcfError("the cost of equity must exceed terminal growth by at least 1 point")
        years = request.get("years")
        if (
            isinstance(years, bool)
            or not isinstance(years, int)
            or not YEARS[0] <= years <= YEARS[1]
        ):
            raise DcfError(f"years must be a whole number from {YEARS[0]} to {YEARS[1]}")
        assumptions.update(
            {"cost_of_equity_pct": r, "terminal_growth_pct": gt, "years": float(years)}
        )
        return r / 100, gt / 100, years

    def _base(self, request: dict[str, Any], facts: dict[str, float]) -> tuple[float, float]:
        cf0 = self._fact(request, "cash_flow_field", facts)
        mv = self._fact(request, "market_value_field", facts)
        if cf0 <= 0:
            raise DcfError(
                "the base cash flow must be positive; try PAT, or say the DCF does "
                "not apply in data_gaps"
            )
        if mv <= 0:
            raise DcfError("the market value must be positive")
        return cf0, mv

    def _reverse_dcf(
        self, request: dict[str, Any], facts: dict[str, float], assumptions: dict[str, float]
    ) -> dict[str, float]:
        cf0, mv = self._base(request, facts)
        r, gt, years = self._rates(request, assumptions)
        g = implied_growth(mv, cf0, r, gt, years)
        return {
            "implied_growth_pct": g * 100,
            "market_value_to_cash_flow_x": mv / cf0,
        }

    def _scenarios(
        self, request: dict[str, Any], facts: dict[str, float], assumptions: dict[str, float]
    ) -> dict[str, float]:
        cf0, mv = self._base(request, facts)
        r, gt, years = self._rates(request, assumptions)
        rows = request.get("scenarios")
        if not isinstance(rows, list) or sorted(
            str(s.get("name")) for s in rows if isinstance(s, dict)
        ) != sorted(SCENARIO_NAMES):
            raise DcfError("scenarios needs exactly one bull, one base and one bear")
        total = 0.0
        outputs: dict[str, float] = {}
        expected = 0.0
        for s in sorted(rows, key=lambda s: SCENARIO_NAMES.index(s["name"])):
            name = s["name"]
            p = _bounded(f"{name} probability", s.get("probability"), 0.0, 1.0)
            g = _bounded(f"{name} growth_pct", s.get("growth_pct"), *SCENARIO_GROWTH)
            value = present_value(cf0, g / 100, r, gt, years)
            assumptions[f"{name}_probability"] = p
            assumptions[f"{name}_growth_pct"] = g
            outputs[f"{name}_value_cr"] = value
            outputs[f"{name}_upside_pct"] = (value / mv - 1) * 100
            total += p
            expected += p * value
        if abs(total - 1) > PROBABILITY_TOLERANCE:
            raise DcfError(f"scenario probabilities sum to {total:.4f}, not 1")
        return {
            "expected_upside_pct": (expected / mv - 1) * 100,
            "expected_value_cr": expected,
            **outputs,
        }

    def _reverse_pb(
        self, request: dict[str, Any], facts: dict[str, float], assumptions: dict[str, float]
    ) -> dict[str, float]:
        pb = self._fact(request, "pb_field", facts)
        roe = self._fact(request, "roe_field", facts)
        r = _bounded("cost_of_equity_pct", request.get("cost_of_equity_pct"), *COST_OF_EQUITY)
        assumptions["cost_of_equity_pct"] = r
        if pb <= 0:
            raise DcfError("P/B must be positive")
        if abs(pb - 1) < 0.01:
            raise DcfError(
                "at a P/B of 1 the implied growth is undefined (ROE equals the cost of equity)"
            )
        g = (r * pb - roe) / (pb - 1)
        if g >= r:
            raise DcfError(
                "the P/B implies growth at or above the cost of equity; the model breaks down"
            )
        return {"implied_growth_pct": g, "roe_minus_cost_of_equity_pp": roe - r}
