"""Agent runner (Phase 3): one agent end to end against a fake Claude API.

The fake returns real SDK message objects, so the runner reads exactly the shapes the
API sends. These tests check the request (config-driven model and effort, structured
output, no forced tool choice, no sampling parameters, the allowlist, cache control),
the stop-reason loop, the validator retry, the split-mode fallback, the budget and
Haiku-size guards, and that every step lands in the append-only audit tables.
"""

import base64
import copy
import hashlib
import json
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import anthropic
import httpx2
import psycopg
import pytest
from anthropic.types.beta import BetaMessage
from psycopg.rows import TupleRow

from services.config import Settings
from services.council import __main__ as cli
from services.council.agent import (
    collect_sources,
    domains_for,
    final_text,
    jsonable,
    parse_opinion,
    prompt_text,
    run_council,
    web_tools,
)
from services.council.datapack import build_pack
from services.council.validator import Sources
from services.factors.compute import run_screen
from tests.pdfgen import make_pdf
from tests.synthetic import AS_OF, seed_market

Conn = psycopg.Connection[TupleRow]
NOW = datetime(2026, 11, 20, 12, tzinfo=UTC)
IR = "ir.synthetic.example.com"
FETCHED = f"https://{IR}/q2-results"
FETCHED_TEXT = "Revenue for Q2 rose 14.2% to Rs 3,210 crore on strong volumes."
HAIKU, SONNET = "claude-haiku-5-5", "claude-sonnet-5-5"
SAMPLING = ("temperature", "top_p", "top_k", "tool_choice")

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
        },
    }


def text(t: str) -> dict[str, Any]:
    return {"type": "text", "text": t}


def calc_use(expression: str, tid: str = "toolu_1") -> dict[str, Any]:
    return {"type": "tool_use", "id": tid, "name": "calc", "input": {"expression": expression}}


def fetch_blocks(url: str = FETCHED, body: str = FETCHED_TEXT) -> list[dict[str, Any]]:
    return [
        {"type": "server_tool_use", "id": "srvtoolu_f", "name": "web_fetch", "input": {"url": url}},
        {
            "type": "web_fetch_tool_result",
            "tool_use_id": "srvtoolu_f",
            "content": {
                "type": "web_fetch_result",
                "url": url,
                "retrieved_at": "2026-11-20T06:00:00Z",
                "content": {
                    "type": "document",
                    "source": {"type": "text", "media_type": "text/plain", "data": body},
                    "title": "Q2 results",
                },
            },
        },
    ]


def search_blocks() -> list[dict[str, Any]]:
    return [
        {
            "type": "server_tool_use",
            "id": "srvtoolu_s",
            "name": "web_search",
            "input": {"query": "auditor resignation"},
        },
        {
            "type": "web_search_tool_result",
            "tool_use_id": "srvtoolu_s",
            "content": [
                {
                    "type": "web_search_result",
                    "url": "https://www.bseindia.com/x.pdf",
                    "title": "Disclosure",
                    "encrypted_content": "enc",
                    "page_age": None,
                }
            ],
        },
    ]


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


PLAIN_VALID = opinion(
    [kp("The scorecard has too few verified targets to judge", data("mgmt.guidance"))]
)
PLANTED = opinion([kp("Met 5 of 7 margin targets", data("mgmt.guidance.margin_targets"))])


def bad_request(message: str) -> anthropic.BadRequestError:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    return anthropic.BadRequestError(
        message, response=httpx2.Response(400, request=request), body=None
    )


def calc_value(request: dict[str, Any]) -> float:
    """The value the runner sent back for the last calc call."""
    for block in reversed(request["messages"][-1]["content"]):
        if block.get("type") == "tool_result":
            return float(json.loads(block["content"])["value"])
    raise AssertionError("no tool_result in the last message")


@pytest.fixture
def market(db: Conn) -> list[str]:
    isins = seed_market(db, per_industry=3)
    run_screen(db, AS_OF)
    db.execute("UPDATE securities SET ir_domain = %s WHERE isin = %s", (IR, isins[1]))
    return isins


def settings(**over: Any) -> Settings:
    return Settings(_env_file=None, **over)


def run(
    db: Conn, isin: str, script: Sequence[Step], s: Settings | None = None
) -> tuple[Any, FakeMessages]:
    api = FakeMessages(script)
    result = run_council(
        db, api, s or settings(), isin, AS_OF, ["management_governance"], now=lambda: NOW
    )
    return result, api


# --- The happy path, and what was sent -------------------------------------------------------


