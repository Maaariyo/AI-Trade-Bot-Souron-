"""One full council run (SPEC section 7):

    data pack -> Round 1 (7 agents, blind, parallel) -> verifier
              -> Round 2 (cross-examination) -> verifier
              -> D over the analysts > 35 ? Round 3 (3 most contested claims) -> verifier
              -> aggregate.py (5 analysts) -> Chair -> one append-only verdict row

Final scores. Each agent's final output is its latest valid one: an agent whose Round 2
reply failed validation keeps its Round 1 output rather than dropping out of the verdict.
An analyst with no valid output in any round counts as v = 0 (aggregate.py).

f, the false share, comes from the verifier's labels on the final output's key points.
Points carried unchanged from an earlier round keep their earlier label.

Weights come from presets.yaml, or from a saved Weights Studio profile.

Outcome (Phase 6). Every run ends with one append-only council_run_outcomes row:
completed (verdict stored), aborted (a call would have passed a budget cap, so the run
stops and stores no verdict: CLAUDE.md rule 7), or failed (an unexpected error).
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

import psycopg
from psycopg.rows import TupleRow
from psycopg.types.json import Jsonb

from services.config import Settings
from services.council import chair, debate
from services.council.agent import (
    COUNCIL,
    AgentResult,
    MessagesAPI,
    RunContext,
    open_run,
    run_round,
)
from services.council.aggregate import AnalystInput, aggregate
from services.council.datapack import DataPack
from services.council.schemas import ADVOCATES, ANALYSTS, AgentId, Verdict
from services.council.transport import Transport
from services.council.validator import Sources
from services.council.verifier import (
    Claim,
    EvidenceBook,
    Label,
    claims_of,
    false_share,
    tool_record_lookup,
    verify,
)
from services.factors.definitions import load_presets


@dataclass
class FullRun:
    run_id: int
    pack: DataPack
    rounds: dict[int, list[AgentResult]]
    labels: list[Label]
    finals: dict[str, AgentResult]
    verdict: Verdict
    weights: dict[str, float]
    round2_dispersion: float | None
    chair: chair.ChairResult
    cost_usd: Decimal
    round2_conviction: float | None = None
    contested: list[debate.Point] = field(default_factory=list)


class RunAborted(Exception):
    """A budget cap stopped the run; no verdict was stored."""

    def __init__(self, run_id: int, reason: str, cost_usd: Decimal) -> None:
        super().__init__(f"run {run_id} aborted: {reason}")
        self.run_id = run_id
        self.reason = reason
        self.cost_usd = cost_usd


def record_outcome(
    ctx: RunContext, status: str, reason: str | None = None, *, at: datetime | None = None
) -> None:
    ctx.conn.execute(
        "INSERT INTO council_run_outcomes (run_id, status, reason, cost_usd, finished_at) "
        "VALUES (%s, %s, %s, %s, %s)",
        (ctx.run_id, status, reason, ctx.spent_usd, at or ctx.now()),
    )


def _check_budget_stop(ctx: RunContext, stage: str) -> None:
    if ctx.budget_stop is not None:
        reason = f"budget cap during {stage}: {ctx.budget_stop}"
        record_outcome(ctx, "aborted", reason)
        raise RunAborted(ctx.run_id, reason, ctx.spent_usd)


def analyst_weights(conn: psycopg.Connection[TupleRow], profile: str | None) -> dict[str, float]:
    """w per analyst: the presets.yaml defaults, or a saved profile's agent weights."""
    weights = dict(load_presets().agent_weights)
    if profile is not None:
        row = conn.execute(
            "SELECT agent_weights FROM weight_profiles WHERE name = %s", (profile,)
        ).fetchone()
        if row is None:
            raise ValueError(f"no saved weight profile named {profile!r}")
        weights |= {k: float(v) for k, v in row[0].items()}
    return {a: float(weights[a]) for a in ANALYSTS}


