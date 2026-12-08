"""Rounds 2 and 3, the Chair and the full run (Phase 5), against the fake API.

Two scripted councils carry most of the tests:
- the default scores, where 4 of 5 analysts are neutral: both advocates must dissent,
  D after Round 2 is 15.28 and Round 3 doesn't run;
- a split council (no majority), where D after Round 2 is 38.83 and Round 3 runs on the
  three most rebutted analyst claims.
"""

import json
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import psycopg
import pytest
from psycopg.rows import TupleRow

from services.config import Settings
from services.council import __main__ as cli
from services.council import debate
from services.council.agent import COUNCIL, AgentResult
from services.council.debate import (
    contested_claims,
    majority,
    peer_labels,
    rebuttal_check,
    side,
    strongest_claims,
)
from services.council.orchestrator import FullRun, run_full
from services.council.schemas import ANALYSTS, DISCLAIMER, AgentOpinion, OpinionOut
from services.council.verifier import Claim, Label
from services.factors.compute import run_screen
from tests.fake_claude import (
    HAIKU,
    SCORES,
    SONNET,
    Router,
    Step,
    brief_of,
    chair_reply,
    claims_in,
    data,
    debate_reply,
    kp,
    msg,
    opinion,
    peer_with_score,
    round1_scripts,
    section,
    text,
    verifier_reply,
)
from tests.synthetic import AS_OF, seed_market

Conn = psycopg.Connection[TupleRow]
NOW = datetime(2026, 11, 20, 12, tzinfo=UTC)
SPLIT = SCORES | {
    "news_catalyst": 60,
    "company_peers": 40,
    "industry_macro": -50,
    "management_governance": 0,
}


def settings(**over: Any) -> Settings:
    return Settings(_env_file=None, **over)


@pytest.fixture
def market(db: Conn) -> list[str]:
    isins = seed_market(db, per_industry=3)
    run_screen(db, AS_OF)
    return isins


def model_of(agent: str) -> str:
    return SONNET if agent == "deep_reasoner" else HAIKU


def scripts_for(
    round2: dict[str, list[Step]] | None = None,
    round3: dict[str, list[Step]] | None = None,
    *,
    scores: dict[str, int] = SCORES,
    verifier: int = 2,
    chair: list[Step] | None = None,
) -> dict[str, list[Step]]:
    """Round 1 for all 7, then each agent's Round 2 (and 3) steps: by default one reply
    that keeps the score and rebuts whatever the brief forces."""
    scripts = round1_scripts(scores=scores)
    for a in COUNCIL:
        scripts[a] += (round2 or {}).get(a) or [debate_reply(model=model_of(a))]
        if round3 is not None:
            scripts[a] += round3.get(a) or [debate_reply(targets=none, model=model_of(a))]
    scripts["verifier"] = [verifier_reply() for _ in range(verifier)]
    scripts["chair"] = chair or [chair_reply()]
    return scripts


def none(brief: str) -> list[str]:
    return []


def peer(score: int, point: int = 1) -> Callable[[str], str]:
    """The target "<label><point>" for the peer this viewer sees with this R1 score."""
    return lambda brief: f"{peer_with_score(brief, score)}{point}"


def targets(*picks: Callable[[str], str]) -> Callable[[str], list[str]]:
    return lambda brief: [p(brief) for p in picks]


def round3_member(score: int, point: int = 1) -> Callable[[str], str]:
    """In a Round 3 brief: the label of the member with this score after Round 2."""

    def pick(brief: str) -> str:
        scores = section(brief, "Scores after Round 2:")
        return f"{next(s['member'] for s in scores if s['score'] == score)}{point}"

    return pick


def full(db: Conn, isin: str, scripts: dict[str, list[Step]], **kw: Any) -> tuple[FullRun, Router]:
    router = Router(scripts)
    run = run_full(db, router, settings(), isin, AS_OF, now=lambda: NOW, **kw)
    for agent, fake in router.fakes.items():
        assert fake.script == [], f"{agent} left steps unused"
    return run, router


