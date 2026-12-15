"""The verifier (Phase 5): evidence resolved by code, labels from the model, code labels
where no model is needed, fallbacks that neither penalise nor certify, and the audit."""

import json
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest
from psycopg.rows import TupleRow

from services.config import Settings
from services.council import verifier
from services.council.agent import COUNCIL, RunContext, open_run, run_round
from services.council.schemas import CalcEvidence, DataEvidence, UrlEvidence
from services.council.validator import Sources
from services.council.verifier import (
    Claim,
    EvidenceBook,
    Label,
    claims_of,
    false_share,
    pack_value,
    page_excerpt,
    parse_labels,
    request_text,
    tool_record_lookup,
    verify,
)
from services.factors.compute import run_screen
from tests.fake_claude import (
    HAIKU,
    Router,
    Step,
    claims_in,
    msg,
    round1_scripts,
    text,
    verifier_reply,
)
from tests.synthetic import AS_OF, seed_market

Conn = psycopg.Connection[TupleRow]
NOW = datetime(2026, 11, 20, 12, tzinfo=UTC)


def settings(**over: Any) -> Settings:
    return Settings(_env_file=None, **over)


@pytest.fixture
def market(db: Conn) -> list[str]:
    isins = seed_market(db, per_industry=3)
    run_screen(db, AS_OF)
    return isins


def context(db: Conn, isin: str, scripts: dict[str, list[Step]], **over: Any) -> RunContext:
    return open_run(db, Router(scripts), settings(**over), isin, AS_OF, COUNCIL, now=lambda: NOW)


def claim(text_: str, *evidence: Any, agent: str = "news_catalyst", idx: int = 1) -> Claim:
    return Claim(agent, 1, "key_point", idx, text_, "+", tuple(evidence))


def book(ctx: RunContext, sources: dict[tuple[str, int], Sources] | None = None) -> EvidenceBook:
    return EvidenceBook(ctx.pack.data, tool_record_lookup(ctx), sources or {})


# --- Pure parts ---------------------------------------------------------------------------


def test_pack_value_walks_dotted_paths() -> None:
    data = {"a": {"b": {"c": 3}}, "x": [1]}
    assert pack_value(data, "a.b.c") == 3
    assert pack_value(data, "a.b") == {"c": 3}
    assert pack_value(data, "a.z") is None and pack_value(data, "x.0") is None


def test_page_excerpt_keeps_the_text_around_the_claims_numbers() -> None:
    page = "x" * 2000 + " Revenue rose 14.2% to Rs 3,210 crore. " + "y" * 2000
    excerpt = page_excerpt([page], "Revenue rose 14.2% in Q2")
    assert "14.2%" in excerpt and len(excerpt) < 1000
    assert page_excerpt([page], "No numbers here").startswith("x")
    assert page_excerpt([], "14.2%") == ""


def test_parse_labels_needs_exactly_the_ids_sent() -> None:
    parse = parse_labels(["c1", "c2"])
    good = {"labels": [{"id": i, "label": "verified", "reason": "ok"} for i in ("c1", "c2")]}
    out, errors = parse(json.dumps(good))
    assert out is not None and errors == []
    _, errors = parse(json.dumps({"labels": good["labels"][:1]}))
    assert errors == ["labels missing for c2"]
    extra = good["labels"] + [{"id": "c9", "label": "false", "reason": "x"}]
    _, errors = parse(json.dumps({"labels": extra}))
    assert errors == ["labels for unknown ids c9"]
    _, errors = parse(json.dumps({"labels": good["labels"] + good["labels"][:1]}))
    assert errors == ["an id was labelled more than once"]
    _, errors = parse(json.dumps({"labels": [{"id": "c1", "label": "maybe", "reason": "x"}]}))
    assert errors and errors[0].startswith("schema:")
    assert parse("no json")[1] == ["the reply was not a JSON object"]


def test_same_point_and_false_share() -> None:
    a = claim("Revenue rose", DataEvidence(type="data", field="x"))
    assert a.same_point(claim("Revenue rose ", DataEvidence(type="data", field="x")))
    assert not a.same_point(claim("Revenue rose", DataEvidence(type="data", field="y")))
    assert not a.same_point(claim("Revenue rose", agent="risk_on"))
    labels = [
        Label(claim("a", idx=1), "false", "", "verifier"),
        Label(claim("b", idx=2), "verified", "", "verifier"),
        Label(claim("c", idx=3), "unverified", "", "code"),
        Label(Claim("news_catalyst", 1, "rebuttal", 1, "r", None, ()), "false", "", "verifier"),
    ]
    assert false_share(labels, "news_catalyst", 1) == pytest.approx(1 / 3)  # rebuttals don't count
    assert false_share(labels, "risk_on", 1) == 0.0


# --- One pass against the fake API -----------------------------------------------------------