def latest_valid(rounds: Mapping[int, Sequence[AgentResult]]) -> dict[str, AgentResult]:
    finals: dict[str, AgentResult] = {}
    for n in sorted(rounds):
        for r in rounds[n]:
            if r.opinion is not None:
                finals[r.agent_id] = r
    return finals


def compute_verdict(
    ctx: RunContext,
    finals: Mapping[str, AgentResult],
    labels: Sequence[Label],
    weights: Mapping[str, float],
) -> Verdict:
    analysts = [
        AnalystInput(
            a,
            float(r.opinion.score),
            r.opinion.confidence,
            valid=True,
            false_share=false_share(labels, a, r.round),
        )
        for a in ANALYSTS
        if (r := finals.get(a)) is not None and r.opinion is not None
    ]
    advocates: dict[str, float] = {
        a: float(r.opinion.score)
        for a in ADVOCATES
        if (r := finals.get(a)) is not None and r.opinion is not None
    }
    return aggregate(
        ctx.pack.isin,
        ctx.pack.as_of,
        analysts,
        weights,
        advocates=advocates if len(advocates) == len(ADVOCATES) else None,
        sigma_stock=sigma_stock(ctx.pack),
        mode=ctx.settings.mode,
    )


def sigma_stock(pack: DataPack) -> float | None:
    """Annualised volatility as a fraction; the pack stores it in percent."""
    vol = pack.index().numbers.get("factors.values.vol_1y")
    return vol / 100 if vol is not None and vol > 0 else None


def _verify_round(
    ctx: RunContext,
    results: Sequence[AgentResult],
    round_no: int,
    book: EvidenceBook,
    earlier: Sequence[Label],
    attacked: Callable[[str], Callable[[str, int], str | None]] = lambda viewer: lambda t, p: None,
) -> list[Label]:
    claims: list[Claim] = [c for r in results for c in claims_of(r, attacked(r.agent_id))]
    return verify(ctx, claims, book, round_no=round_no, earlier=earlier)


def run_full(
    conn: psycopg.Connection[TupleRow],
    api: MessagesAPI | Transport,
    settings: Settings,
    isin: str,
    as_of: date,
    *,
    now: Callable[[], datetime],
    profile: str | None = None,
    max_round: int = 3,
    on_start: Callable[[int], None] = lambda run_id: None,
) -> FullRun:
    """One full council run. Raises RunAborted if a budget cap stops it. `on_start` gets
    the run id as soon as the run row exists."""
    if not 1 <= max_round <= 3:
        raise ValueError("max_round must be 1, 2 or 3")
    weights = analyst_weights(conn, profile)
    agents: list[AgentId] = list(COUNCIL)
    ctx = open_run(conn, api, settings, isin, as_of, agents, now=now)
    on_start(ctx.run_id)
    try:
        run = _run(ctx, agents, weights, profile, max_round)
    except RunAborted:
        raise
    except Exception as exc:
        record_outcome(ctx, "failed", f"{type(exc).__name__}: {exc}"[:2000])
        raise
    record_outcome(ctx, "completed")
    return run


