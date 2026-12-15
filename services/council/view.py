"""What the Stock Council page shows (SPEC section 8), read back from the audit tables.

Read only. Every number comes from a stored row: the verdict, the agents' outputs, the
verifier's labels, the calc log or the data pack. Code adds only display helpers: the
band edges C would have to cross (`aggregate.flip_points`), the top bull and bear points,
and the 1-day price change from stored closes.

Top points. Key points from each agent's final output, for owning ('+') or against ('-'),
that the verifier didn't mark false. Verified first, analysts before advocates, then by
weight x confidence. Rebuttals in Rounds 2 and 3 name a Round 1 key point by number, so
the timeline resolves each one to that claim and its Round 1 label.
"""

from collections import Counter
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

import psycopg
from psycopg.rows import TupleRow
from pydantic import BaseModel

from services.council.aggregate import flip_points
from services.council.schemas import ADVOCATES, AGENT_NAMES, ANALYSTS, DISCLAIMER
from services.council.verifier import pack_value

COUNCIL_ORDER = (*ANALYSTS, *ADVOCATES)
_LABEL_RANK = {"verified": 0, "unverified": 1}


class EvidenceView(BaseModel):
    kind: Literal["data", "calc", "url"]
    ref: str  # pack field path, tool result id, or URL
    value: Any = None  # the pack value or the logged tool result
    found: bool


class PointView(BaseModel):
    idx: int
    claim: str
    direction: str
    evidence: list[EvidenceView]
    label: str | None  # None: not checked
    label_reason: str
    labelled_by: str | None


class RebuttalView(BaseModel):
    round: int
    by: str
    idx: int
    shown_as: str  # what the rebutting agent saw, e.g. "C2"
    target_agent: str | None
    target_point: int
    target_claim: str | None
    target_label: str | None
    rebuttal: str
    evidence: list[EvidenceView]
    label: str | None
    label_reason: str


class RoundView(BaseModel):
    round: int
    status: str
    attempts: int
    errors: list[str]
    score: int | None = None
    stance: str | None = None
    confidence: float | None = None
    horizon_months: int | None = None
    thesis: str | None = None
    key_points: list[PointView] = []
    risks: list[str] = []
    would_change_my_mind: list[str] = []
    data_gaps: list[str] = []
    scenarios: list[dict[str, Any]] | None = None
    rebuttals: list[RebuttalView] = []
    score_change_reason: str | None = None
    model_requested: str
    models_served: list[str]
    prompt_sha256: str
    cost_usd: float


class AgentView(BaseModel):
    agent_id: str
    name: str
    role: Literal["analyst", "advocate"]
    weight: float | None  # w, analysts only
    weight_used: float | None  # v, analysts only
    counted: bool
    final_round: int | None
    score: int | None
    stance: str | None
    confidence: float | None
    thesis: str | None
    false_share: float | None
    rounds: list[RoundView]


class MoveView(BaseModel):
    agent_id: str
    status: str
    before: int | None
    after: int | None
    reason: str | None


class ContestedView(BaseModel):
    agent_id: str
    point: int
    claim: str | None


class TimelineRound(BaseModel):
    round: int
    moves: list[MoveView]
    rebuttals: list[RebuttalView]
    verifier: dict[str, int]  # labels given to this round's claims
    contested: list[ContestedView] = []
    dispersion_after: float | None = None


class TopPoint(BaseModel):
    agent_id: str
    claim: str
    direction: str
    label: str | None


class FlipView(BaseModel):
    direction: Literal["up", "down"]
    at: float
    action: str
    change: float  # how far C has to move


class ChangeMind(BaseModel):
    agent_id: str
    text: str


class VerdictView(BaseModel):
    action: str
    conviction: float | None
    dispersion: float | None
    consensus: float | None
    confidence: float | None
    allocation_pct: float
    advocate_gap: float | None
    analysts_counted: int
    analysts_total: int
    rounds: int
    round2_dispersion: float | None
    round2_conviction: float | None
    weight_profile: str | None
    sigma_stock: float | None
    mode: str
    cost_usd: float
    at: datetime


class ChairView(BaseModel):
    status: str
    summary: str | None
    dissent: str | None


