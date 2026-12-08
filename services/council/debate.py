"""Rounds 2 and 3 (SPEC section 7, steps 4 and 5): what each agent is shown, and the
extra checks on its reply. No LLM call is made here; the runner makes them.

Round 2, cross-examination. Each agent with a valid Round 1 output sees the other
members' Round 1 outputs, anonymised as A to F, with the verifier's label on every key
point. The labels are shuffled per viewer (seeded by run and viewer, and stored), so a
label never identifies an agent across viewers. Each agent may rebut up to 2 claims,
referenced by member and point number, then keeps or revises its score with a reason.

Forced dissent. The analysts' majority is the side (bull: score of +15 or more, bear:
-15 or less, neutral in between) held by more than half of the analysts with a valid
Round 1 output. An advocate on a different side must rebut the majority's two strongest
claims: key points on the majority's side that the verifier didn't mark false, ranked
verified first, then by the owner's weight w x c.

Round 3 runs only when D over the analysts exceeds 35 after Round 2, and covers only the
three most contested analyst claims: the Round 1 key points rebutted most often in Round
2, ties going to the claim whose owner sits furthest from the interim conviction C.
"""

import json
import random
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from services.council.agent import AGENTS_DIR, AgentResult, Brief, RunContext
from services.council.schemas import ANALYSTS, CalcEvidence, DataEvidence, OpinionOut
from services.council.verifier import Label

LABELS = ("A", "B", "C", "D", "E", "F")
BULL_AT, BEAR_AT = 15, -15  # the stance bands: ACCUMULATE and up, REDUCE and down
ROUND3_DISPERSION = 35.0
CONTESTED = 3
FORCED = 2
Side = Literal["bull", "bear", "neutral"]
Point = tuple[str, int]  # (agent_id, 1-based key point number in its Round 1 output)


def side(score: float) -> Side:
    return "bull" if score >= BULL_AT else "bear" if score <= BEAR_AT else "neutral"


def instructions(round_no: int) -> str:
    return (AGENTS_DIR / f"_round{round_no}.md").read_text(encoding="utf-8").strip()


# --- Who is who ------------------------------------------------------------------------------


def peer_labels(run_id: int, viewer: str, agents: Sequence[str]) -> dict[str, str]:
    """label -> agent_id for the other agents, shuffled per run and viewer."""
    others = [a for a in agents if a != viewer]
    if len(others) > len(LABELS):
        raise ValueError("at most six peers can be labelled")
    random.Random(f"{run_id}:{viewer}").shuffle(others)
    return dict(zip(LABELS, others, strict=False))


def store_peer_labels(ctx: RunContext, viewer: str, labels: Mapping[str, str]) -> None:
    for label, agent_id in labels.items():
        ctx.conn.execute(
            "INSERT INTO council_peer_labels (run_id, viewer, label, agent_id) "
            "VALUES (%s, %s, %s, %s)",
            (ctx.run_id, viewer, label, agent_id),
        )


# --- What an agent is shown ---------------------------------------------------------------------


def _label_of(labels: Sequence[Label], agent_id: str, round_no: int, point: int) -> Label | None:
    return next(
        (
            x
            for x in labels
            if x.claim.agent_id == agent_id
            and x.claim.round == round_no
            and x.claim.kind == "key_point"
            and x.claim.idx == point
        ),
        None,
    )