def round_requests(router: Router, agent: str, round_no: int) -> list[dict[str, Any]]:
    """An agent's calls in one round, in order (retries included)."""
    out = []
    for r in router.fakes[agent].requests:
        first = r["messages"][0]["content"]
        if isinstance(first, list) and f"Round {round_no}, " in first[-1]["text"]:
            out.append(r)
    return out


def brief(router: Router, agent: str, round_no: int) -> str:
    return brief_of(round_requests(router, agent, round_no)[0])


def stored_labels(db: Conn, run_id: int, viewer: str) -> dict[str, str]:
    rows = db.execute(
        "SELECT label, agent_id FROM council_peer_labels WHERE run_id = %s AND viewer = %s",
        (run_id, viewer),
    ).fetchall()
    return dict(rows)


def result(run: FullRun, round_no: int, agent: str) -> AgentResult:
    return next(r for r in run.rounds[round_no] if r.agent_id == agent)


# --- Pure parts ----------------------------------------------------------------------------


def fake_result(agent: str, score: int, *points: tuple[str, str], round_no: int = 1) -> Any:
    out = json.loads(
        opinion([kp(c, data("mgmt.guidance"), direction=d) for c, d in points], score=score)
    )
    o = AgentOpinion.model_validate(
        out | {"agent_id": agent, "isin": "INE000X01010", "as_of": AS_OF, "round": round_no}
    )
    return SimpleNamespace(agent_id=agent, round=round_no, opinion=o)


def test_sides_follow_the_stance_bands() -> None:
    assert [side(s) for s in (15, 14, 0, -14, -15)] == [
        "bull",
        "neutral",
        "neutral",
        "neutral",
        "bear",
    ]


def test_majority_needs_more_than_half_of_the_valid_analysts() -> None:
    def results(*scores: int) -> Any:
        analysts = ("deep_reasoner", "news_catalyst", "company_peers", "industry_macro")
        return [fake_result(a, s) for a, s in zip(analysts, scores, strict=False)]

    assert majority(results(20, 30, -40)) == "bull"
    assert majority(results(20, 30, -40, 0)) is None  # 2 of 4 is not more than half
    # advocates don't count
    assert majority([*results(20, -20), fake_result("risk_on", 50)]) is None
    assert majority([]) is None


def test_strongest_claims_skip_false_and_off_side_points() -> None:
    deep = fake_result("deep_reasoner", 40, ("d1", "+"), ("d2", "-"), ("d3", "+"))
    news = fake_result("news_catalyst", 30, ("n1", "+"))
    peers = fake_result("company_peers", -30, ("p1", "+"))  # bear analyst: not the majority
    rs = [deep, news, peers]

    def lab(agent: str, idx: int, label: str) -> Label:
        return Label(Claim(agent, 1, "key_point", idx, "x", "+", ()), label, "", "verifier")  # type: ignore[arg-type]

    labels = [lab("deep_reasoner", 1, "false"), lab("deep_reasoner", 3, "unverified")]
    labels.append(lab("news_catalyst", 1, "verified"))
    weights = {"deep_reasoner": 1.5, "news_catalyst": 1.0, "company_peers": 1.0}
    # n1 is verified, d3 is not; d1 is false and d2 is on the other side
    assert strongest_claims(rs, labels, weights, "bull") == [
        ("news_catalyst", 1),
        ("deep_reasoner", 3),
    ]


def test_peer_labels_are_stable_per_viewer_and_differ_across_viewers() -> None:
    maps = {v: peer_labels(7, v, COUNCIL) for v in COUNCIL}
    for viewer, m in maps.items():
        assert sorted(m) == list(debate.LABELS) and viewer not in m.values()
        assert peer_labels(7, viewer, COUNCIL) == m
    # the same agent doesn't wear the same label for every viewer
    for agent in COUNCIL:
        seen = {
            next(k for k, v in m.items() if v == agent)
            for m in maps.values()
            if agent in m.values()
        }
        assert len(seen) > 1, agent