class CompanyView(BaseModel):
    isin: str
    name: str
    nse_symbol: str
    bse_code: str
    sector: str
    industry: str
    mcap_cr: float | None
    close_rs: float | None
    close_date: str | None
    change_1d_pct: float | None
    change_1y_pct: float | None
    composite: float | None
    rank: int | None
    ranked_stocks: int | None


class CallSummary(BaseModel):
    agent_id: str
    calls: int
    prompt_sha256: list[str]
    models_requested: list[str]
    models_served: list[str]
    cost_usd: float


class AuditView(BaseModel):
    run_id: int
    pack_sha256: str
    setup: str
    started_at: datetime
    calls: list[CallSummary]
    calc_calls: int


class RunRef(BaseModel):
    run_id: int
    as_of: date
    action: str
    at: datetime


class CouncilView(BaseModel):
    run_id: int
    isin: str
    as_of: date
    company: CompanyView
    verdict: VerdictView
    chair: ChairView
    agents: list[AgentView]
    timeline: list[TimelineRound]
    bull: list[TopPoint]
    bear: list[TopPoint]
    flips: list[FlipView]
    would_change: list[ChangeMind]
    pack: dict[str, Any]
    audit: AuditView
    history: list[RunRef]
    disclaimer: str = DISCLAIMER


Conn = psycopg.Connection[TupleRow]
Key = tuple[str, int, str, int]  # agent, round, kind, idx


def latest_run_id(conn: Conn, isin: str) -> int | None:
    row = conn.execute(
        "SELECT run_id FROM council_verdicts WHERE isin = %s ORDER BY as_of DESC, id DESC LIMIT 1",
        (isin,),
    ).fetchone()
    return int(row[0]) if row else None


def _f(x: Any) -> float | None:
    return None if x is None else float(x)