@pytest.mark.integration
def test_round1_claims_are_labelled_with_resolved_evidence(db: Conn, market: list[str]) -> None:
    def rule(c: dict[str, Any]) -> str:
        return "false" if "probability-weighted" in c["claim"] else "verified"

    scripts = round1_scripts() | {"verifier": [verifier_reply(rule)]}
    ctx = context(db, market[1], scripts)
    results = run_round(ctx, COUNCIL)
    claims = [c for r in results for c in claims_of(r)]
    sources = {(r.agent_id, r.round): r.sources for r in results}
    labels = verify(ctx, claims, book(ctx, sources), round_no=1)

    assert [x.claim for x in labels] == claims and len(claims) == 8
    assert {x.by for x in labels} == {"verifier"}
    assert false_share(labels, "deep_reasoner", 1) == 0.5
    assert false_share(labels, "risk_on", 1) == 0.0

    api = ctx.api
    assert isinstance(api, Router)
    [request] = api.fakes["verifier"].requests
    assert request["model"] == HAIKU and "tools" not in request
    assert request["output_config"]["effort"] == "low"
    assert "data_pack" not in json.dumps(request["messages"])  # evidence only, not the pack
    sent = {c["claim"]: c for c in claims_in(request)}
    dcf_claim = next(c for t, c in sent.items() if "cost of equity" in t)
    [ev] = dcf_claim["evidence"]
    assert ev["cites"] == "tool result dcf_1"
    assert ev["result"]["tool"] == "reverse_dcf"
    assert ev["result"]["assumptions (chosen by the agent)"]["cost_of_equity_pct"] == 13
    mgmt = next(c for c in sent.values() if "too few verified targets" in c["claim"])
    assert mgmt["evidence"][0]["cites"] == "data pack field mgmt.guidance"
    assert json.loads(mgmt["evidence"][0]["value"]) == ctx.pack.data["mgmt"]["guidance"]

    rows = db.execute(
        "SELECT agent_id, round, kind, idx, label, labelled_by FROM council_claim_labels "
        "WHERE agent_id = 'deep_reasoner' ORDER BY idx"
    ).fetchall()
    assert rows == [
        ("deep_reasoner", 1, "key_point", 1, "verified", "verifier"),
        ("deep_reasoner", 1, "key_point", 2, "false", "verifier"),
    ]
    call = db.execute(
        "SELECT agent_id, round, seq, model_served FROM council_calls WHERE agent_id = 'verifier'"
    ).fetchall()
    assert call == [("verifier", 1, 1, HAIKU)]
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        db.execute("UPDATE council_claim_labels SET label = 'verified'")


@pytest.mark.integration
def test_code_labels_and_carried_labels_need_no_call(db: Conn, market: list[str]) -> None:
    ctx = context(db, market[1], {"verifier": []})
    ev = DataEvidence(type="data", field="price.close_rs")
    earlier = [Label(claim("Close is high", ev), "false", "wrong period", "verifier")]
    later = Claim("news_catalyst", 2, "key_point", 1, "Close is high", "+", (ev,))
    labels = verify(
        ctx, [later, claim("No evidence at all", idx=2)], book(ctx), round_no=2, earlier=earlier
    )
    assert [(x.label, x.by, x.reason) for x in labels] == [
        ("false", "carried", "wrong period"),
        ("unverified", "code", "no evidence cited"),
    ]
    assert isinstance(ctx.api, Router) and ctx.api.fakes["verifier"].requests == []


@pytest.mark.integration
def test_a_malformed_reply_is_retried_then_falls_back(db: Conn, market: list[str]) -> None:
    half = {"labels": [{"id": "c1", "label": "false", "reason": "x"}]}
    ctx = context(db, market[1], {"verifier": [msg([text(json.dumps(half))])] * 2})
    claims = [
        claim("A", DataEvidence(type="data", field="price.close_rs"), idx=1),
        claim("B", DataEvidence(type="data", field="price.mcap_cr"), idx=2),
    ]
    labels = verify(ctx, claims, book(ctx), round_no=1)
    assert {(x.label, x.by) for x in labels} == {("unverified", "fallback")}
    assert "labels missing for c2" in labels[0].reason
    assert isinstance(ctx.api, Router)
    retry = ctx.api.fakes["verifier"].requests[1]["messages"][-1]["content"]
    assert "labels missing for c2" in retry


@pytest.mark.integration
def test_budget_stop_falls_back_without_a_call(db: Conn, market: list[str]) -> None:
    ctx = context(db, market[1], {"verifier": []}, kill_switch=True)
    labels = verify(
        ctx, [claim("A", DataEvidence(type="data", field="price.close_rs"))], book(ctx), round_no=1
    )
    assert labels[0].by == "fallback" and labels[0].reason.startswith("verifier budget")


@pytest.mark.integration
def test_claims_go_in_chunks_with_one_audit_sequence(
    db: Conn, market: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(verifier, "MAX_CLAIMS_PER_CALL", 2)
    ctx = context(db, market[1], {"verifier": [verifier_reply()] * 3})
    claims = [
        claim(f"Point {i}", DataEvidence(type="data", field="price.close_rs"), idx=i)
        for i in range(1, 6)
    ]
    labels = verify(ctx, claims, book(ctx), round_no=1)
    assert [x.claim.idx for x in labels] == [1, 2, 3, 4, 5]
    assert {x.by for x in labels} == {"verifier"}
    seqs = db.execute(
        "SELECT seq FROM council_calls WHERE agent_id = 'verifier' ORDER BY seq"
    ).fetchall()
    assert seqs == [(1,), (2,), (3,)]


@pytest.mark.integration
def test_evidence_that_cannot_be_found_is_said_so(db: Conn, market: list[str]) -> None:
    ctx = context(db, market[1], {})
    c = claim(
        "Q2 revenue rose 14.2%",
        DataEvidence(type="data", field="no.such.field"),
        CalcEvidence(type="calc", id="calc_9"),
        UrlEvidence(type="url", url="https://www.bseindia.com/x.pdf"),
    )
    pages = Sources()
    pages.add("https://ir.example.com/q2", "Q2 revenue rose 14.2% on volumes.")
    text_, ids = request_text([c], book(ctx, {("news_catalyst", 1): pages}))
    [item] = json.loads(text_[text_.index("{") :])["claims"]
    assert ids == {"c1": c} and item["direction"] == "for owning"
    assert [e.get("value") or e.get("result") or e.get("page") for e in item["evidence"]] == [
        "not in the data pack",
        "no such result was logged",
        "not retrieved in this response",
    ]