def shown_output(
    result: AgentResult,
    labels: Sequence[Label],
    tool_record: Callable[[str, str], dict[str, Any] | None],
    *,
    own: bool,
) -> dict[str, Any]:
    """One output as another member sees it. A peer's tool ids are replaced by what the
    tool computed, since only the owner may cite them."""
    o = result.opinion
    assert o is not None
    points = []
    for i, kp in enumerate(o.key_points, 1):
        evidence: list[Any] = []
        for ev in kp.evidence:
            if isinstance(ev, DataEvidence):
                evidence.append({"field": ev.field})
            elif isinstance(ev, CalcEvidence):
                evidence.append(
                    {"id": ev.id}
                    if own
                    else {"tool result": tool_record(result.agent_id, ev.id) or "not found"}
                )
            else:
                evidence.append({"url": ev.url})
        lab = _label_of(labels, result.agent_id, result.round, i)
        points.append(
            {
                "point": i,
                "claim": kp.claim,
                "direction": kp.direction,
                "evidence": evidence,
                "verifier": lab.label if lab else "not checked",
                "verifier_reason": lab.reason if lab else "",
            }
        )
    out: dict[str, Any] = {
        "score": o.score,
        "stance": o.stance,
        "confidence": o.confidence,
        "horizon_months": o.horizon_months,
        "thesis": o.thesis,
        "key_points": points,
        "risks": o.risks,
        "would_change_my_mind": o.would_change_my_mind,
    }
    if o.scenarios:
        out["scenarios"] = [s.model_dump() for s in o.scenarios]
    if o.score_change_reason:
        out["score_change_reason"] = o.score_change_reason
    return out


def _dump(x: Any) -> str:
    return json.dumps(x, ensure_ascii=False, indent=1)


# --- Forced dissent ------------------------------------------------------------------------------


def majority(results: Sequence[AgentResult]) -> Side | None:
    """The side held by more than half of the analysts with a valid output."""
    sides = [side(r.opinion.score) for r in results if r.agent_id in ANALYSTS and r.opinion]
    if not sides:
        return None
    top, n = Counter(sides).most_common(1)[0]
    return top if n * 2 > len(sides) else None


_LABEL_RANK = {"verified": 0, "unverified": 1, "not checked": 2}
_DIRECTION = {"bull": "+", "bear": "-", "neutral": "0"}


def strongest_claims(
    results: Sequence[AgentResult],
    labels: Sequence[Label],
    weights: Mapping[str, float],
    held: Side,
    n: int = FORCED,
) -> list[Point]:
    """The majority's strongest claims: its analysts' key points on its side, not marked
    false, verified first, then by the owner's w x c."""
    ranked: list[tuple[tuple[int, float, int, int], Point]] = []
    for r in results:
        o = r.opinion
        if r.agent_id not in ANALYSTS or o is None or side(o.score) != held:
            continue
        for i, kp in enumerate(o.key_points, 1):
            if kp.direction != _DIRECTION[held]:
                continue
            lab = _label_of(labels, r.agent_id, r.round, i)
            name = lab.label if lab else "not checked"
            if name == "false":
                continue
            weight = weights.get(r.agent_id, 0.0) * o.confidence
            order = (_LABEL_RANK[name], -weight, ANALYSTS.index(r.agent_id), i)
            ranked.append((order, (r.agent_id, i)))
    return [p for _, p in sorted(ranked)[:n]]


# --- Checks on a debate reply -----------------------------------------------------------------


def rebuttal_check(
    allowed: Mapping[Point, str], forced: Sequence[Point], labels: Mapping[str, str]
) -> Callable[[OpinionOut], list[str]]:
    """`allowed`: the points this agent may rebut, with how they were shown (e.g. "C2").
    `forced`: points it must rebut. `labels`: label -> agent_id for this viewer."""

    def check(out: OpinionOut) -> list[str]:
        errors: list[str] = []
        seen: set[Point] = set()
        for i, rb in enumerate(out.rebuttals or [], 1):
            agent_id = labels.get(rb.target)
            point = (agent_id, rb.point) if agent_id else None
            if point is None or point not in allowed:
                errors.append(
                    f"rebuttal {i} targets {rb.target}{rb.point}, which is not a claim you "
                    f"can rebut this round (choose from {', '.join(sorted(allowed.values()))})"
                )
            elif point in seen:
                errors.append(f"rebuttal {i} repeats a rebuttal of {rb.target}{rb.point}")
            else:
                seen.add(point)
        missing = [allowed[p] for p in forced if p not in seen]
        if missing:
            errors.append(
                "you disagree with the analysts' majority, so you must rebut its strongest "
                f"claims: {', '.join(missing)} not rebutted"
            )
        return errors

    return check