def load(conn: Conn, run_id: int) -> CouncilView | None:
    v = conn.execute(
        """
        SELECT v.isin, v.as_of, v.action, v.conviction, v.dispersion, v.consensus,
            v.confidence, v.allocation_pct, v.advocate_gap, v.analysts_counted, v.weights,
            v.weights_used, v.inputs, v.rounds, v.round2_dispersion, v.round2_conviction,
            v.contested, v.weight_profile, v.sigma_stock, v.mode, v.chair_status,
            v.chair_summary, v.chair_dissent, v.cost_usd, v.at,
            r.pack_sha256, r.setup, r.started_at, p.pack
        FROM council_verdicts v
        JOIN council_runs r ON r.id = v.run_id
        JOIN council_packs p ON p.sha256 = r.pack_sha256
        WHERE v.run_id = %s
        """,
        (run_id,),
    ).fetchone()
    if v is None:
        return None
    (
        isin,
        as_of,
        action,
        conv,
        disp,
        cons,
        conf,
        alloc,
        gap,
        counted,
        weights,
        used,
        inputs,
        rounds,
        d2,
        c2,
        contested,
        profile,
        sigma,
        mode,
        chair_status,
        chair_summary,
        chair_dissent,
        cost,
        at,
        pack_sha,
        setup,
        started_at,
        pack,
    ) = v

    outputs = _outputs(conn, run_id)
    labels = _labels(conn, run_id)
    peers = _peer_labels(conn, run_id)
    tools = _tool_records(conn, run_id)

    def evidence(agent_id: str, items: list[dict[str, Any]]) -> list[EvidenceView]:
        out = []
        for e in items:
            if e.get("type") == "data":
                value = pack_value(pack, e["field"])
                out.append(
                    EvidenceView(kind="data", ref=e["field"], value=value, found=value is not None)
                )
            elif e.get("type") == "calc":
                record = tools.get((agent_id, e["id"]))
                out.append(
                    EvidenceView(kind="calc", ref=e["id"], value=record, found=record is not None)
                )
            else:
                out.append(EvidenceView(kind="url", ref=e.get("url", ""), found=True))
        return out

    def round1_point(agent_id: str | None, point: int) -> tuple[str | None, str | None]:
        o = outputs.get((agent_id, 1), {}).get("opinion") if agent_id else None
        points = (o or {}).get("key_points", [])
        if not 1 <= point <= len(points):
            return None, None
        lab = labels.get((agent_id or "", 1, "key_point", point))
        return points[point - 1]["claim"], lab[0] if lab else None

    def round_view(agent_id: str, n: int) -> RoundView:
        row = outputs[(agent_id, n)]
        o = row["opinion"] or {}
        points = []
        for i, kp in enumerate(o.get("key_points", []), 1):
            lab = labels.get((agent_id, n, "key_point", i))
            points.append(
                PointView(
                    idx=i,
                    claim=kp["claim"],
                    direction=kp["direction"],
                    evidence=evidence(agent_id, kp.get("evidence", [])),
                    label=lab[0] if lab else None,
                    label_reason=lab[1] if lab else "",
                    labelled_by=lab[2] if lab else None,
                )
            )
        rebuttals = []
        for j, rb in enumerate(o.get("rebuttals") or [], 1):
            target = peers.get(agent_id, {}).get(rb["target"])
            claim, target_label = round1_point(target, rb["point"])
            lab = labels.get((agent_id, n, "rebuttal", j))
            rebuttals.append(
                RebuttalView(
                    round=n,
                    by=agent_id,
                    idx=j,
                    shown_as=f"{rb['target']}{rb['point']}",
                    target_agent=target,
                    target_point=rb["point"],
                    target_claim=claim,
                    target_label=target_label,
                    rebuttal=rb["rebuttal"],
                    evidence=evidence(agent_id, rb.get("evidence", [])),
                    label=lab[0] if lab else None,
                    label_reason=lab[1] if lab else "",
                )
            )
        return RoundView(
            round=n,
            status=row["status"],
            attempts=row["attempts"],
            errors=row["errors"],
            score=o.get("score"),
            stance=o.get("stance"),
            confidence=o.get("confidence"),
            horizon_months=o.get("horizon_months"),
            thesis=o.get("thesis"),
            key_points=points,
            risks=o.get("risks", []),
            would_change_my_mind=o.get("would_change_my_mind", []),
            data_gaps=o.get("data_gaps", []),
            scenarios=o.get("scenarios"),
            rebuttals=rebuttals,
            score_change_reason=o.get("score_change_reason"),
            model_requested=row["model_requested"],
            models_served=row["models_served"],
            prompt_sha256=row["prompt_sha256"],
            cost_usd=row["cost_usd"],
        )

    agents: list[AgentView] = []
    for agent_id in COUNCIL_ORDER:
        rs = [round_view(agent_id, n) for n in (1, 2, 3) if (agent_id, n) in outputs]
        final = next((r for r in reversed(rs) if r.status == "VALID"), None)
        analyst = agent_id in ANALYSTS
        inp = inputs.get(agent_id, {}) if analyst else {}
        agents.append(
            AgentView(
                agent_id=agent_id,
                name=AGENT_NAMES[agent_id],
                role="analyst" if analyst else "advocate",
                weight=_f(weights.get(agent_id)) if analyst else None,
                weight_used=_f(used.get(agent_id)) if analyst else None,
                counted=bool(analyst and (used.get(agent_id) or 0) > 0),
                final_round=final.round if final else None,
                score=final.score if final else None,
                stance=final.stance if final else None,
                confidence=final.confidence if final else None,
                thesis=final.thesis if final else None,
                false_share=_f(inp.get("false_share")),
                rounds=rs,
            )
        )

    timeline = []
    for n in range(1, rounds + 1):
        moves, rebuttals = [], []
        for a in agents:
            r = next((x for x in a.rounds if x.round == n), None)
            if r is None:
                continue
            before = next(
                (x.score for x in reversed(a.rounds) if x.round < n and x.status == "VALID"),
                None,
            )
            moves.append(
                MoveView(
                    agent_id=a.agent_id,
                    status=r.status,
                    before=before,
                    after=r.score,
                    reason=r.score_change_reason,
                )
            )
            rebuttals += r.rebuttals
        counts = Counter(lab[0] for k, lab in labels.items() if k[1] == n)
        timeline.append(
            TimelineRound(
                round=n,
                moves=moves,
                rebuttals=rebuttals,
                verifier={k: counts.get(k, 0) for k in ("verified", "unverified", "false")},
                contested=[
                    ContestedView(agent_id=a, point=p, claim=round1_point(a, p)[0])
                    for a, p in contested
                ]
                if n == 3
                else [],
                dispersion_after=_f(d2) if n == 2 else _f(disp) if n == rounds else None,
            )
        )

    conviction, consensus = _f(conv), _f(cons)
    flips = (
        [
            FlipView(direction=x.direction, at=x.at, action=x.action, change=x.at - conviction)
            for x in flip_points(conviction, consensus)
        ]
        if conviction is not None and consensus is not None
        else []
    )
    by_weight = sorted(
        (a for a in agents if a.role == "analyst" and a.counted),
        key=lambda a: (-(a.weight_used or 0), COUNCIL_ORDER.index(a.agent_id)),
    )
    would_change = [
        ChangeMind(agent_id=a.agent_id, text=r.would_change_my_mind[0])
        for a in by_weight
        if (r := _final(a)) is not None and r.would_change_my_mind
    ][:3]

    return CouncilView(
        run_id=run_id,
        isin=isin,
        as_of=as_of,
        company=_company(conn, isin, as_of, pack),
        verdict=VerdictView(
            action=action,
            conviction=conviction,
            dispersion=_f(disp),
            consensus=consensus,
            confidence=_f(conf),
            allocation_pct=float(alloc),
            advocate_gap=_f(gap),
            analysts_counted=counted,
            analysts_total=len(ANALYSTS),
            rounds=rounds,
            round2_dispersion=_f(d2),
            round2_conviction=_f(c2),
            weight_profile=profile,
            sigma_stock=_f(sigma),
            mode=mode,
            cost_usd=float(cost),
            at=at,
        ),
        chair=ChairView(status=chair_status, summary=chair_summary, dissent=chair_dissent),
        agents=agents,
        timeline=timeline,
        bull=top_points(agents, "+"),
        bear=top_points(agents, "-"),
        flips=flips,
        would_change=would_change,
        pack={k: x for k, x in pack.items() if k != "base_rates"},
        audit=_audit(conn, run_id, pack_sha, setup, started_at),
        history=_history(conn, isin),
    )


