"""A fake Claude API for council tests.

It returns real SDK message objects, so the runner reads exactly the shapes the API sends.
`FakeMessages` replays one script; `Router` gives each council agent its own script and
is safe to call from the Round 1 worker threads.
"""

import copy
import json
import re
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from types import SimpleNamespace
from typing import Any

from anthropic.types.beta import BetaMessage
from anthropic.types.beta.messages import BetaMessageBatchIndividualResponse

from services.council.agent import COUNCIL, jsonable, prompt_text
from services.council.schemas import stance_for
from services.council.tools import dcf

HAIKU, SONNET = "claude-haiku-5-5", "claude-sonnet-5-5"

Step = dict[str, Any] | Exception | Callable[[dict[str, Any]], dict[str, Any]]


class FakeMessages:
    """Stands in for `anthropic.Anthropic().beta.messages`: replays a script."""

    def __init__(self, script: Sequence[Step]) -> None:
        self.script = list(script)
        self.requests: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> BetaMessage:
        request = copy.deepcopy(jsonable(kwargs))
        self.requests.append(request)
        if not self.script:
            raise AssertionError("the runner made more calls than the script has")
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        if callable(step):
            step = step(request)
        return BetaMessage.model_validate(step)


def msg(
    content: list[dict[str, Any]],
    stop: str = "end_turn",
    *,
    model: str = HAIKU,
    searches: int = 0,
    fetches: int = 0,
    thinking: int = 0,
) -> dict[str, Any]:
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": model,
        "stop_reason": stop,
        "stop_sequence": None,
        "content": content,
        "usage": {
            "input_tokens": 9000,
            "output_tokens": 700,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 8000,
            "server_tool_use": {"web_search_requests": searches, "web_fetch_requests": fetches},
            "output_tokens_details": {"thinking_tokens": thinking},
        },
    }


def text(t: str) -> dict[str, Any]:
    return {"type": "text", "text": t}


def opinion(
    key_points: list[dict[str, Any]],
    *,
    score: int = 10,
    stance: str = "HOLD",
    thesis: str = "Delivery on guidance can't be judged yet; no governance red flags.",
) -> str:
    return json.dumps(
        {
            "score": score,
            "stance": stance,
            "confidence": 0.6,
            "horizon_months": 12,
            "thesis": thesis,
            "key_points": key_points,
            "risks": ["Auditor concerns resurface"],
            "would_change_my_mind": ["Two quarters of meeting stated margin guidance"],
            "data_gaps": ["Fewer than 3 evaluated guidance targets"],
            "scenarios": None,
            "rebuttals": None,
            "score_change_reason": None,
        }
    )


def kp(claim: str, *evidence: dict[str, str], direction: str = "0") -> dict[str, Any]:
    return {"claim": claim, "direction": direction, "evidence": list(evidence)}


def data(path: str) -> dict[str, str]:
    return {"type": "data", "field": path}


HEADINGS = {prompt_text(a).splitlines()[0]: a for a in (*COUNCIL, "verifier", "chair")}
PAT = "financials.annual.FY26.pat_cr"
RATES: dict[str, Any] = {
    "cash_flow_field": PAT,
    "market_value_field": "price.mcap_cr",
    "cost_of_equity_pct": 13,
    "terminal_growth_pct": 5,
    "years": 10,
}
SCENARIO_RATES: dict[str, Any] = RATES | {
    "scenarios": [
        {"name": "bear", "probability": 0.25, "growth_pct": 5},
        {"name": "base", "probability": 0.5, "growth_pct": 18},
        {"name": "bull", "probability": 0.25, "growth_pct": 30},
    ]
}


class Router:
    """A thread-safe fake API: each call goes to its agent's script, found by the first
    line of the system prompt. `order` records which agent made each call."""

    def __init__(self, scripts: Mapping[str, Sequence[Step]]) -> None:
        self.fakes = {a: FakeMessages(s) for a, s in scripts.items()}
        self.order: list[str] = []
        self.lock = threading.Lock()

    def create(self, **kwargs: Any) -> BetaMessage:
        agent = HEADINGS[kwargs["system"][0]["text"].splitlines()[0]]
        with self.lock:
            self.order.append(agent)
        return self.fakes[agent].create(**kwargs)


