"""The Chair (SPEC section 7, step 6): a summary and a dissent note, in words.

The verdict is computed before the Chair is called, and the Chair can't change it. Code
checks the reply: the summary must name the computed action, and every number in either
text must match (within 0.5%) a number in the verdict as shown, or a number in the parts of
the agents' final outputs the validator checked (thesis, key points, score change reason,
scenarios). A reply that fails is sent back once; after that the verdict stands without
a summary.
"""

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from services.council.agent import AgentResult, RunContext, ask, caller, parse_json_object
from services.council.schemas import (
    ADVOCATES,
    AGENT_NAMES,
    ANALYSTS,
    CHAIR_SCHEMA,
    ChairOut,
    Verdict,
)
from services.council.validator import find_numbers, matches
from services.council.verifier import Label


@dataclass
class ChairResult:
    status: str  # VALID, INVALID, REFUSED, FAILED, BUDGET
    summary: str | None = None
    dissent: str | None = None
    errors: list[str] = field(default_factory=list)


def verdict_display(v: Verdict) -> dict[str, Any]:
    """The verdict exactly as the page shows it; the Chair copies from here."""

    def num(x: float | None, fmt: str) -> str | None:
        return None if x is None else format(x, fmt)

    return {
        "action": v.action,
        "conviction_C": num(v.conviction, "+.2f"),
        "dispersion_D": num(v.dispersion, ".2f"),
        "consensus_K": num(v.consensus, ".3f"),
        "confidence_Q": num(v.confidence, ".3f"),
        "max_allocation_pct": num(v.allocation_pct, ".2f"),
        "advocate_gap_G": num(v.advocate_gap, "+.0f"),
        "analysts_counted": v.analysts_counted,
        "analysts_total": len(ANALYSTS),
    }


def allowed_numbers(v: Verdict, finals: Mapping[str, AgentResult]) -> list[float]:
    out: list[float] = [float(len(ANALYSTS)), float(len(ANALYSTS) + len(ADVOCATES))]
    for x in (v.conviction, v.dispersion, v.consensus, v.confidence, v.advocate_gap):
        if x is not None:
            out += [x, round(x), round(x, 1), round(x, 2), round(x, 3)]
    if v.consensus is not None:
        out.append(v.consensus * 100)
    if v.confidence is not None:
        out.append(v.confidence * 100)
    out += [v.allocation_pct, round(v.allocation_pct, 1), float(v.analysts_counted)]
    for r in finals.values():
        o = r.opinion
        if o is None:
            continue
        out += [float(o.score), o.confidence, o.confidence * 100, float(o.horizon_months)]
        # Only text the validator number-checked. would_change_my_mind and risks hold
        # hypothetical thresholds nobody checks, so their numbers can't back the Chair.
        texts = [o.thesis, *(kp.claim for kp in o.key_points)]
        texts += [o.score_change_reason or "", *(s.thesis for s in o.scenarios or [])]
        out += [c for t in texts for m in find_numbers(t) for c in m.candidates]
    return out


def brief(v: Verdict, finals: Mapping[str, AgentResult], labels: Sequence[Label]) -> str:
    agents = []
    for agent_id in (*ANALYSTS, *ADVOCATES):
        r = finals.get(agent_id)
        entry: dict[str, Any] = {
            "agent": AGENT_NAMES[agent_id],
            "role": "analyst (votes)" if agent_id in ANALYSTS else "advocate (no vote)",
        }
        if r is None or r.opinion is None:
            entry["output"] = "no valid output"
        else:
            o = r.opinion
            marked = {
                x.claim.idx: x.label
                for x in labels
                if x.claim.agent_id == agent_id
                and x.claim.round == r.round
                and x.claim.kind == "key_point"
            }
            entry |= {
                "final_round": r.round,
                "score": o.score,
                "stance": o.stance,
                "confidence": o.confidence,
                "thesis": o.thesis,
                "key_points": [
                    {
                        "claim": kp.claim,
                        "direction": kp.direction,
                        "verifier": marked.get(i, "not checked"),
                    }
                    for i, kp in enumerate(o.key_points, 1)
                ],
                "would_change_my_mind": o.would_change_my_mind,
            }
            if o.score_change_reason:
                entry["score_change_reason"] = o.score_change_reason
        agents.append(entry)
    return (
        "The computed verdict (don't change it):\n"
        + json.dumps(verdict_display(v), indent=1)
        + "\n\nThe agents' final outputs:\n"
        + json.dumps(agents, ensure_ascii=False, indent=1)
    )


def parse_chair(
    v: Verdict, allowed: Sequence[float]
) -> Callable[[str], tuple[ChairOut | None, list[str]]]:
    def parse(text: str) -> tuple[ChairOut | None, list[str]]:
        raw = parse_json_object(text)
        if raw is None:
            return None, ["the reply was not a JSON object"]
        try:
            out = ChairOut.model_validate(raw)
        except ValidationError as e:
            return None, [f"schema: {err['msg']}" for err in e.errors()]
        errors = []
        if v.action not in out.summary:
            errors.append(f'the summary must state the computed action "{v.action}"')
        for where, text_ in (("summary", out.summary), ("dissent note", out.dissent_note)):
            for m in find_numbers(text_):
                if not matches(m.candidates, allowed):
                    errors.append(
                        f"{where}: {m.text!r} is not in the verdict or the agents' outputs"
                    )
        return (None, errors) if errors else (out, [])

    return parse


def write(
    ctx: RunContext,
    verdict: Verdict,
    finals: Mapping[str, AgentResult],
    labels: Sequence[Label],
    round_no: int,
) -> ChairResult:
    agent = caller(ctx, "chair", round_no, CHAIR_SCHEMA)
    status, out, errors, _ = ask(
        agent,
        brief(verdict, finals, labels),
        parse_chair(verdict, allowed_numbers(verdict, finals)),
    )
    if out is None:
        return ChairResult(status, errors=errors)
    return ChairResult(status, out.summary.strip(), out.dissent_note.strip())
