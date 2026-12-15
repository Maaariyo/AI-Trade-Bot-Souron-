"""The verdict maths (SPEC section 7). Pure, deterministic, no I/O, no LLM.

Over the 5 analysts only; the two advocates never enter these sums.

    v_a = w_a * c_a * (1 - f_a)   if the output is valid and f_a <= 0.5, else 0
    C   = sum(v*s) / sum(v)                              conviction, -100..+100
    D   = sqrt(sum(v * (s - C)^2) / sum(v))              dispersion
    K   = 1 - D/100                                      consensus, 0..1
    Q   = K * sum(v) / sum(w)                            verdict confidence
    A   = min(cap, b * C/100 * sigma_target / sigma_stock)   personal mode, BUY/ACCUMULATE
    G   = Risk-On score - Capital Preserver score        display only

s is the post-debate score, c the agent's confidence (calibrated once Phase 7 has
enough outcomes), w the owner's weight, f the share of the agent's key claims the
verifier marked false. sum(w) is over all 5 analysts, so a missing or dropped
analyst lowers Q. Decisions use unrounded values; rounding is for display.
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Literal

from services.council.schemas import ADVOCATES, ANALYSTS, Action, AgentId, Verdict

MIN_ANALYSTS = 3  # fewer analysts with v > 0: INSUFFICIENT EVIDENCE
MAX_FALSE_SHARE = 0.5  # f above this drops the analyst
NO_CONSENSUS_BELOW = 0.5  # K < 0.5 (D > 50)
STRONG_K = 0.6  # BUY and AVOID need K >= 0.6
BUY_AT, ACCUMULATE_AT = 40.0, 15.0  # C >= 40: BUY band; C >= 15: ACCUMULATE
REDUCE_AT, AVOID_AT = -15.0, -40.0  # C <= -15: REDUCE band; C <= -40: AVOID


@dataclass(frozen=True)
class AllocationParams:
    """SPEC defaults: b = 5% base, sigma* = 25% annualised target volatility, cap = 8%."""

    base_pct: float = 5.0
    target_vol: float = 0.25
    cap_pct: float = 8.0


@dataclass(frozen=True)
class AnalystInput:
    """One analyst's post-debate result, as stored and verified."""

    agent_id: AgentId
    score: float  # s, -100..+100
    confidence: float  # c, 0..1
    valid: bool = True  # the output passed the schema and the validator
    false_share: float = 0.0  # f, the share of key claims the verifier marked false


def _check_members(members: Sequence[AnalystInput]) -> None:
    seen: set[str] = set()
    for a in members:
        if a.agent_id in seen:
            raise ValueError(f"{a.agent_id} appears twice")
        seen.add(a.agent_id)
        if not -100 <= a.score <= 100:
            raise ValueError(f"{a.agent_id}: score {a.score} outside -100..100")
        if not 0 <= a.confidence <= 1:
            raise ValueError(f"{a.agent_id}: confidence {a.confidence} outside 0..1")
        if not 0 <= a.false_share <= 1:
            raise ValueError(f"{a.agent_id}: false share {a.false_share} outside 0..1")


def _check(analysts: Sequence[AnalystInput], weights: Mapping[str, float]) -> None:
    for a in analysts:
        if a.agent_id not in ANALYSTS:
            raise ValueError(f"{a.agent_id} is not an analyst; advocates never enter the sums")
    _check_members(analysts)
    missing = [x for x in ANALYSTS if x not in weights]
    if missing:
        raise ValueError(f"no weight for {', '.join(missing)}")
    if any(weights[x] <= 0 for x in ANALYSTS):
        raise ValueError("analyst weights must be positive")


def effective_weight(a: AnalystInput, w: float) -> float:
    """v_a: zero for an invalid output or one with more than half its claims false."""
    if not a.valid or a.false_share > MAX_FALSE_SHARE:
        return 0.0
    return w * a.confidence * (1 - a.false_share)


def action_for(c: float, k: float) -> Action:
    """The action bands, for at least 3 counted analysts."""
    if k < NO_CONSENSUS_BELOW:
        return "NO CONSENSUS"
    if c >= BUY_AT:
        return "BUY" if k >= STRONG_K else "ACCUMULATE"
    if c >= ACCUMULATE_AT:
        return "ACCUMULATE"
    if c > REDUCE_AT:
        return "HOLD"
    if c > AVOID_AT:
        return "REDUCE"
    return "AVOID" if k >= STRONG_K else "REDUCE"


@dataclass(frozen=True)
class FlipPoint:
    """C crossing `at` (moving `direction`) changes the action to `action`, K unchanged."""

    direction: Literal["up", "down"]
    at: float
    action: Action