def _run(
    ctx: RunContext,
    agents: list[AgentId],
    weights: dict[str, float],
    profile: str | None,
    max_round: int,
) -> FullRun:
    sources: dict[tuple[str, int], Sources] = {}
    book = EvidenceBook(ctx.pack.data, tool_record_lookup(ctx), sources)

    round1 = run_round(ctx, agents)
    _check_budget_stop(ctx, "Round 1")
    rounds: dict[int, list[AgentResult]] = {1: round1}
    sources.update({(r.agent_id, 1): r.sources for r in round1})
    labels = _verify_round(ctx, round1, 1, book, [])
    _check_budget_stop(ctx, "the Round 1 verifier")
    by_agent1 = {r.agent_id: r for r in round1}

    round2_d: float | None = None
    round2_c: float | None = None
    contested: list[debate.Point] = []
    if max_round >= 2:
        record = tool_record_lookup(ctx)
        plan2 = debate.round2(ctx, round1, labels, weights, record, agents)
        round2 = run_round(ctx, [a for a in agents if a in plan2.briefs], 2, plan2.briefs)
        _check_budget_stop(ctx, "Round 2")
        rounds[2] = round2
        sources.update({(r.agent_id, 2): r.sources for r in round2})
        labels += _verify_round(
            ctx, round2, 2, book, labels, lambda v: plan2.attacked(v, by_agent1)
        )
        _check_budget_stop(ctx, "the Round 2 verifier")
        interim = compute_verdict(ctx, latest_valid(rounds), labels, weights)
        round2_d, round2_c = interim.dispersion, interim.conviction
        if (
            max_round >= 3
            and round2_d is not None
            and interim.conviction is not None
            and round2_d > debate.ROUND3_DISPERSION
        ):
            plan3 = debate.round3(
                ctx, by_agent1, latest_valid(rounds), round2, plan2, labels, interim.conviction
            )
            contested = plan3.contested
            round3 = run_round(ctx, [a for a in agents if a in plan3.briefs], 3, plan3.briefs)
            _check_budget_stop(ctx, "Round 3")
            rounds[3] = round3
            sources.update({(r.agent_id, 3): r.sources for r in round3})
            labels += _verify_round(
                ctx, round3, 3, book, labels, lambda v: plan2.attacked(v, by_agent1)
            )
            _check_budget_stop(ctx, "the Round 3 verifier")

    finals = latest_valid(rounds)
    verdict = compute_verdict(ctx, finals, labels, weights)
    summary = chair.write(ctx, verdict, finals, labels, max(rounds))
    _check_budget_stop(ctx, "the Chair")
    run = FullRun(
        ctx.run_id,
        ctx.pack,
        rounds,
        labels,
        finals,
        verdict,
        weights,
        round2_d,
        summary,
        ctx.spent_usd,
        round2_c,
        contested,
    )
    store_verdict(ctx, run, profile)
    return run


def store_verdict(ctx: RunContext, run: FullRun, profile: str | None) -> None:
    v = run.verdict
    inputs = {
        a: {
            "round": r.round,
            "score": r.opinion.score,
            "confidence": r.opinion.confidence,
            "false_share": false_share(run.labels, a, r.round),
            "valid": True,
        }
        if (r := run.finals.get(a)) is not None and r.opinion is not None
        else {"valid": False}
        for a in ANALYSTS
    }
    advocates = {
        a: {"round": r.round, "score": r.opinion.score}
        if (r := run.finals.get(a)) is not None and r.opinion is not None
        else None
        for a in ADVOCATES
    }
    ctx.conn.execute(
        """
        INSERT INTO council_verdicts (run_id, isin, as_of, action, conviction, dispersion,
            consensus, confidence, allocation_pct, advocate_gap, analysts_counted, weights,
            weights_used, inputs, advocates, rounds, round2_dispersion, round2_conviction,
            contested, weight_profile, sigma_stock, mode, chair_status, chair_summary,
            chair_dissent, cost_usd, at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            run.run_id,
            v.isin,
            v.as_of,
            v.action,
            v.conviction,
            v.dispersion,
            v.consensus,
            v.confidence,
            v.allocation_pct,
            v.advocate_gap,
            v.analysts_counted,
            Jsonb(run.weights),
            Jsonb(v.weights_used),
            Jsonb(inputs),
            Jsonb(advocates),
            max(run.rounds),
            run.round2_dispersion,
            run.round2_conviction,
            Jsonb([list(p) for p in run.contested]),
            profile,
            sigma_stock(run.pack),
            ctx.settings.mode,
            run.chair.status,
            run.chair.summary,
            run.chair.dissent,
            ctx.spent_usd,
            ctx.now(),
        ),
    )
