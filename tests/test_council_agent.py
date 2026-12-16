"""Agent runner (Phase 3): one agent end to end against a fake Claude API.

The fake returns real SDK message objects, so the runner reads exactly the shapes the
API sends. These tests check the request (config-driven model and effort, structured
output, no forced tool choice, no sampling parameters, the allowlist, cache control),
the stop-reason loop, the validator retry, the split-mode fallback, the budget and
Haiku-size guards, and that every step lands in the append-only audit tables.
"""

import argparse
import base64
import hashlib
import json
import re
import threading
from collections.abc import Sequence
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
    AGENTS_DIR,
    COUNCIL,
    RunContext,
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
from services.council.schemas import DISCLAIMER
from services.council.tools import dcf
from services.council.validator import Sources
from services.factors.compute import run_screen
from services.factors.definitions import load_definitions
from services.llm.costs import BudgetExceeded
from tests.fake_claude import (
    HAIKU,
    PAT,
    RATES,
    SCENARIO_RATES,
    SCORES,
    SONNET,
    FakeMessages,
    Router,
    Step,
    data,
    deep_final,
    deep_opinion,
    kp,
    msg,
    opinion,
    plain,
    round1_scripts,
    text,
    tool_results,
    tool_use,
)
from tests.pdfgen import make_pdf
from tests.synthetic import AS_OF, seed_market