def test_rebuttal_check_rejects_unknown_repeated_and_missing_forced_targets() -> None:
    allowed = {("news_catalyst", 1): "B1", ("news_catalyst", 2): "B2", ("deep_reasoner", 1): "A1"}
    check = rebuttal_check(
        allowed, [("deep_reasoner", 1)], {"A": "deep_reasoner", "B": "news_catalyst"}
    )

    def out(*picks: tuple[str, int]) -> OpinionOut:
        o = json.loads(opinion([kp("x", data("mgmt.guidance"))]))
        o["rebuttals"] = [
            {"target": t, "point": p, "rebuttal": "No.", "evidence": []} for t, p in picks
        ]
        return OpinionOut.model_validate(o)

    assert check(out(("A", 1), ("B", 2))) == []
    errors = check(out(("C", 1), ("B", 1), ("B", 1)))
    assert errors[0].startswith("rebuttal 1 targets C1, which is not a claim you can rebut")
    assert errors[1] == "rebuttal 3 repeats a rebuttal of B1"
    assert errors[2].endswith("strongest claims: A1 not rebutted")


def test_contested_claims_rank_by_hits_then_distance_from_c() -> None:
    r1 = {
        "deep_reasoner": fake_result("deep_reasoner", -30, ("d1", "-"), ("d2", "-")),
        "news_catalyst": fake_result("news_catalyst", 60, ("n1", "+")),
        "industry_macro": fake_result("industry_macro", -50, ("i1", "-")),
    }

    def r2(agent: str, *hits: tuple[str, int]) -> Any:
        o = json.loads(opinion([kp("x", data("mgmt.guidance"))]))
        o["rebuttals"] = [
            {"target": t, "point": p, "rebuttal": "No.", "evidence": []} for t, p in hits
        ]
        o["score_change_reason"] = "Kept."
        return SimpleNamespace(agent_id=agent, opinion=OpinionOut.model_validate(o))

    plan = debate.Plan(
        labels={
            "risk_on": {"A": "deep_reasoner", "B": "news_catalyst"},
            "capital_preserver": {"C": "deep_reasoner"},
        }
    )
    round2 = [r2("risk_on", ("A", 2), ("B", 1)), r2("capital_preserver", ("C", 2))]
    # d2 has 2 hits, n1 has 1; then i1 (|-50 - 0| = 50) beats d1 (30)
    assert contested_claims(r1, round2, plan, 0.0) == [
        ("deep_reasoner", 2),
        ("news_catalyst", 1),
        ("industry_macro", 1),
    ]


def test_chair_numbers_come_only_from_checked_text() -> None:
    """A number in would_change_my_mind or risks is never validator-checked, so it can't
    back a number in the Chair's summary (CLAUDE.md rule 2)."""
    from services.council import chair
    from services.council.aggregate import AnalystInput, aggregate

    r = fake_result("news_catalyst", 20, ("Revenue rose 14.2% in FY26", "+"))
    r.opinion = r.opinion.model_copy(
        update={"would_change_my_mind": ["Margins above 23.5%"], "risks": ["Debt at 3.7x"]}
    )
    analysts = [AnalystInput(a, 20.0, 0.6, valid=True) for a in ANALYSTS]
    v = aggregate("INE000X01010", AS_OF, analysts, dict.fromkeys(ANALYSTS, 1.0))
    allowed = chair.allowed_numbers(v, {"news_catalyst": r})
    assert any(abs(x - 14.2) < 1e-9 for x in allowed)
    assert not any(abs(x - 23.5) < 1e-6 or abs(x - 3.7) < 1e-6 for x in allowed)
    _, errors = chair.parse_chair(v, allowed)(
        json.dumps(
            {
                "summary": f"{v.action}: margins above 23.5% would change it.",
                "dissent_note": "None.",
            }
        )
    )
    assert errors and "23.5" in errors[0]


# --- A council with a neutral majority: no Round 3 ------------------------------------------