def _final(a: AgentView) -> RoundView | None:
    return next((r for r in a.rounds if r.round == a.final_round), None)


def top_points(agents: list[AgentView], direction: str, n: int = 3) -> list[TopPoint]:
    ranked: list[tuple[tuple[int, int, float, int, int], TopPoint]] = []
    for a in agents:
        r = _final(a)
        if r is None:
            continue
        w = (a.weight or 0.0) if a.role == "analyst" else 1.0
        for p in r.key_points:
            if p.direction != direction or p.label == "false":
                continue
            order = (
                _LABEL_RANK.get(p.label or "", 2),
                0 if a.role == "analyst" else 1,
                -(w * (r.confidence or 0.0)),
                COUNCIL_ORDER.index(a.agent_id),
                p.idx,
            )
            ranked.append(
                (
                    order,
                    TopPoint(
                        agent_id=a.agent_id, claim=p.claim, direction=direction, label=p.label
                    ),
                )
            )
    return [p for _, p in sorted(ranked, key=lambda x: x[0])[:n]]


# --- Rows ------------------------------------------------------------------------------------


def _outputs(conn: Conn, run_id: int) -> dict[tuple[str | None, int], dict[str, Any]]:
    rows = conn.execute(
        "SELECT agent_id, round, status, opinion, validation_errors, attempts, "
        "model_requested, models_served, prompt_sha256, cost_usd FROM agent_outputs "
        "WHERE run_id = %s",
        (run_id,),
    ).fetchall()
    return {
        (a, n): {
            "status": status,
            "opinion": opinion,
            "errors": list(errors),
            "attempts": attempts,
            "model_requested": requested,
            "models_served": list(served),
            "prompt_sha256": sha,
            "cost_usd": float(cost),
        }
        for a, n, status, opinion, errors, attempts, requested, served, sha, cost in rows
    }


def _labels(conn: Conn, run_id: int) -> dict[Key, tuple[str, str, str]]:
    rows = conn.execute(
        "SELECT agent_id, round, kind, idx, label, reason, labelled_by "
        "FROM council_claim_labels WHERE run_id = %s",
        (run_id,),
    ).fetchall()
    return {(a, n, k, i): (lab, reason, by) for a, n, k, i, lab, reason, by in rows}