Conn = psycopg.Connection[TupleRow]
NOW = datetime(2026, 11, 20, 12, tzinfo=UTC)
IR = "ir.synthetic.example.com"
FETCHED = f"https://{IR}/q2-results"
FETCHED_TEXT = "Revenue for Q2 rose 14.2% to Rs 3,210 crore on strong volumes."
SAMPLING = ("temperature", "top_p", "top_k", "tool_choice")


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
def test_haiku_estimates_use_its_own_tokenizer_ratio(db: Conn, market: list[str]) -> None:
    """Haiku 5.5 counts about 30% more tokens than the 3-chars-per-token rule assumed, so
    a prompt the old estimate let through is refused before it is sent."""
    tiny = settings(council={"prompt_token_ceiling": {HAIKU: 1}})
    council, _ = run(db, market[1], [], tiny)
    estimated = int(council.results[0].errors[0].split("reach ")[1].split(" ")[0])
    # The same prompt at the old 3 chars per token, for comparison.
    old = settings(council={"prompt_token_ceiling": {HAIKU: 1}}, tokens={"by_model": {}})
    council, _ = run(db, market[1], [], old)
    at_three = int(council.results[0].errors[0].split("reach ")[1].split(" ")[0])
    # Text scales by 3 / 2.3; the fixed per-search allowance does not.
    assert estimated > at_three
    between = settings(council={"prompt_token_ceiling": {HAIKU: (estimated + at_three) // 2}})
    council, api = run(db, market[1], [], between)
    assert council.results[0].status == "FAILED" and api.requests == []
    let_through = settings(
        council={"prompt_token_ceiling": {HAIKU: (estimated + at_three) // 2}},
        tokens={"by_model": {}},
    )
    council, api = run(db, market[1], [msg([text(PLAIN_VALID)])], let_through)
    assert len(api.requests) == 1  # the old ratio would have sent it


def _timeout() -> anthropic.APITimeoutError:
    return anthropic.APITimeoutError(
        request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    )


@pytest.mark.integration
def test_unpriced_served_model_is_recorded_not_crashed(db: Conn, market: list[str]) -> None:
    """A dated snapshot ID, or a model with no price, must not crash the agent or drop
    the billed call from the ledger."""
    council, _ = run(db, market[1], [msg([text(PLAIN_VALID)], model="claude-mystery-9")])
    [r] = council.results
    assert r.status == "VALID" and r.models_served == ["claude-mystery-9"]
    row = db.execute("SELECT model_served, cost_usd FROM llm_usage").fetchone()
    assert row is not None and row[0] == "claude-mystery-9" and row[1] > 0
    assert db.execute("SELECT count(*) FROM llm_holds").fetchone() == (0,)


@pytest.mark.integration
def test_a_timeout_is_booked_at_its_worst_case(db: Conn, market: list[str]) -> None:
    """A timed-out call may have been billed once per SDK attempt and returned no usage:
    it is booked at (1 + retries) x its estimate, so the caps count it."""
    booked: dict[int, Decimal] = {}
    for retries in (0, 2):
        s = settings(council={"api_max_retries": retries})
        council, _ = run(db, market[1], [_timeout()], s)
        [r] = council.results
        assert r.status == "FAILED" and "connection error" in r.errors[0]
        row = db.execute(  # llm_usage is append-only: read the newest row
            "SELECT purpose, cost_usd FROM llm_usage WHERE purpose LIKE '%%:unconfirmed' "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row is not None and row[0] == "council:management_governance:unconfirmed"
        booked[retries] = row[1]
        assert r.cost_usd == row[1]
    assert booked[0] > 0 and booked[2] == booked[0] * 3
    assert db.execute("SELECT count(*) FROM llm_holds").fetchone() == (0,)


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


# --- Round 1: all seven agents, in parallel and blind ---------------------------------------


def run_round1(
    db: Conn, isin: str, scripts: dict[str, list[Step]], s: Settings | None = None
) -> tuple[Any, Router]:
    api = Router(scripts)
    council = run_council(db, api, s or settings(), isin, AS_OF, list(COUNCIL), now=lambda: NOW)
    return council, api


@pytest.mark.integration
def test_round1_runs_all_seven_agents_at_once(db: Conn, market: list[str]) -> None:
    barrier = threading.Barrier(len(COUNCIL), timeout=10)

    def together(step: Step) -> Step:
        def wait(request: dict[str, Any]) -> dict[str, Any]:
            barrier.wait()  # breaks (and fails the run) unless all seven calls are in flight
            assert isinstance(step, dict)
            return step

        return wait

    council, api = run_round1(db, market[1], round1_scripts(together))
    assert [r.agent_id for r in council.results] == list(COUNCIL)  # the order asked for
    assert {r.agent_id: r.status for r in council.results} == dict.fromkeys(COUNCIL, "VALID"), [
        (r.agent_id, r.errors) for r in council.results
    ]
    assert sorted(api.order[: len(COUNCIL)]) == sorted(COUNCIL)
    assert {r.agent_id: r.opinion.score for r in council.results if r.opinion} == SCORES

    # Blind: every first request holds only the pack and the task, nothing from a peer.
    for agent, fake in api.fakes.items():
        first = fake.requests[0]
        assert len(first["messages"]) == 1, agent
        assert (
            "you have not seen the other agents' views"
            in first["messages"][0]["content"][1]["text"]
        )
        assert first["output_config"]["effort"] == getattr(settings().effort, agent)
        assert not set(SAMPLING) & set(first)
    tools = {a: {t["name"] for t in f.requests[0]["tools"]} for a, f in api.fakes.items()}
    assert tools["industry_macro"] == tools["risk_on"] == tools["capital_preserver"] == {"calc"}
    assert tools["news_catalyst"] == {"web_search", "web_fetch", "calc"}
    assert tools["deep_reasoner"] == {"web_search", "web_fetch", "calc", *dcf.TOOL_NAMES}

    # Thinking tokens, latency and elapsed time reach the result and the audit.
    by_agent = {r.agent_id: r for r in council.results}
    assert by_agent["deep_reasoner"].usage.thinking_tokens == 14_000
    assert by_agent["risk_on"].usage.thinking_tokens == 400
    assert all(r.elapsed_s >= 0 for r in council.results)
    rows = db.execute(
        "SELECT agent_id, sum(thinking_tokens), count(*), bool_and(latency_ms >= 0) "
        "FROM council_calls GROUP BY agent_id"
    ).fetchall()
    assert {r[0]: (r[1], r[2], r[3]) for r in rows} == {
        a: ((14_000, 2, True) if a == "deep_reasoner" else (400, 1, True)) for a in COUNCIL
    }
    elapsed = db.execute(
        "SELECT count(*) FROM agent_outputs WHERE elapsed_ms IS NOT NULL AND status = 'VALID'"
    ).fetchone()
    assert elapsed == (len(COUNCIL),)
    assert db.execute("SELECT agents FROM council_runs").fetchone() == (list(COUNCIL),)


@pytest.mark.integration
def test_deep_reasoner_values_the_stock_with_the_dcf_tools(db: Conn, market: list[str]) -> None:
    council, api = run_round1(db, market[1], round1_scripts())
    deep = next(r for r in council.results if r.agent_id == "deep_reasoner")
    assert (deep.status, deep.calls, deep.models_served) == ("VALID", 2, [SONNET]), deep.errors
    assert deep.opinion is not None and deep.opinion.scenarios is not None
    assert sum(sc.probability for sc in deep.opinion.scenarios) == pytest.approx(1)

    first, second = api.fakes["deep_reasoner"].requests
    assert first["model"] == SONNET and first["max_tokens"] == 32_000
    assert first["output_config"]["effort"] == "high"
    assert first["output_config"]["format"]["schema"]["properties"]["scenarios"]
    assert first["fallbacks"] == "default"
    defs = {t["name"]: t for t in first["tools"] if t["name"] in dcf.TOOL_NAMES}
    assert all(d["strict"] for d in defs.values())
    results = tool_results(second)
    assert results["toolu_r"]["id"] == "dcf_1" and results["toolu_s"]["id"] == "dcf_2"
    assert results["toolu_r"]["facts"] == {
        PAT: council.pack.index().numbers[PAT],
        "price.mcap_cr": council.pack.index().numbers["price.mcap_cr"],
    }
    assert results["toolu_r"]["assumptions"]["cost_of_equity_pct"] == 13
    # Every other agent keeps the standard output cap.
    assert {f.requests[0]["max_tokens"] for a, f in api.fakes.items() if a != "deep_reasoner"} == {
        16_000
    }

    rows = db.execute(
        "SELECT tool, calc_id, value, outputs, inputs, error FROM council_calc_calls "
        "WHERE agent_id = 'deep_reasoner' ORDER BY id"
    ).fetchall()
    assert [(r[0], r[1], r[5]) for r in rows] == [
        (dcf.REVERSE_DCF, "dcf_1", None),
        (dcf.SCENARIOS, "dcf_2", None),
    ]
    assert rows[0][2] == pytest.approx(results["toolu_r"]["outputs"]["implied_growth_pct"])
    assert set(rows[1][3]) >= {"expected_upside_pct", "bull_value_cr", "bear_upside_pct"}
    assert rows[1][4]["base_probability"] == 0.5 and PAT in rows[1][4]


@pytest.mark.integration
def test_deep_reasoner_without_a_dcf_citation_is_invalid(db: Conn, market: list[str]) -> None:
    no_dcf = json.loads(plain(-30))
    no_dcf["scenarios"] = json.loads(deep_opinion(40, -50))["scenarios"]
    scripts = round1_scripts()
    scripts["deep_reasoner"] = [msg([text(json.dumps(no_dcf))], model=SONNET)] * 2
    council, _ = run_round1(db, market[1], scripts)
    deep = next(r for r in council.results if r.agent_id == "deep_reasoner")
    assert deep.status == "INVALID"
    assert any("dcf_N" in e for e in deep.errors)


@pytest.mark.integration
def test_bad_valuation_request_returns_an_error_to_the_model(db: Conn, market: list[str]) -> None:
    bad = SCENARIO_RATES | {
        "scenarios": [{**s, "probability": 0.5} for s in SCENARIO_RATES["scenarios"]]
    }
    scripts = round1_scripts()
    scripts["deep_reasoner"] = [
        msg([tool_use(dcf.SCENARIOS, bad, "toolu_x")], "tool_use", model=SONNET),
        msg(
            [
                tool_use(dcf.REVERSE_DCF, RATES, "toolu_r"),
                tool_use(dcf.SCENARIOS, SCENARIO_RATES, "toolu_s"),
            ],
            "tool_use",
            model=SONNET,
        ),
        deep_final,
    ]
    council, api = run_round1(db, market[1], scripts)
    deep = next(r for r in council.results if r.agent_id == "deep_reasoner")
    assert deep.status == "VALID", deep.errors
    refused = api.fakes["deep_reasoner"].requests[1]["messages"][-1]["content"][0]
    assert refused["is_error"] is True and "sum to 1.5000" in refused["content"]
    rows = db.execute(
        "SELECT tool, calc_id, error IS NOT NULL FROM council_calc_calls "
        "WHERE agent_id = 'deep_reasoner' ORDER BY id"
    ).fetchall()
    # The failed call gets no id, so the next successful one is still dcf_1.
    assert rows == [
        (dcf.SCENARIOS, None, True),
        (dcf.REVERSE_DCF, "dcf_1", False),
        (dcf.SCENARIOS, "dcf_2", False),
    ]


@pytest.mark.integration
def test_only_the_deep_reasoner_gets_valuation_tools(db: Conn, market: list[str]) -> None:
    scripts = round1_scripts()
    scripts["risk_on"] = [
        msg([tool_use(dcf.REVERSE_DCF, RATES, "toolu_r")], "tool_use"),
        msg([text(plain(SCORES["risk_on"]))]),
    ]
    council, api = run_round1(db, market[1], scripts)
    assert all(r.status == "VALID" for r in council.results)
    result = api.fakes["risk_on"].requests[1]["messages"][-1]["content"][0]
    assert result["is_error"] is True and result["content"] == "unknown tool or bad input"
    assert db.execute(
        "SELECT count(*) FROM council_calc_calls WHERE agent_id = 'risk_on'"
    ).fetchone() == (0,)


@pytest.mark.integration
def test_one_worker_runs_the_agents_in_turn(db: Conn, market: list[str]) -> None:
    s = settings(council={"parallel_agents": 1})
    council, api = run_round1(db, market[1], round1_scripts(), s)
    assert [r.status for r in council.results] == ["VALID"] * len(COUNCIL)
    expected = [a for a in COUNCIL for _ in range(2 if a == "deep_reasoner" else 1)]
    assert api.order == expected


@pytest.mark.integration
def test_reservations_keep_concurrent_calls_inside_the_run_cap(db: Conn, market: list[str]) -> None:
    s = settings(budget={"per_run_usd": 1.0})
    pack = build_pack(db, market[1], AS_OF)
    ctx = RunContext(db, s, Router({}), 0, pack, pack.index(), [], [], lambda: NOW)
    a = ctx.reserve(Decimal("0.6"))  # call A in flight
    with pytest.raises(BudgetExceeded, match="per-run cap"):
        ctx.reserve(Decimal("0.6"))  # B would fit alone, but not next to A
    ctx.reserve(Decimal("0.4"))
    assert ctx.reserved_usd == Decimal("1.0")
    held = db.execute("SELECT count(*), sum(estimate_usd) FROM llm_holds").fetchone()
    assert held == (2, Decimal("1.0"))  # other runs see both holds
    ctx.settle(a, Decimal("0.05"))  # A came back far cheaper than its estimate
    assert (ctx.reserved_usd, ctx.spent_usd) == (Decimal("0.4"), Decimal("0.05"))
    assert db.execute("SELECT count(*) FROM llm_holds").fetchone() == (1,)
    ctx.reserve(Decimal("0.5"))
    with pytest.raises(BudgetExceeded):
        ctx.reserve(Decimal("0.1"))  # 0.05 spent + 0.9 reserved + 0.1 > 1.0


@pytest.mark.integration
def test_parallel_round_stops_agents_the_cap_cannot_cover(db: Conn, market: list[str]) -> None:
    """$0.50 covers any one worst-case call (the Deep Reasoner's is about $0.36), so the
    agents fit one after another; it does not cover seven at once. With every first call
    held in flight, the reservations push some agents to BUDGET, and the run never
    spends past the cap whatever the thread order."""
    s = settings(budget={"per_run_usd": 0.5}, council={"parallel_agents": 1})
    council, _ = run_round1(db, market[1], round1_scripts(), s)
    assert [r.status for r in council.results] == ["VALID"] * len(COUNCIL)

    go = threading.Event()
    threading.Timer(0.5, go.set).start()

    def held(step: Step) -> Step:
        def wait(request: dict[str, Any]) -> dict[str, Any]:
            assert go.wait(10) and isinstance(step, dict)
            return step

        return wait

    s = settings(budget={"per_run_usd": 0.5})
    council, _ = run_round1(db, market[1], round1_scripts(held), s)
    statuses = [r.status for r in council.results]
    assert "BUDGET" in statuses and "VALID" in statuses, statuses
    assert set(statuses) <= {"VALID", "BUDGET"}
    budget = [r for r in council.results if r.status == "BUDGET"]
    # The first refusal stops the run: agents refused at their first call spent nothing;
    # agents already mid-loop are stopped at their next call (CLAUDE.md rule 7).
    assert all("per-run cap" in r.errors[0] for r in budget)
    assert any(r.cost_usd == 0 and not r.errors[0].startswith("run stopped") for r in budget)
    assert all(r.cost_usd == 0 or r.errors[0].startswith("run stopped") for r in budget)
    spent = db.execute(
        "SELECT coalesce(sum(cost_usd), 0) FROM llm_usage WHERE request_ref LIKE %s",
        (f"run{council.run_id}-%",),
    ).fetchone()
    assert spent is not None and Decimal(0) < spent[0] <= Decimal("0.5")


# --- Prompts ----------------------------------------------------------------------------------


def test_council_prompts_share_the_rules_and_the_others_do_not() -> None:
    rules = (AGENTS_DIR / "_rules.md").read_text(encoding="utf-8").strip()
    for agent in COUNCIL:
        p = prompt_text(agent)
        assert p.endswith(rules + "\n"), agent
        assert p.count("## Evidence rules") == 1
    for other in ("verifier", "chair"):
        assert rules not in prompt_text(other)
    assert len({prompt_text(a).splitlines()[0] for a in COUNCIL}) == len(COUNCIL)
    # the page shows the disclaimer under every verdict; the Chair must not add its own
    assert DISCLAIMER not in prompt_text("chair")
    assert "Don't add a disclaimer" in prompt_text("chair")


@pytest.mark.integration
def test_pack_paths_named_in_prompts_exist(db: Conn) -> None:
    """Every dotted pack path a prompt names in backticks resolves in a built pack (peer
    fields resolve inside a peers row; factor values against definitions.yaml). The market
    is wide enough (20+ companies) for the base-rate section."""
    isins = seed_market(db, per_industry=6)
    run_screen(db, AS_OF)
    pack = build_pack(db, isins[1], AS_OF).data
    factor_keys = {f.key for f in load_definitions().factors}
    peer_row = next(iter(pack["peers"]["companies"].values()))

    def resolves(root: Any, parts: list[str]) -> bool:
        for part in parts:
            if not isinstance(root, dict) or part not in root:
                return False
            root = root[part]
        return True

    checked = 0
    for path in sorted(AGENTS_DIR.glob("*.md")):
        for name in re.findall(r"`([a-z_]+(?:\.[A-Za-z0-9_]+)+)`", path.read_text("utf-8")):
            parts = name.split(".")
            if parts[0] not in pack and parts[0] not in peer_row:
                continue
            checked += 1
            if parts[:2] == ["factors", "values"]:
                assert parts[2] in factor_keys, f"{path.name}: {name}"
            else:
                assert resolves(pack, parts) or resolves(peer_row, parts), f"{path.name}: {name}"
    assert checked >= 30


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


class _Tokens:
    def count_tokens(self, **kwargs: Any) -> Any:
        text = kwargs["messages"][0]["content"]
        per = 2.0 if kwargs["model"] == HAIKU else 3.5  # Haiku's tokenizer is denser
        return type("R", (), {"input_tokens": int(len(text) / per)})()


def test_count_tokens_flags_a_ratio_that_under_counts() -> None:
    fake = type("Client", (), {})()
    fake.messages = _Tokens()
    rows = cli.count_tokens(fake, settings(), {"pack": "x" * 10_000})
    by_model = {m: (measured, configured) for m, _, _, _, measured, configured in rows}
    measured, configured = by_model[HAIKU]
    assert measured == pytest.approx(2.0, abs=0.01) and configured == 2.3  # runs low
    measured, configured = by_model[SONNET]
    assert measured == pytest.approx(3.5, abs=0.01) and configured == 3.0  # runs high


def test_probe_counts_tokens_per_model_and_version() -> None:
    fake = type("Client", (), {})()
    fake.messages = _Count({(HAIKU, "web_search_20260318")})
    rows = cli.probe(fake, settings(), None, live=False)
    assert len(rows) == 3 * len(cli.TOOL_VERSIONS)
    refused = [(m, v) for m, v, ok, _ in rows if not ok]
    assert refused == [(HAIKU, "web_search_20260318")]
    assert all("temperature" not in k for k in fake.messages.seen)


@pytest.mark.integration
def test_count_tokens_command_prints_the_fix(
    db: Conn, market: list[str], monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    fake = type("Client", (), {})()
    fake.messages = _Tokens()
    monkeypatch.setattr(cli, "client", lambda s: fake)
    monkeypatch.setattr(cli, "get_settings", lambda: settings())
    cli.cmd_count_tokens(db, argparse.Namespace(isin=market[1], as_of=AS_OF.isoformat()))
    out = capsys.readouterr().out
    assert "UNDER-COUNTS" in out and "ok, runs high" in out
    assert "TOKENS__BY_MODEL='{\"claude-haiku-5-5\": 1.9}'" in out