def plain(score: int) -> str:
    return opinion(
        [kp("The scorecard has too few verified targets to judge", data("mgmt.guidance"))],
        score=score,
        stance=stance_for(score),
    )


def tool_use(name: str, request: dict[str, Any], tid: str) -> dict[str, Any]:
    return {"type": "tool_use", "id": tid, "name": name, "input": request}


def tool_results(request: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """tool_use_id -> the parsed tool result the runner sent back."""
    return {
        b["tool_use_id"]: json.loads(b["content"])
        for b in request["messages"][-1]["content"]
        if b.get("type") == "tool_result"
    }


def deep_opinion(implied: float, upside: float) -> str:
    out = json.loads(
        opinion(
            [
                kp(
                    f"At a 13% cost of equity the price implies {implied:.2f}% a year profit "
                    "growth for 10 years",
                    {"type": "calc", "id": "dcf_1"},
                    direction="-",
                ),
                kp(
                    f"The probability-weighted value is {abs(upside):.2f}% "
                    f"{'below' if upside < 0 else 'above'} the market value",
                    {"type": "calc", "id": "dcf_2"},
                    direction="-" if upside < 0 else "+",
                ),
            ],
            score=-30,
            stance="REDUCE",
            thesis="The price asks for more profit growth than the scenarios support.",
        )
    )
    out["scenarios"] = [
        {"name": "bull", "probability": 0.25, "thesis": "Growth holds near the recent pace."},
        {"name": "base", "probability": 0.5, "thesis": "Growth slows as the base gets larger."},
        {"name": "bear", "probability": 0.25, "thesis": "Margins compress and growth stalls."},
    ]
    return json.dumps(out)


def deep_final(request: dict[str, Any]) -> dict[str, Any]:
    results = tool_results(request)
    implied = results["toolu_r"]["outputs"]["implied_growth_pct"]
    upside = results["toolu_s"]["outputs"]["expected_upside_pct"]
    return msg([text(deep_opinion(implied, upside))], model=SONNET, thinking=5_000)


SCORES: dict[str, int] = {a: s for a, s in zip(COUNCIL, (30, -20, -30, 0, 5, -5, 10), strict=True)}


def round1_scripts(
    first: Callable[[Step], Step] = lambda step: step, scores: Mapping[str, int] = SCORES
) -> dict[str, list[Step]]:
    """One script per agent. `first` wraps each agent's first step. The Deep Reasoner
    always scores -30."""
    scripts: dict[str, list[Step]] = {
        a: [first(msg([text(plain(scores[a]))], thinking=400))]
        for a in COUNCIL
        if a != "deep_reasoner"
    }
    scripts["deep_reasoner"] = [
        first(
            msg(
                [
                    tool_use(dcf.REVERSE_DCF, RATES, "toolu_r"),
                    tool_use(dcf.SCENARIOS, SCENARIO_RATES, "toolu_s"),
                ],
                "tool_use",
                model=SONNET,
                thinking=9_000,
            )
        ),
        deep_final,
    ]
    return scripts


def claims_in(request: dict[str, Any]) -> list[dict[str, Any]]:
    """The claims a verifier request asks about."""
    content = request["messages"][0]["content"]
    return list(json.loads(content[content.index("{") :])["claims"])


def verifier_reply(rule: Callable[[dict[str, Any]], str] = lambda claim: "verified") -> Step:
    """A verifier response that labels every claim it is sent by `rule(claim)`."""

    def reply(request: dict[str, Any]) -> dict[str, Any]:
        labels = [
            {"id": c["id"], "label": rule(c), "reason": f"{len(c['evidence'])} items checked"}
            for c in claims_in(request)
        ]
        return msg([text(json.dumps({"labels": labels}))])

    return reply


# --- Debate rounds and the Chair ---------------------------------------------------------------


def brief_of(request: dict[str, Any]) -> str:
    """The task text of a council request (after the data pack block)."""
    content = request["messages"][0]["content"]
    return str(content[-1]["text"])


def section(brief: str, title: str) -> Any:
    """The JSON that follows a titled section of a debate brief, or None."""
    for part in brief.split("\n\n"):
        if part.startswith(title):
            return json.loads(part[len(title) :])
    return None


def forced_targets(brief: str) -> list[str]:
    m = re.search(r"strongest claims: ([A-F]\d)(?: and ([A-F]\d))?\.", brief)
    return [t for t in m.groups() if t] if m else []


def peer_with_score(brief: str, score: int) -> str:
    """The label behind which this viewer sees the peer with this Round 1 score."""
    peers = section(brief, "The other members' Round 1 outputs:")
    return str(next(p["member"] for p in peers if p["score"] == score))


_EVIDENCE = {"field": "data", "id": "calc", "url": "url"}


def own_output(brief: str) -> dict[str, Any]:
    return dict(section(brief, "Your Round 1 output:") or section(brief, "Your Round 2 output:"))


def debate_reply(
    score: int | None = None,
    targets: Callable[[str], list[str]] = forced_targets,
    reason: str = "Kept: no rebuttal changed the evidence I cite.",
    model: str = HAIKU,
) -> Step:
    """A Round 2 or 3 reply: the agent's own previous output with a new (or the same)
    score, plus rebuttals of `targets(brief)`, e.g. ["C1"]."""

    def reply(request: dict[str, Any]) -> dict[str, Any]:
        brief = brief_of(request)
        own = own_output(brief)
        new = own["score"] if score is None else score
        out: dict[str, Any] = {
            "score": new,
            "stance": stance_for(new),
            "confidence": own["confidence"],
            "horizon_months": own["horizon_months"],
            "thesis": own["thesis"],
            "key_points": [
                {
                    "claim": p["claim"],
                    "direction": p["direction"],
                    "evidence": [
                        {"type": _EVIDENCE[k], k: v} for e in p["evidence"] for k, v in e.items()
                    ],
                }
                for p in own["key_points"]
            ],
            "risks": own["risks"],
            "would_change_my_mind": own["would_change_my_mind"],
            "data_gaps": [],
            "scenarios": own.get("scenarios"),
            "rebuttals": [
                {
                    "target": t[0],
                    "point": int(t[1:]),
                    "rebuttal": "The cited scorecard does not establish this claim.",
                    "evidence": [data("mgmt.guidance")],
                }
                for t in targets(brief)
            ],
            "score_change_reason": reason,
        }
        return msg([text(json.dumps(out))], model=model)

    return reply


def verdict_in(request: dict[str, Any]) -> dict[str, Any]:
    content = request["messages"][0]["content"]
    title = "The computed verdict (don't change it):\n"
    return dict(json.loads(content[len(title) : content.index("\n\nThe agents'")]))


def chair_reply(extra: str = "") -> Step:
    """A Chair reply that quotes the computed action and conviction."""

    def reply(request: dict[str, Any]) -> dict[str, Any]:
        v = verdict_in(request)
        summary = f"The council's verdict is {v['action']}"
        if v["conviction_C"] is not None:
            summary += f", with conviction {v['conviction_C']} and consensus {v['consensus_K']}"
        summary += f". The Deep Reasoner argued the price asks for too much growth.{extra}"
        dissent = "The Risk-On Advocate sees more upside if growth holds."
        return msg([text(json.dumps({"summary": summary, "dissent_note": dissent}))], model=SONNET)

    return reply


# --- A stateless council and a fake Batches API (Phase 6) ---------------------------------------


def council_reply(scores: Mapping[str, int] = SCORES) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Answers any council call from the request alone, so one fake can serve many
    concurrent runs in any order: Round 1 opinions (the Deep Reasoner uses its tools
    first), debate replies that keep the score and rebut what the brief forces, verifier
    labels and the Chair. With the default scores Round 3 never runs."""
    verifier, chair = verifier_reply(), chair_reply()

    def reply(request: dict[str, Any]) -> dict[str, Any]:
        agent = HEADINGS[request["system"][0]["text"].splitlines()[0]]
        model = SONNET if agent in ("deep_reasoner", "chair") else HAIKU
        if agent == "verifier":
            return verifier(request)  # type: ignore[operator]
        if agent == "chair":
            return chair(request)  # type: ignore[operator]
        if "cross-examination" in brief_of(request):
            return debate_reply(model=model)(request)  # type: ignore[operator]
        if agent != "deep_reasoner":
            return msg([text(plain(scores[agent]))], thinking=400)
        last = request["messages"][-1]["content"]
        if isinstance(last, list) and any(b.get("type") == "tool_result" for b in last):
            return deep_final(request)
        return msg(
            [
                tool_use(dcf.REVERSE_DCF, RATES, "toolu_r"),
                tool_use(dcf.SCENARIOS, SCENARIO_RATES, "toolu_s"),
            ],
            "tool_use",
            model=SONNET,
            thinking=9_000,
        )

    return reply


class StatelessAPI:
    """`client.beta.messages` with `create` and `batches`, answering by `reply`."""

    def __init__(
        self,
        reply: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        batches: "FakeBatches | None" = None,
    ) -> None:
        self.reply = reply or council_reply()
        self.requests: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        self.batches = batches or FakeBatches()
        self.batches.api = self

    def create(self, **kwargs: Any) -> BetaMessage:
        request = copy.deepcopy(jsonable(kwargs))
        with self.lock:
            self.requests.append(request)
        return BetaMessage.model_validate(self.reply(request))


Outcome = Callable[[str, dict[str, Any]], str]


class FakeBatches:
    """`client.beta.messages.batches`. A batch ends at the first retrieve unless `hold` is
    set (then only once cancelled). `outcome(custom_id, params)` picks each result:
    succeeded, expired, errored (server) or invalid (invalid_request_error)."""

    def __init__(self, *, hold: bool = False, outcome: Outcome | None = None) -> None:
        self.api: StatelessAPI | None = None
        self.hold = hold
        self.outcome: Outcome = outcome or (lambda cid, params: "succeeded")
        self.created: list[dict[str, Any]] = []
        self.batches: dict[str, dict[str, Any]] = {}
        self.cancelled: list[str] = []
        self.lock = threading.Lock()
        self.fail_create = False
        # batch id -> how many results stream before the download breaks
        self.fail_after: dict[str, int] = {}

    def create(self, **kwargs: Any) -> Any:
        if self.fail_create:
            raise RuntimeError("batch API down")
        with self.lock:
            bid = f"msgbatch_{len(self.batches) + 1:04d}"
            self.batches[bid] = {"requests": kwargs["requests"], "canceled": False, "done": None}
            self.created.append(kwargs)
        return SimpleNamespace(id=bid, processing_status="in_progress")

    def retrieve(self, batch_id: str) -> Any:
        b = self.batches[batch_id]
        ended = not self.hold or b["canceled"]
        counts = {"processing": 0 if ended else len(b["requests"]), "succeeded": 0}
        return SimpleNamespace(
            id=batch_id,
            processing_status="ended" if ended else "in_progress",
            request_counts=counts,
        )

    def cancel(self, batch_id: str) -> Any:
        self.batches[batch_id]["canceled"] = True
        self.cancelled.append(batch_id)
        return SimpleNamespace(id=batch_id, processing_status="canceling")

    def results(self, batch_id: str) -> Iterator[Any]:
        b = self.batches[batch_id]
        if b["done"] is None:
            b["done"] = [self._result(r, b["canceled"]) for r in b["requests"]]
        done: list[Any] = list(b["done"])
        k = self.fail_after.get(batch_id)
        if k is None:
            return iter(done)

        def broken() -> Iterator[Any]:
            yield from done[:k]
            raise RuntimeError("results stream broke")

        return broken()

    def _result(self, request: dict[str, Any], canceled: bool) -> Any:
        cid, params = request["custom_id"], request["params"]
        kind = "canceled" if canceled and self.hold else self.outcome(cid, params)
        result: dict[str, Any] = {"type": kind}
        if kind == "succeeded":
            assert self.api is not None
            result["message"] = self.api.create(**params).model_dump(mode="json")
        elif kind in ("errored", "invalid"):
            etype = "invalid_request_error" if kind == "invalid" else "api_error"
            result = {
                "type": "errored",
                "error": {"type": "error", "error": {"type": etype, "message": f"{etype} test"}},
            }
        return BetaMessageBatchIndividualResponse.model_validate(
            {"custom_id": cid, "result": result}
        )