@pytest.mark.integration
def test_neutral_majority_forces_both_advocates_and_skips_round3(
    db: Conn, market: list[str]
) -> None:
    run, router = full(db, market[0], scripts_for())

    assert set(run.rounds) == {1, 2}
    assert run.round2_dispersion == pytest.approx(15.275, abs=0.01)
    v = run.verdict
    assert v.conviction == pytest.approx(-5.0) and v.action == "HOLD"
    assert v.advocate_gap == 50 and v.analysts_counted == 5
    assert all(r.round == 2 for r in run.finals.values())

    # forced dissent: majority neutral; Risk-On is bull, Capital Preserver bear
    for advocate, own in (("risk_on", "bull"), ("capital_preserver", "bear")):
        text_ = brief(router, advocate, 2)
        assert f"The analysts' majority is neutral, and your Round 1 view is {own}." in text_
        labels = stored_labels(db, run.run_id, advocate)
        r = result(run, 2, advocate)
        assert r.opinion is not None and r.opinion.rebuttals is not None
        hit = [(labels[rb.target], rb.point) for rb in r.opinion.rebuttals]
        assert hit == [("management_governance", 1), ("news_catalyst", 1)]
    for analyst in ("deep_reasoner", "news_catalyst"):
        assert "You must use your rebuttals" not in brief(router, analyst, 2)

    # what a Round 2 agent sees: its own output, six labelled peers with verifier labels
    b = brief(router, "news_catalyst", 2)
    assert section(b, "Your Round 1 output:")["score"] == 0
    peers = section(b, "The other members' Round 1 outputs:")
    assert sorted(p["member"] for p in peers) == list(debate.LABELS)
    assert all(p["key_points"][0]["verifier"] == "verified" for p in peers)
    deep_seen = next(p for p in peers if p["score"] == -30)
    assert "tool result" in deep_seen["key_points"][0]["evidence"][0]  # not a citable id
    assert all("agent" not in p and "agent_id" not in p for p in peers)

    # peer labels stored per viewer, as computed
    for viewer in COUNCIL:
        assert stored_labels(db, run.run_id, viewer) == peer_labels(run.run_id, viewer, COUNCIL)


@pytest.mark.integration
def test_debate_rounds_fetch_but_dont_search_and_keep_the_prompt(
    db: Conn, market: list[str]
) -> None:
    run, router = full(db, market[0], scripts_for())

    def tool_names(r: dict[str, Any]) -> set[str]:
        return {t.get("name") for t in r.get("tools", [])}

    r1, r2 = (
        round_requests(router, "news_catalyst", 1)[0],
        round_requests(router, "news_catalyst", 2)[0],
    )
    assert {"web_search", "web_fetch"} <= tool_names(r1)
    assert "web_fetch" in tool_names(r2) and "web_search" not in tool_names(r2)
    assert r1["system"] == r2["system"]  # same cached prefix in every round
    hashes = db.execute(
        "SELECT agent_id, count(DISTINCT prompt_sha256), array_agg(DISTINCT round ORDER BY round) "
        "FROM council_calls WHERE run_id = %s GROUP BY agent_id",
        (run.run_id,),
    ).fetchall()
    for agent_id, distinct, rounds in hashes:
        assert distinct == 1, agent_id
        if agent_id in COUNCIL:
            assert rounds == [1, 2]

    # the Deep Reasoner's Round 2 points still cite its Round 1 DCF results
    deep = result(run, 2, "deep_reasoner")
    assert deep.status == "VALID" and deep.opinion is not None
    assert [e.model_dump() for e in deep.opinion.key_points[0].evidence] == [
        {"type": "calc", "id": "dcf_1"}
    ]
    assert section(brief(router, "deep_reasoner", 2), "Your Round 1 output:")["key_points"][0][
        "evidence"
    ] == [{"id": "dcf_1"}]