def _peer_labels(conn: Conn, run_id: int) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for viewer, label, agent_id in conn.execute(
        "SELECT viewer, label, agent_id FROM council_peer_labels WHERE run_id = %s", (run_id,)
    ):
        out.setdefault(viewer, {})[label] = agent_id
    return out


def _tool_records(conn: Conn, run_id: int) -> dict[tuple[str, str], dict[str, Any]]:
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for agent_id, cid, tool, expression, inputs, value, outputs in conn.execute(
        "SELECT agent_id, calc_id, tool, expression, inputs, value, outputs "
        "FROM council_calc_calls WHERE run_id = %s AND calc_id IS NOT NULL AND error IS NULL",
        (run_id,),
    ):
        out[(agent_id, cid)] = (
            {"tool": tool, "expression": expression, "inputs": inputs, "value": value}
            if tool == "calc"
            else {"tool": tool, "inputs": inputs, "outputs": outputs}
        )
    return out


def _company(conn: Conn, isin: str, as_of: date, pack: dict[str, Any]) -> CompanyView:
    meta, price, factors = pack.get("meta", {}), pack.get("price", {}), pack.get("factors", {})
    closes = conn.execute(
        """
        SELECT close_paise FROM (
            SELECT DISTINCT ON (trade_date) trade_date, close_paise FROM daily_prices
            WHERE isin = %s AND trade_date <= %s AND trade_date > %s
            ORDER BY trade_date DESC, exchange = 'NSE' DESC
        ) d ORDER BY trade_date DESC LIMIT 2
        """,
        (isin, as_of, date.fromordinal(as_of.toordinal() - 14)),
    ).fetchall()
    change_1d = round((closes[0][0] / closes[1][0] - 1) * 100, 2) if len(closes) == 2 else None
    return CompanyView(
        isin=isin,
        name=meta.get("name", isin),
        nse_symbol=meta.get("nse_symbol", ""),
        bse_code=meta.get("bse_code", ""),
        sector=meta.get("sector", ""),
        industry=meta.get("industry", ""),
        mcap_cr=_f(price.get("mcap_cr")),
        close_rs=_f(price.get("close_rs")),
        close_date=price.get("close_date"),
        change_1d_pct=change_1d,
        change_1y_pct=_f(price.get("return_12m_pct")),
        composite=_f(factors.get("composite")),
        rank=factors.get("rank"),
        ranked_stocks=factors.get("ranked_stocks"),
    )


def _audit(conn: Conn, run_id: int, pack_sha: str, setup: str, started_at: datetime) -> AuditView:
    calls = [
        CallSummary(
            agent_id=a,
            calls=n,
            prompt_sha256=list(shas),
            models_requested=list(req),
            models_served=[m for m in served if m],
            cost_usd=float(cost or Decimal(0)),
        )
        for a, n, shas, req, served, cost in conn.execute(
            """
            SELECT agent_id, count(*), array_agg(DISTINCT prompt_sha256),
                array_agg(DISTINCT model_requested), array_agg(DISTINCT model_served),
                sum(cost_usd)
            FROM council_calls WHERE run_id = %s GROUP BY agent_id
            """,
            (run_id,),
        )
    ]
    order = {a: i for i, a in enumerate((*COUNCIL_ORDER, "verifier", "chair"))}
    calls.sort(key=lambda c: order.get(c.agent_id, len(order)))
    calc = conn.execute(
        "SELECT count(*) FROM council_calc_calls WHERE run_id = %s", (run_id,)
    ).fetchone()
    return AuditView(
        run_id=run_id,
        pack_sha256=pack_sha,
        setup=setup,
        started_at=started_at,
        calls=calls,
        calc_calls=int(calc[0]) if calc else 0,
    )


def _history(conn: Conn, isin: str, limit: int = 20) -> list[RunRef]:
    return [
        RunRef(run_id=r, as_of=d, action=a, at=t)
        for r, d, a, t in conn.execute(
            "SELECT run_id, as_of, action, at FROM council_verdicts WHERE isin = %s "
            "ORDER BY as_of DESC, id DESC LIMIT %s",
            (isin, limit),
        )
    ]