@pytest.mark.integration
def test_one_agent_end_to_end(db: Conn, market: list[str]) -> None:
    isin = market[1]
    expr = "pct_change(financials.annual.FY25.revenue_cr, financials.annual.FY26.revenue_cr)"

    def final(request: dict[str, Any]) -> dict[str, Any]:
        growth = calc_value(request)
        return msg(
            [
                text(
                    opinion(
                        [
                            kp(
                                f"Revenue grew {growth:.2f}% in FY26",
                                {"type": "calc", "id": "calc_1"},
                                direction="+",
                            ),
                            kp(
                                "Q2 revenue rose 14.2% according to the company",
                                {"type": "url", "url": FETCHED},
                                direction="+",
                            ),
                        ],
                        score=20,
                        stance="ACCUMULATE",
                    )
                )
            ]
        )

    council, api = run(
        db,
        isin,
        [
            msg([*fetch_blocks(), text("Checking growth."), calc_use(expr)], "tool_use", fetches=1),
            final,
        ],
    )
    [r] = council.results
    assert (r.status, r.attempts, r.calls, r.mode) == ("VALID", 1, 2, "auto"), r.errors
    assert r.models_served == [HAIKU]
    assert r.opinion is not None and r.opinion.rating_0_10 == 6.0
    assert r.opinion.isin == isin and r.opinion.agent_id == "management_governance"
    assert r.cost_usd > 0

    first = api.requests[0]
    assert not set(SAMPLING) & set(first), "no sampling parameters, no forced tool choice"
    assert first["model"] == HAIKU  # standard setup: config, not code, picks the model
    assert first["output_config"]["effort"] == "medium"
    assert first["output_config"]["format"]["type"] == "json_schema"
    assert first["output_config"]["format"]["schema"]["additionalProperties"] is False
    assert "fallbacks" not in first and "betas" not in first  # not offered on Haiku
    assert first["system"][0]["text"] == prompt_text("management_governance")
    pack_block = first["messages"][0]["content"][0]
    assert pack_block["cache_control"] == {"type": "ephemeral"}
    assert council.pack.sha256 in pack_block["text"]
    tools = {t["name"]: t for t in first["tools"]}
    assert set(tools) == {"web_search", "web_fetch", "calc"}
    assert tools["web_search"]["type"] == "web_search_20260209"
    assert tools["web_search"]["max_uses"] == 4
    assert {"bseindia.com", "sebi.gov.in", IR} <= set(tools["web_search"]["allowed_domains"])
    assert "screener.in" not in tools["web_search"]["allowed_domains"]
    assert tools["web_fetch"]["max_uses"] == 3
    assert tools["web_fetch"]["allowed_callers"] == ["direct"]
    assert tools["web_fetch"]["max_content_tokens"] == 6000
    assert tools["calc"]["strict"] is True
    # The second call carries the assistant turn and the calc result.
    second = api.requests[1]
    assert second["messages"][1]["role"] == "assistant"
    assert second["messages"][2]["content"][0]["tool_use_id"] == "toolu_1"

    # Audit: every call, the calc evaluation, the output and the spend.
    calls = db.execute(
        "SELECT seq, model_requested, model_served, prompt_sha256, stop_reason, "
        "web_fetch_requests, request_messages::text FROM council_calls ORDER BY seq"
    ).fetchall()
    prompt_sha = hashlib.sha256(prompt_text("management_governance").encode()).hexdigest()
    assert [(c[0], c[1], c[2], c[3], c[4], c[5]) for c in calls] == [
        (1, HAIKU, HAIKU, prompt_sha, "tool_use", 1),
        (2, HAIKU, HAIKU, prompt_sha, "end_turn", 0),
    ]
    assert "(stored in council_packs)" in calls[0][6]
    assert len(calls[0][6]) < len(council.pack.text)  # the pack is stored once, by hash
    assert db.execute("SELECT calc_id, expression, error FROM council_calc_calls").fetchall() == [
        ("calc_1", expr, None)
    ]
    out = db.execute(
        "SELECT status, attempts, opinion, models_served, validation_errors FROM agent_outputs"
    ).fetchone()
    assert out is not None
    assert (out[0], out[1], out[3], out[4]) == ("VALID", 1, [HAIKU], [])
    assert out[2]["rating_0_10"] == 6.0 and out[2]["stance"] == "ACCUMULATE"
    usage = db.execute(
        "SELECT purpose, model_served, web_fetch_requests FROM llm_usage ORDER BY id"
    ).fetchall()
    assert usage == [
        ("council:management_governance", HAIKU, 1),
        ("council:management_governance", HAIKU, 0),
    ]
    run_row = db.execute("SELECT isin, pack_sha256, setup FROM council_runs").fetchone()
    assert run_row == (isin, council.pack.sha256, "standard")
    for sql in (
        "UPDATE agent_outputs SET status = 'VALID'",
        "DELETE FROM council_calls",
        "UPDATE council_calc_calls SET value = 0",
        "DELETE FROM council_runs",
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute(sql)


# --- Validation retry --------------------------------------------------------------------


@pytest.mark.integration
def test_invalid_output_is_sent_back_once_then_accepted(db: Conn, market: list[str]) -> None:
    council, api = run(db, market[1], [msg([text(PLANTED)]), msg([text(PLAIN_VALID)])])
    [r] = council.results
    assert (r.status, r.attempts, r.calls) == ("VALID", 2, 2)
    retry = api.requests[1]["messages"][-1]["content"]
    assert "failed validation" in retry and "'5'" in retry
    attempts = db.execute("SELECT attempt FROM council_calls ORDER BY seq").fetchall()
    assert attempts == [(1,), (2,)]


@pytest.mark.integration
def test_invalid_twice_is_stored_as_invalid(db: Conn, market: list[str]) -> None:
    council, _ = run(db, market[1], [msg([text(PLANTED)]), msg([text("not json at all")])])
    [r] = council.results
    assert (r.status, r.attempts, r.opinion) == ("INVALID", 2, None)
    assert r.errors == ["the reply was not a JSON object"]
    row = db.execute(
        "SELECT status, opinion, raw_output, validation_errors FROM agent_outputs"
    ).fetchone()
    assert row == ("INVALID", None, "not json at all", ["the reply was not a JSON object"])


@pytest.mark.integration
def test_stance_must_match_score(db: Conn, market: list[str]) -> None:
    wrong = opinion([kp("No verified targets yet", data("mgmt.guidance"))], score=50, stance="HOLD")
    council, _ = run(db, market[1], [msg([text(wrong)]), msg([text(wrong)])])
    [r] = council.results
    assert r.status == "INVALID" and any("stance" in e for e in r.errors)


# --- Stop reasons --------------------------------------------------------------------------


@pytest.mark.integration
def test_refusal_stops_the_agent(db: Conn, market: list[str]) -> None:
    council, api = run(db, market[1], [msg([], "refusal")])
    [r] = council.results
    assert (r.status, r.calls, r.opinion) == ("REFUSED", 1, None)
    assert len(api.requests) == 1
    assert db.execute("SELECT status FROM agent_outputs").fetchone() == ("REFUSED",)


@pytest.mark.integration
def test_max_tokens_fails_the_agent(db: Conn, market: list[str]) -> None:
    council, _ = run(db, market[1], [msg([text('{"score": 1')], "max_tokens")])
    assert council.results[0].status == "FAILED"
    assert "max_tokens" in council.results[0].errors[0]


@pytest.mark.integration
def test_paused_turn_is_resumed(db: Conn, market: list[str]) -> None:
    council, api = run(
        db,
        market[1],
        [
            msg(search_blocks(), "pause_turn", searches=1),
            msg([text(PLAIN_VALID)]),
        ],
    )
    [r] = council.results
    assert (r.status, r.calls) == ("VALID", 2)
    resumed = api.requests[1]["messages"]
    assert resumed[-1]["role"] == "assistant"
    assert resumed[-1]["content"][1]["type"] == "web_search_tool_result"
    assert db.execute("SELECT sum(web_search_requests) FROM llm_usage").fetchone() == (1,)


@pytest.mark.integration
def test_too_many_paused_turns_fail(db: Conn, market: list[str]) -> None:
    s = settings(council={"max_continuations": 1})
    council, _ = run(db, market[1], [msg([], "pause_turn"), msg([], "pause_turn")], s)
    assert council.results[0].status == "FAILED"


@pytest.mark.integration
def test_bad_calc_returns_an_error_to_the_model(db: Conn, market: list[str]) -> None:
    council, api = run(
        db,
        market[1],
        [
            msg([calc_use("1520 * 3")], "tool_use"),
            msg([text(PLAIN_VALID)]),
        ],
    )
    assert council.results[0].status == "VALID"
    result = api.requests[1]["messages"][-1]["content"][0]
    assert result["is_error"] is True and "literal" in result["content"]
    row = db.execute("SELECT calc_id, error IS NOT NULL FROM council_calc_calls").fetchone()
    assert row == (None, True)


# --- Web numbers and the split-mode fallback --------------------------------------------------


@pytest.mark.integration
def test_web_number_needs_a_fetched_page(db: Conn, market: list[str]) -> None:
    """A number seen only in an (encrypted) search result can't be verified."""
    claim = opinion([kp("Q2 revenue rose 14.2%", {"type": "url", "url": FETCHED})])
    council, _ = run(
        db,
        market[1],
        [
            msg([*search_blocks(), text(claim)], searches=1),
            msg([text(claim)]),
        ],
    )
    assert council.results[0].status == "INVALID"


@pytest.mark.integration
def test_citations_conflict_switches_to_split_mode(db: Conn, market: list[str]) -> None:
    final = opinion(
        [
            kp(
                "Q2 revenue rose 14.2% according to the company",
                {"type": "url", "url": FETCHED},
                direction="+",
            )
        ]
    )
    council, api = run(
        db,
        market[1],
        [
            bad_request("citations are not supported with output_config.format"),
            msg(
                [*fetch_blocks(), text("Notes: Q2 revenue up 14.2% (fetched IR page).")], fetches=1
            ),
            msg([text(final)]),
        ],
    )
    [r] = council.results
    assert (r.status, r.mode, r.calls) == ("VALID", "split", 3), r.errors
    research, formatting = api.requests[1], api.requests[2]
    assert "format" not in research["output_config"]
    assert {t["name"] for t in research["tools"]} == {"web_search", "web_fetch", "calc"}
    assert formatting["output_config"]["format"]["type"] == "json_schema"
    assert [t["name"] for t in formatting["tools"]] == ["calc"]
    assert FETCHED in formatting["messages"][0]["content"][1]["text"]
    errors = db.execute("SELECT seq, error IS NOT NULL FROM council_calls ORDER BY seq").fetchall()
    assert errors == [(1, True), (2, False), (3, False)]


@pytest.mark.integration
def test_other_bad_requests_fail_without_retry(db: Conn, market: list[str]) -> None:
    council, api = run(db, market[1], [bad_request("tool_choice is not supported")])
    assert council.results[0].status == "FAILED" and len(api.requests) == 1


# --- Guards before any call ----------------------------------------------------------------


@pytest.mark.integration
def test_budget_cap_stops_before_the_call(db: Conn, market: list[str]) -> None:
    council, api = run(db, market[1], [], settings(budget={"per_run_usd": 0.0001}))
    [r] = council.results
    assert (r.status, r.calls) == ("BUDGET", 1) and api.requests == []
    assert "per-run cap" in r.errors[0]
    assert db.execute("SELECT status, cost_usd FROM agent_outputs").fetchone() == (
        "BUDGET",
        Decimal("0.000000"),
    )
    assert db.execute("SELECT count(*) FROM llm_usage").fetchone() == (0,)


@pytest.mark.integration
def test_kill_switch_stops_before_the_call(db: Conn, market: list[str]) -> None:
    council, api = run(db, market[1], [], settings(kill_switch=True))
    assert council.results[0].status == "BUDGET" and api.requests == []


@pytest.mark.integration
def test_haiku_prompt_ceiling(db: Conn, market: list[str]) -> None:
    s = settings(council={"prompt_token_ceiling": {HAIKU: 5_000}})
    council, api = run(db, market[1], [], s)
    [r] = council.results
    assert r.status == "FAILED" and "capped at 5000" in r.errors[0] and api.requests == []


@pytest.mark.integration
def test_call_cap_per_agent(db: Conn, market: list[str]) -> None:
    s = settings(council={"max_calls_per_agent": 2})
    loop = [
        msg([calc_use("financials.annual.FY26.revenue_cr * 1", f"t{i}")], "tool_use")
        for i in range(3)
    ]
    council, api = run(db, market[1], loop, s)
    assert council.results[0].status == "FAILED" and len(api.requests) == 2


# --- Premium setup: Sonnet with server-side fallback ----------------------------------------


@pytest.mark.integration
def test_premium_uses_sonnet_with_fallback_and_logs_the_served_model(
    db: Conn, market: list[str]
) -> None:
    s = settings(council={"setup": "premium"})
    council, api = run(db, market[1], [msg([text(PLAIN_VALID)], model="claude-opus-5-5")], s)
    [r] = council.results
    req = api.requests[0]
    assert req["model"] == SONNET
    assert req["fallbacks"] == "default"
    assert req["betas"] == [s.council.fallback_beta]
    assert r.models_served == ["claude-opus-5-5"]
    row = db.execute("SELECT model_requested, model_served FROM llm_usage").fetchone()
    assert row == (SONNET, "claude-opus-5-5")


# --- Pure helpers ----------------------------------------------------------------------------


def test_final_text_is_the_text_after_the_last_tool_block() -> None:
    blocks = [
        text("thinking out loud"),
        {"type": "tool_use", "id": "t", "name": "calc"},
        {"type": "thinking", "thinking": "x"},
        text('{"a"'),
        text(": 1}"),
    ]
    assert final_text(blocks) == '{"a": 1}'


def test_parse_opinion_accepts_fenced_json_and_reports_schema_errors() -> None:
    out, errors = parse_opinion("```json\n" + PLAIN_VALID + "\n```")
    assert out is not None and errors == []
    bad = json.loads(PLAIN_VALID) | {"score": 140}
    out, errors = parse_opinion(json.dumps(bad))
    assert out is None and errors[0].startswith("schema: score")


def test_collect_sources_reads_fetched_text_and_pdfs() -> None:
    pdf = base64.b64encode(make_pdf(["Net profit rose 9.4% to Rs 812 crore"])).decode()
    blocks = jsonable(
        BetaMessage.model_validate(
            msg(
                [
                    *fetch_blocks(),
                    *search_blocks(),
                    {
                        "type": "web_fetch_tool_result",
                        "tool_use_id": "srvtoolu_p",
                        "content": {
                            "type": "web_fetch_result",
                            "url": "https://www.bseindia.com/a.pdf",
                            "retrieved_at": "2026-11-20T06:00:00Z",
                            "content": {
                                "type": "document",
                                "source": {
                                    "type": "base64",
                                    "media_type": "application/pdf",
                                    "data": pdf,
                                },
                            },
                        },
                    },
                ]
            )
        ).content
    )
    sources = Sources()
    collect_sources(blocks, sources)
    assert FETCHED in sources.texts and "https://www.bseindia.com/x.pdf" in sources.texts
    assert {14.2, 3210.0} <= set(sources.numbers(FETCHED))
    assert sources.numbers("https://www.bseindia.com/x.pdf") == []  # encrypted: unreadable
    assert 9.4 in sources.numbers("https://www.bseindia.com/a.pdf")


@pytest.mark.integration
def test_domains_add_the_ir_site_and_document_hosts(db: Conn, market: list[str]) -> None:
    pack = build_pack(db, market[1], AS_OF)
    pack.data.setdefault("documents", {})["d1"] = {"url": "https://www.files.example.org/a.pdf"}
    search, fetch = domains_for(settings(), IR, pack)
    assert search[-1] == IR and "files.example.org" not in search
    assert "files.example.org" in fetch and IR in fetch


def test_web_tools_follow_config() -> None:
    s = settings(council={"fetch_direct": False})
    tools = web_tools(s, "management_governance", HAIKU, ["a.com"], ["a.com", "b.com"])
    assert [t["name"] for t in tools] == ["web_search", "web_fetch"]
    assert "allowed_callers" not in tools[1] and tools[1]["allowed_domains"] == ["a.com", "b.com"]
    assert web_tools(settings(), "industry_macro", HAIKU, [], []) == []
    with pytest.raises(ValueError, match="no web tool versions"):
        web_tools(settings(), "management_governance", "claude-unknown", [], [])


# --- The tool-version probe -------------------------------------------------------------------


class _Count:
    def __init__(self, refuse: set[tuple[str, str]]) -> None:
        self.refuse = refuse
        self.seen: list[dict[str, Any]] = []

    def count_tokens(self, **kwargs: Any) -> Any:
        self.seen.append(kwargs)
        if (kwargs["model"], kwargs["tools"][0]["type"]) in self.refuse:
            raise bad_request("tool type not supported for this model")
        return type("R", (), {"input_tokens": 42})()


def test_probe_counts_tokens_per_model_and_version() -> None:
    fake = type("Client", (), {})()
    fake.messages = _Count({(HAIKU, "web_search_20260318")})
    rows = cli.probe(fake, settings(), None, live=False)
    assert len(rows) == 3 * len(cli.TOOL_VERSIONS)
    refused = [(m, v) for m, v, ok, _ in rows if not ok]
    assert refused == [(HAIKU, "web_search_20260318")]
    assert all("temperature" not in k for k in fake.messages.seen)
