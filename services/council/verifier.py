"""The verifier (SPEC section 7, step 3): label every claim verified, unverified or false.

Code has already checked that each number in a claim matches a cited value within 0.5%
(validator.py). The verifier judges what code can't: direction, period, subject and
framing. Code does the evidence work first, so the model never has to look anything up:
each claim goes to it with its cited pack values, calc and valuation results (inputs,
assumptions and outputs) and the matching parts of fetched pages.

Code also labels without the model where it can:
- a claim with no evidence is `unverified` ("code");
- a key point repeated unchanged from an earlier round keeps its label ("carried");
- if the verifier call fails or its reply stays malformed after one retry, its claims are
  `unverified` ("fallback"): a failed check must not invent a penalty, and must not
  certify a claim either.

The labels feed f, the share of an analyst's key points marked false (aggregate.py), and
the debate: Round 2 agents see the label of every claim they might attack.
"""

import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import ValidationError

from services.council.agent import (
    AgentResult,
    RunContext,
    ask,
    caller,
    parse_json_object,
)
from services.council.schemas import (
    VERIFIER_SCHEMA,
    CalcEvidence,
    ClaimLabel,
    DataEvidence,
    Evidence,
    VerifierOut,
)
from services.council.validator import Sources, find_numbers, norm_url

MAX_CLAIMS_PER_CALL = 30
EVIDENCE_CHARS = 1_500  # per cited item
PAGE_WINDOW = 300  # characters either side of a number found on a fetched page
Kind = Literal["key_point", "rebuttal"]
LabelledBy = Literal["verifier", "code", "carried", "fallback"]


@dataclass(frozen=True)
class Claim:
    agent_id: str
    round: int
    kind: Kind
    idx: int  # 1-based within its kind
    text: str
    direction: str | None  # key points only
    evidence: tuple[Evidence, ...]
    reply_to: str | None = None  # a rebuttal: the text of the claim it attacks

    @property
    def key(self) -> str:
        return f"{self.agent_id}:r{self.round}:{'k' if self.kind == 'key_point' else 'b'}{self.idx}"

    def same_point(self, other: "Claim") -> bool:
        """The same key point, word for word and with the same evidence."""
        return (
            self.kind == other.kind == "key_point"
            and self.agent_id == other.agent_id
            and self.text.strip() == other.text.strip()
            and self.direction == other.direction
            and self.evidence == other.evidence
        )


@dataclass(frozen=True)
class Label:
    claim: Claim
    label: ClaimLabel
    reason: str
    by: LabelledBy


def claims_of(
    result: AgentResult, attacked: Callable[[str, int], str | None] = lambda t, p: None
) -> list[Claim]:
    """The key points and rebuttals of one valid output. `attacked(label, point)` gives the
    text of the claim a rebuttal targets, if known."""
    o = result.opinion
    if o is None:
        return []
    out = [
        Claim(
            result.agent_id,
            result.round,
            "key_point",
            i,
            kp.claim,
            kp.direction,
            tuple(kp.evidence),
        )
        for i, kp in enumerate(o.key_points, 1)
    ]
    out += [
        Claim(
            result.agent_id,
            result.round,
            "rebuttal",
            i,
            rb.rebuttal,
            None,
            tuple(rb.evidence),
            attacked(rb.target, rb.point),
        )
        for i, rb in enumerate(o.rebuttals or [], 1)
    ]
    return out


# --- Evidence, resolved by code ------------------------------------------------------------