@pytest.mark.integration
def test_round2_labels_carry_key_points_and_check_rebuttals(db: Conn, market: list[str]) -> None:
    run, router = full(db, market[0], scripts_for())

    calls = router.fakes["verifier"].requests
    assert len(calls) == 2
    sent = claims_in(calls[1])  # Round 2: only the four advocate rebuttals are new
    assert len(sent) == 4 and all("in_reply_to" in c for c in sent)
    replied = {c["in_reply_to"] for c in sent}
    assert replied == {"The scorecard has too few verified targets to judge"}

    rows = db.execute(
        "SELECT agent_id, kind, labelled_by, count(*) FROM council_claim_labels "
        "WHERE run_id = %s AND round = 2 GROUP BY 1, 2, 3 ORDER BY 1, 2",
        (run.run_id,),
    ).fetchall()
    by = {(a, k): (lb, n) for a, k, lb, n in rows}
    assert by[("deep_reasoner", "key_point")] == ("carried", 2)
    assert by[("risk_on", "rebuttal")] == ("verifier", 2)
    assert by[("capital_preserver", "rebuttal")] == ("verifier", 2)
    assert ("news_catalyst", "rebuttal") not in by


@pytest.mark.integration
def test_verdict_row_is_stored_and_append_only(db: Conn, market: list[str]) -> None:
    run, _ = full(db, market[0], scripts_for())
    row = db.execute(
        "SELECT action, rounds, round2_dispersion, analysts_counted, advocate_gap, inputs, "
        "advocates, weights, chair_status, chair_summary, mode FROM council_verdicts "
        "WHERE run_id = %s",
        (run.run_id,),
    ).fetchone()
    assert row is not None
    action, rounds, d2, counted, gap, inputs, advocates, weights, status, summary, mode = row
    assert (action, rounds, counted, gap, status, mode) == ("HOLD", 2, 5, 50, "VALID", "personal")
    assert d2 == pytest.approx(15.275, abs=0.01)
    assert inputs["deep_reasoner"] == {
        "round": 2,
        "score": -30,
        "confidence": 0.6,
        "false_share": 0.0,
        "valid": True,
    }
    assert advocates == {
        "risk_on": {"round": 2, "score": 30},
        "capital_preserver": {"round": 2, "score": -20},
    }
    assert weights["deep_reasoner"] == 1.5 and weights["news_catalyst"] == 1.0
    assert summary is not None and "HOLD" in summary
    for sql in (
        "UPDATE council_verdicts SET action = 'BUY'",
        "DELETE FROM council_verdicts",
        "UPDATE council_claim_labels SET label = 'false'",
        "DELETE FROM council_peer_labels",
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute(sql)
    for table in ("council_verdicts", "council_claim_labels", "council_peer_labels"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute(f"TRUNCATE {table} CASCADE")


# --- Rejections and fallbacks ----------------------------------------------------------------


@pytest.mark.integration
def test_advocate_that_skips_its_forced_rebuttals_is_sent_back(db: Conn, market: list[str]) -> None:
    skip = debate_reply(targets=none)
    run, router = full(db, market[0], scripts_for({"risk_on": [skip, debate_reply()]}))
    r = result(run, 2, "risk_on")
    assert r.status == "VALID" and r.attempts == 2
    retry = round_requests(router, "risk_on", 2)[1]["messages"][-1]["content"]
    assert "you disagree with the analysts' majority, so you must rebut" in retry


@pytest.mark.integration
def test_agent_invalid_in_round2_keeps_its_round1_output(db: Conn, market: list[str]) -> None:
    bad = msg([text("I'd rather not.")])
    run, router = full(db, market[0], scripts_for({"news_catalyst": [bad, bad]}))
    assert result(run, 2, "news_catalyst").status == "INVALID"
    assert run.finals["news_catalyst"].round == 1
    assert run.verdict.analysts_counted == 5
    sent = [c for call in router.fakes["verifier"].requests[1:] for c in claims_in(call)]
    assert len(sent) == 4  # no Round 2 claims from the News analyst
    inputs = db.execute(
        "SELECT inputs FROM council_verdicts WHERE run_id = %s", (run.run_id,)
    ).fetchone()
    assert inputs is not None and inputs[0]["news_catalyst"]["round"] == 1


@pytest.mark.integration
def test_score_change_needs_a_reason_with_supported_numbers(db: Conn, market: list[str]) -> None:
    unsupported = debate_reply(score=20, reason="Raised: margins will reach 31.4% next year.")
    fixed = debate_reply(score=20, reason="Raised by 10 points from 10: the rebuttals missed.")
    run, router = full(db, market[0], scripts_for({"management_governance": [unsupported, fixed]}))
    r = result(run, 2, "management_governance")
    assert r.status == "VALID" and r.attempts == 2 and r.opinion is not None
    assert r.opinion.score == 20
    retry = round_requests(router, "management_governance", 2)[1]["messages"][-1]["content"]
    assert "31.4" in retry


@pytest.mark.integration
def test_chair_number_not_in_the_verdict_is_sent_back(db: Conn, market: list[str]) -> None:
    chair = [chair_reply(" Fair value is 42.7% above the price."), chair_reply()]
    run, router = full(db, market[0], scripts_for(chair=chair))
    assert run.chair.status == "VALID" and run.chair.summary is not None
    assert "42.7" not in run.chair.summary
    retry = router.fakes["chair"].requests[1]["messages"][-1]["content"]
    assert "is not in the verdict or the agents' outputs" in retry


@pytest.mark.integration
def test_chair_failing_twice_leaves_the_verdict_without_a_summary(
    db: Conn, market: list[str]
) -> None:
    wrong = msg([text(json.dumps({"summary": "Buy it.", "dissent_note": "None."}))], model=SONNET)
    run, _ = full(db, market[0], scripts_for(chair=[wrong, wrong]))
    assert run.chair.status == "INVALID" and run.chair.summary is None
    assert any('must state the computed action "HOLD"' in e for e in run.chair.errors)
    row = db.execute(
        "SELECT action, chair_status, chair_summary FROM council_verdicts WHERE run_id = %s",
        (run.run_id,),
    ).fetchone()
    assert row == ("HOLD", "INVALID", None)


@pytest.mark.integration
def test_max_round_1_goes_straight_to_the_verdict(db: Conn, market: list[str]) -> None:
    scripts = round1_scripts()
    scripts["verifier"] = [verifier_reply()]
    scripts["chair"] = [chair_reply()]
    run, _ = full(db, market[0], scripts, max_round=1)
    assert set(run.rounds) == {1} and run.round2_dispersion is None
    assert run.verdict.action == "HOLD" and run.chair.status == "VALID"
    assert db.execute("SELECT count(*) FROM council_peer_labels").fetchone() == (0,)
    assert db.execute("SELECT rounds FROM council_verdicts").fetchone() == (1,)


# --- A split council: Round 3 -----------------------------------------------------------------


def split_scripts(**over: list[Step]) -> dict[str, list[Step]]:
    round2: dict[str, list[Step]] = {
        "risk_on": [debate_reply(targets=targets(peer(-30)))],
        "capital_preserver": [debate_reply(targets=targets(peer(-30), peer(60)))],
        "news_catalyst": [debate_reply(targets=targets(peer(-30)))],
        "industry_macro": [debate_reply(targets=targets(peer(60)))],
    }
    round3: dict[str, list[Step]] = {
        "news_catalyst": [
            debate_reply(
                score=30, targets=none, reason="Cut by 30 points from 60: two rebuttals hold."
            )
        ],
        "risk_on": [debate_reply(targets=targets(round3_member(-50)))],
        "company_peers": [
            debate_reply(targets=targets(round3_member(0))),  # not a contested claim
            debate_reply(targets=none),
        ],
    }
    return scripts_for(round2, round3 | over, scores=SPLIT, verifier=3)


@pytest.mark.integration
def test_high_dispersion_runs_round3_on_the_most_contested_claims(
    db: Conn, market: list[str]
) -> None:
    run, router = full(db, market[0], split_scripts())

    assert set(run.rounds) == {1, 2, 3}
    assert run.round2_dispersion == pytest.approx(38.83, abs=0.01)
    # no analysts' majority, so no forced dissent
    assert "You must use your rebuttals" not in brief(router, "risk_on", 2)

    b = brief(router, "risk_on", 3)
    labels = stored_labels(db, run.run_id, "risk_on")
    contested = section(b, "The contested claims:")
    assert [(labels[c["member"]], c["point"]) for c in contested] == [
        ("deep_reasoner", 1),
        ("news_catalyst", 1),
        ("industry_macro", 1),
    ]
    assert [len(c["rebuttals"]) for c in contested] == [3, 2, 0]
    assert [x["by"] for x in contested[0]["rebuttals"]].count("you") == 1
    assert all(x["verifier"] == "verified" for x in contested[0]["rebuttals"])
    assert section(b, "Your Round 2 output:")["score"] == 30
    news_view = section(brief(router, "news_catalyst", 3), "The contested claims:")
    assert news_view[1]["member"] == "you"

    # News cut its score in Round 3; the verdict uses it
    assert run.finals["news_catalyst"].round == 3
    assert run.finals["news_catalyst"].opinion is not None
    assert run.finals["news_catalyst"].opinion.score == 30
    assert run.verdict.conviction == pytest.approx(-15 / 3.6)

    # a Round 3 rebuttal of a claim that isn't contested is sent back
    peers3 = result(run, 3, "company_peers")
    assert peers3.status == "VALID" and peers3.attempts == 2
    retry = round_requests(router, "company_peers", 3)[1]["messages"][-1]["content"]
    assert "not a claim you can rebut this round" in retry

    # Round 3's only new claim is Risk-On's rebuttal of the industry claim
    sent = claims_in(router.fakes["verifier"].requests[2])
    assert len(sent) == 1
    assert sent[0]["in_reply_to"] == "The scorecard has too few verified targets to judge"
    stored = db.execute(
        "SELECT rounds, round2_dispersion FROM council_verdicts WHERE run_id = %s",
        (run.run_id,),
    ).fetchone()
    assert stored is not None and stored[0] == 3
    assert stored[1] == pytest.approx(38.83, abs=0.01)


@pytest.mark.integration
def test_max_round_2_skips_round3_even_when_split(db: Conn, market: list[str]) -> None:
    scripts = split_scripts()
    for a in COUNCIL:
        scripts[a] = scripts[a][: len(round1_scripts()[a]) + 1]
    scripts["verifier"] = scripts["verifier"][:2]
    run, _ = full(db, market[0], scripts, max_round=2)
    assert set(run.rounds) == {1, 2}
    assert run.round2_dispersion == pytest.approx(38.83, abs=0.01)


# --- The CLI ---------------------------------------------------------------------------------


@pytest.mark.integration
def test_cli_run_is_the_full_council(
    db: Conn, schema_url: str, market: list[str], monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    router = Router(scripts_for())
    monkeypatch.setattr(cli, "get_settings", lambda: settings(database_url=schema_url))
    monkeypatch.setattr(
        cli, "client", lambda s: SimpleNamespace(beta=SimpleNamespace(messages=router))
    )
    monkeypatch.setattr(cli, "_now", lambda: NOW)
    cli.main(["run", "--isin", market[0].lower(), "--as-of", AS_OF.isoformat()])
    out = capsys.readouterr().out
    assert "rounds 2" in out and "VERDICT HOLD  (5 of 5 analysts counted)" in out
    assert "Risk-On Advocate" in out and "R1 +30  ->  R2 +30" in out
    assert "D after Round 2: 15.28" in out and "advocate gap +50" in out
    assert "Chair: The council's verdict is HOLD" in out
    assert DISCLAIMER in out
    assert cast(int, db.execute("SELECT count(*) FROM council_verdicts").fetchone()[0]) == 1  # type: ignore[index]