def flip_points(c: float, k: float) -> list[FlipPoint]:
    """The nearest band edges above and below C, for "what would flip it". Display only:
    the action itself always comes from `action_for`. Empty when K < 0.5, since no C
    changes NO CONSENSUS."""
    if k < NO_CONSENSUS_BELOW:
        return []
    now = action_for(c, k)
    out: list[FlipPoint] = []
    # Up: ACCUMULATE and BUY start at their edge; leaving REDUCE or AVOID needs C above it.
    for edge in (AVOID_AT, REDUCE_AT, ACCUMULATE_AT, BUY_AT):
        probe = edge if edge > 0 else math.nextafter(edge, math.inf)
        if probe > c and (after := action_for(probe, k)) != now:
            out.append(FlipPoint("up", edge, after))
            break
    # Down: REDUCE and AVOID start at their edge; leaving ACCUMULATE or BUY needs C below it.
    for edge in (BUY_AT, ACCUMULATE_AT, REDUCE_AT, AVOID_AT):
        probe = edge if edge < 0 else math.nextafter(edge, -math.inf)
        if probe < c and (after := action_for(probe, k)) != now:
            out.append(FlipPoint("down", edge, after))
            break
    return out


def allocation_pct(
    action: Action, c: float, sigma_stock: float | None, params: AllocationParams
) -> float:
    """A in percent of the portfolio; 0 unless BUY or ACCUMULATE with a known volatility."""
    if action not in ("BUY", "ACCUMULATE") or sigma_stock is None or sigma_stock <= 0:
        return 0.0
    return max(
        0.0, min(params.cap_pct, params.base_pct * c / 100 * params.target_vol / sigma_stock)
    )


def advocate_gap(advocates: Mapping[str, float] | None) -> float | None:
    """G = Risk-On - Capital Preserver, when both advocates produced a valid score."""
    if not advocates or any(a not in advocates for a in ADVOCATES):
        return None
    return float(advocates["risk_on"] - advocates["capital_preserver"])


def aggregate(
    isin: str,
    as_of: date,
    analysts: Sequence[AnalystInput],
    weights: Mapping[str, float],
    *,
    advocates: Mapping[str, float] | None = None,
    sigma_stock: float | None = None,
    mode: Literal["personal", "publish"] = "personal",
    params: AllocationParams = AllocationParams(),  # frozen, so safe as a default
) -> Verdict:
    """The verdict. An analyst missing from `analysts` counts as v = 0, and its weight
    still counts in sum(w)."""
    _check(analysts, weights)
    v = {a.agent_id: effective_weight(a, weights[a.agent_id]) for a in analysts}
    s = {a.agent_id: float(a.score) for a in analysts}
    counted = [x for x in ANALYSTS if v.get(x, 0.0) > 0]
    weights_used = {x: v.get(x, 0.0) for x in ANALYSTS}
    gap = advocate_gap(advocates)
    if len(counted) < MIN_ANALYSTS:
        return Verdict(
            isin=isin,
            as_of=as_of,
            action="INSUFFICIENT EVIDENCE",
            conviction=None,
            dispersion=None,
            consensus=None,
            confidence=None,
            allocation_pct=0.0,
            advocate_gap=gap,
            analysts_counted=len(counted),
            weights_used=weights_used,
        )
    sum_v = math.fsum(v[x] for x in counted)
    sum_w = math.fsum(weights[x] for x in ANALYSTS)
    c = math.fsum(v[x] * s[x] for x in counted) / sum_v
    d = math.sqrt(math.fsum(v[x] * (s[x] - c) ** 2 for x in counted) / sum_v)
    k = 1 - d / 100
    q = k * sum_v / sum_w
    action = action_for(c, k)
    a = allocation_pct(action, c, sigma_stock, params) if mode == "personal" else 0.0
    return Verdict(
        isin=isin,
        as_of=as_of,
        action=action,
        conviction=c,
        dispersion=d,
        consensus=k,
        confidence=q,
        allocation_pct=a,
        advocate_gap=gap,
        analysts_counted=len(counted),
        weights_used=weights_used,
    )


def ablation_conviction(
    members: Sequence[AnalystInput], weights: Mapping[str, float]
) -> float | None:
    """C over any set of council members, for the Phase 7 ablations only: drop one
    analyst, let the advocates vote, or use Round 1 scores (SPEC section 13).

    The same v and C rules as `aggregate`, including the 3-member minimum (None below
    it). It returns no action and no verdict, so the advocates still never enter a
    verdict's sums.
    """
    _check_members(members)
    missing = [m.agent_id for m in members if m.agent_id not in weights]
    if missing:
        raise ValueError(f"no weight for {', '.join(missing)}")
    if any(weights[m.agent_id] <= 0 for m in members):
        raise ValueError("member weights must be positive")
    counted = [(v, m.score) for m in members if (v := effective_weight(m, weights[m.agent_id])) > 0]
    if len(counted) < MIN_ANALYSTS:
        return None
    return math.fsum(v * s for v, s in counted) / math.fsum(v for v, _ in counted)