# --- Round 2 -------------------------------------------------------------------------------------


@dataclass
class Plan:
    """The briefs for one debate round, and each viewer's label map."""

    briefs: dict[str, Brief] = field(default_factory=dict)
    labels: dict[str, dict[str, str]] = field(default_factory=dict)  # viewer -> label -> agent
    forced: dict[str, list[Point]] = field(default_factory=dict)
    contested: list[Point] = field(default_factory=list)

    def attacked(
        self, viewer: str, results: Mapping[str, AgentResult]
    ) -> Callable[[str, int], str | None]:
        """For the verifier: the text of the Round 1 claim a viewer's rebuttal targets."""

        def text(label: str, point: int) -> str | None:
            agent_id = self.labels.get(viewer, {}).get(label)
            r = results.get(agent_id) if agent_id else None
            if r is None or r.opinion is None or not 1 <= point <= len(r.opinion.key_points):
                return None
            return r.opinion.key_points[point - 1].claim

        return text


def _fetched(result: AgentResult) -> list[str]:
    return sorted(result.sources.texts)


def round2(
    ctx: RunContext,
    round1: Sequence[AgentResult],
    labels: Sequence[Label],
    weights: Mapping[str, float],
    tool_record: Callable[[str, str], dict[str, Any] | None],
    agents: Sequence[str],
) -> Plan:
    plan = Plan()
    valid = {r.agent_id: r for r in round1 if r.opinion is not None}
    held = majority(round1)
    strongest = strongest_claims(round1, labels, weights, held) if held else []
    for viewer in agents:
        own = valid.get(viewer)
        if own is None or own.opinion is None:
            continue  # no Round 1 output to defend or revise
        mapping = peer_labels(ctx.run_id, viewer, agents)
        store_peer_labels(ctx, viewer, mapping)
        plan.labels[viewer] = mapping
        peers: list[dict[str, Any]] = []
        allowed: dict[Point, str] = {}
        for label, agent_id in mapping.items():
            r = valid.get(agent_id)
            if r is None or r.opinion is None:
                continue
            peers.append({"member": label} | shown_output(r, labels, tool_record, own=False))
            for i in range(1, len(r.opinion.key_points) + 1):
                allowed[(agent_id, i)] = f"{label}{i}"
        forced: list[Point] = []
        if viewer not in ANALYSTS and held and side(own.opinion.score) != held:
            forced = [p for p in strongest if p in allowed]
        plan.forced[viewer] = forced
        parts = [
            instructions(2),
            "Your Round 1 output:\n" + _dump(shown_output(own, labels, tool_record, own=True)),
            "The other members' Round 1 outputs:\n" + _dump(peers),
        ]
        if fetched := _fetched(own):
            parts.append(
                "Pages you retrieved in Round 1 (fetch again to cite):\n"
                + "\n".join(f"- {u}" for u in fetched)
            )
        if forced:
            parts.append(
                f"The analysts' majority is {held}, and your Round 1 view is "
                f"{side(own.opinion.score)}. You must use your rebuttals on the majority's "
                f"strongest claims: {' and '.join(allowed[p] for p in forced)}."
            )
        plan.briefs[viewer] = Brief(
            "\n\n".join(parts), own.opinion.score, rebuttal_check(allowed, forced, mapping)
        )
    return plan


# --- Round 3 -------------------------------------------------------------------------------------