def pack_value(data: Mapping[str, Any], path: str) -> Any:
    node: Any = data
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _clip(text: str, limit: int = EVIDENCE_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def page_excerpt(texts: Sequence[str], claim: str) -> str:
    """The parts of a fetched page around the numbers the claim uses; the page's start
    when none of them appear."""
    page = "\n".join(texts)
    if not page:
        return ""
    windows: list[tuple[int, int]] = []
    for mention in find_numbers(claim):
        token = mention.text.split()[0].rstrip("%")
        start = page.find(token)
        if start >= 0:
            windows.append((max(0, start - PAGE_WINDOW), start + len(token) + PAGE_WINDOW))
    if not windows:
        return _clip(page)
    windows.sort()
    merged = [windows[0]]
    for a, b in windows[1:]:
        if a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return _clip(" … ".join(page[a:b] for a, b in merged), EVIDENCE_CHARS * 2)


@dataclass(frozen=True)
class EvidenceBook:
    """Where cited evidence is looked up: the pack, each agent's tool logs, and the pages
    each output's calls retrieved."""

    pack: Mapping[str, Any]
    tool_record: Callable[[str, str], dict[str, Any] | None]  # (agent, id) -> record
    sources: Mapping[tuple[str, int], Sources]  # (agent, round) -> retrieved pages

    def resolve(self, claim: Claim, ev: Evidence) -> dict[str, Any]:
        if isinstance(ev, DataEvidence):
            value = pack_value(self.pack, ev.field)
            shown = "not in the data pack" if value is None else _clip(json.dumps(value))
            return {"cites": f"data pack field {ev.field}", "value": shown}
        if isinstance(ev, CalcEvidence):
            record = self.tool_record(claim.agent_id, ev.id)
            return {
                "cites": f"tool result {ev.id}",
                "result": record if record is not None else "no such result was logged",
            }
        found = self.sources.get((claim.agent_id, claim.round), Sources()).texts.get(
            norm_url(ev.url)
        )
        if found is None:
            return {"cites": ev.url, "page": "not retrieved in this response"}
        excerpt = page_excerpt(found, claim.text)
        return {"cites": ev.url, "page": excerpt or "retrieved, but no readable text"}


def tool_record_lookup(ctx: RunContext) -> Callable[[str, str], dict[str, Any] | None]:
    def lookup(agent_id: str, result_id: str) -> dict[str, Any] | None:
        calc, valuation = ctx.tools.get(agent_id, (None, None))
        for r in calc.log if calc is not None else []:
            if r.id == result_id:
                return {"expression": r.expression, "inputs": r.inputs, "value": r.value}
        for d in valuation.log if valuation is not None else []:
            if d.id == result_id:
                return {
                    "tool": d.tool,
                    "facts": d.facts,
                    "assumptions (chosen by the agent)": d.assumptions,
                    "outputs": d.outputs,
                }
        return None

    return lookup


def request_text(claims: Sequence[Claim], book: EvidenceBook) -> tuple[str, dict[str, Claim]]:
    """The user message for one verifier call, and the short ids it uses."""
    ids: dict[str, Claim] = {}
    items = []
    for n, c in enumerate(claims, 1):
        cid = f"c{n}"
        ids[cid] = c
        item: dict[str, Any] = {"id": cid, "claim": c.text}
        if c.direction is not None:
            item["direction"] = {"+": "for owning", "-": "against owning", "0": "neutral"}[
                c.direction
            ]
        if c.reply_to is not None:
            item["in_reply_to"] = c.reply_to
        item["evidence"] = [book.resolve(c, ev) for ev in c.evidence]
        items.append(item)
    text = (
        f"Label each of these {len(items)} claims. Money is in crore of rupees and "
        "percentages are in percent unless the field name says otherwise. Fiscal years "
        "end in March.\n\n" + json.dumps({"claims": items}, ensure_ascii=False, indent=1)
    )
    return text, ids


def parse_labels(ids: Iterable[str]) -> Callable[[str], tuple[VerifierOut | None, list[str]]]:
    expected = set(ids)

    def parse(text: str) -> tuple[VerifierOut | None, list[str]]:
        raw = parse_json_object(text)
        if raw is None:
            return None, ["the reply was not a JSON object"]
        try:
            out = VerifierOut.model_validate(raw)
        except ValidationError as e:
            return None, [f"schema: {err['msg']}" for err in e.errors()]
        got = [x.id for x in out.labels]
        errors = []
        if missing := sorted(expected - set(got)):
            errors.append(f"labels missing for {', '.join(missing)}")
        if extra := sorted(set(got) - expected):
            errors.append(f"labels for unknown ids {', '.join(extra)}")
        if len(got) != len(set(got)):
            errors.append("an id was labelled more than once")
        return (None, errors) if errors else (out, [])

    return parse


# --- One verifier pass -------------------------------------------------------------------------


def verify(
    ctx: RunContext,
    claims: Sequence[Claim],
    book: EvidenceBook,
    *,
    round_no: int,
    earlier: Sequence[Label] = (),
) -> list[Label]:
    """Label the claims of one round, store the labels, and return them in claim order."""
    labels: dict[str, Label] = {}
    pending: list[Claim] = []
    for c in claims:
        prior = next((x for x in earlier if c.same_point(x.claim)), None)
        if prior is not None:
            labels[c.key] = Label(c, prior.label, prior.reason, "carried")
        elif not c.evidence:
            labels[c.key] = Label(c, "unverified", "no evidence cited", "code")
        else:
            pending.append(c)
    agent = caller(ctx, "verifier", round_no, VERIFIER_SCHEMA)
    stopped: str | None = None
    for start in range(0, len(pending), MAX_CLAIMS_PER_CALL):
        chunk = pending[start : start + MAX_CLAIMS_PER_CALL]
        if stopped is None:
            text, ids = request_text(chunk, book)
            status, out, errors, _ = ask(agent, text, parse_labels(ids))
            if out is not None:
                for x in out.labels:
                    c = ids[x.id]
                    labels[c.key] = Label(c, x.label, x.reason.strip(), "verifier")
                continue
            if status in ("BUDGET", "REFUSED", "FAILED"):
                stopped = f"verifier {status.lower()}: {errors[0] if errors else ''}".strip()
            reason = stopped or f"verifier reply invalid: {'; '.join(errors)[:200]}"
        else:
            reason = stopped
        for c in chunk:
            labels[c.key] = Label(c, "unverified", reason, "fallback")
    ordered = [labels[c.key] for c in claims]
    store(ctx, ordered)
    return ordered


def store(ctx: RunContext, labels: Sequence[Label]) -> None:
    for x in labels:
        c = x.claim
        ctx.conn.execute(
            "INSERT INTO council_claim_labels (run_id, agent_id, round, kind, idx, claim, "
            "label, reason, labelled_by, at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                ctx.run_id,
                c.agent_id,
                c.round,
                c.kind,
                c.idx,
                c.text,
                x.label,
                x.reason,
                x.by,
                ctx.now(),
            ),
        )


def false_share(labels: Iterable[Label], agent_id: str, round_no: int) -> float:
    """f: the share of an output's key points the verifier marked false."""
    points = [
        x
        for x in labels
        if x.claim.agent_id == agent_id
        and x.claim.round == round_no
        and x.claim.kind == "key_point"
    ]
    return sum(x.label == "false" for x in points) / len(points) if points else 0.0