def contested_claims(
    round1: Mapping[str, AgentResult],
    round2: Sequence[AgentResult],
    plan2: Plan,
    conviction: float,
    n: int = CONTESTED,
) -> list[Point]:
    """The analyst claims rebutted most often in Round 2; ties go to the claim whose
    owner's Round 1 score is furthest from the interim conviction."""
    hits: Counter[Point] = Counter()
    for r in round2:
        for rb in r.opinion.rebuttals or [] if r.opinion else []:
            agent_id = plan2.labels.get(r.agent_id, {}).get(rb.target)
            if agent_id:
                hits[(agent_id, rb.point)] += 1
    pool: list[tuple[tuple[int, float, int, int], Point]] = []
    for agent_id in ANALYSTS:
        first = round1.get(agent_id)
        if first is None or first.opinion is None:
            continue
        distance = abs(first.opinion.score - conviction)
        for i in range(1, len(first.opinion.key_points) + 1):
            pool.append(
                ((-hits[(agent_id, i)], -distance, ANALYSTS.index(agent_id), i), (agent_id, i))
            )
    return [p for _, p in sorted(pool)[:n]]


def round3(
    ctx: RunContext,
    round1: Mapping[str, AgentResult],
    latest: Mapping[str, AgentResult],
    round2: Sequence[AgentResult],
    plan2: Plan,
    labels: Sequence[Label],
    conviction: float,
) -> Plan:
    """Briefs for every agent with a valid Round 2 output."""
    plan = Plan(contested=contested_claims(round1, round2, plan2, conviction))
    rebuttals: dict[Point, list[tuple[str, int, str]]] = {p: [] for p in plan.contested}
    for r in round2:
        for j, rb in enumerate(r.opinion.rebuttals or [] if r.opinion else [], 1):
            agent_id = plan2.labels.get(r.agent_id, {}).get(rb.target)
            if agent_id and (agent_id, rb.point) in rebuttals:
                rebuttals[(agent_id, rb.point)].append((r.agent_id, j, rb.rebuttal))
    for viewer, own in latest.items():
        if own.round != 2 or own.opinion is None or viewer not in plan2.labels:
            continue
        mapping = plan2.labels[viewer]
        name = {agent_id: label for label, agent_id in mapping.items()}
        allowed: dict[Point, str] = {}
        shown = []
        for n, (owner, point) in enumerate(plan.contested, 1):
            r1 = round1[owner].opinion
            assert r1 is not None
            lab = _label_of(labels, owner, 1, point)
            who = "you" if owner == viewer else name[owner]
            if owner != viewer:
                allowed[(owner, point)] = f"{name[owner]}{point}"
            shown.append(
                {
                    "contested_claim": n,
                    "member": who,
                    "point": point,
                    "claim": r1.key_points[point - 1].claim,
                    "verifier": lab.label if lab else "not checked",
                    "verifier_reason": lab.reason if lab else "",
                    "rebuttals": [
                        {
                            "by": "you" if by == viewer else name.get(by, "?"),
                            "rebuttal": text,
                            "verifier": (
                                lab2.label
                                if (lab2 := _rebuttal_label(labels, by, j)) is not None
                                else "not checked"
                            ),
                        }
                        for by, j, text in rebuttals[(owner, point)]
                    ],
                }
            )
        scores = [
            {"member": "you" if a == viewer else name[a], "score": r.opinion.score}
            for a, r in latest.items()
            if r.opinion is not None and (a == viewer or a in name)
        ]
        parts = [
            instructions(3),
            "The contested claims:\n" + _dump(shown),
            "Scores after Round 2:\n" + _dump(scores),
            "Your Round 2 output:\n"
            + _dump(shown_output(own, labels, lambda a, i: None, own=True)),
        ]
        plan.labels[viewer] = mapping
        plan.briefs[viewer] = Brief(
            "\n\n".join(parts), own.opinion.score, rebuttal_check(allowed, [], mapping)
        )
    return plan


def _rebuttal_label(labels: Sequence[Label], agent_id: str, idx: int) -> Label | None:
    return next(
        (
            x
            for x in labels
            if x.claim.agent_id == agent_id
            and x.claim.round == 2
            and x.claim.kind == "rebuttal"
            and x.claim.idx == idx
        ),
        None,
    )
