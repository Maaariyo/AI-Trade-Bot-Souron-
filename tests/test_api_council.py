"""GET /council/... (Phase 5): the Stock Council page's data, read from the audit tables."""

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import TupleRow

from services.api import council as council_api
from services.api.main import app
from services.council.orchestrator import run_full
from services.council.schemas import DISCLAIMER
from services.db import connect
from services.factors.compute import run_screen
from tests.fake_claude import Router
from tests.synthetic import AS_OF, seed_market
from tests.test_council_debate import scripts_for, settings, split_scripts

LOCAL = "http://localhost"  # the API answers only to local host names

Conn = psycopg.Connection[TupleRow]
NOW = datetime(2026, 11, 20, 12, tzinfo=UTC)
WEB = Path(__file__).parents[1] / "apps" / "web"


@pytest.fixture
def market(db: Conn) -> list[str]:
    isins = seed_market(db, per_industry=3)
    run_screen(db, AS_OF)
    return isins


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, schema_url: str, db: Conn) -> Iterator[TestClient]:
    monkeypatch.setattr(council_api, "connect", lambda **kw: connect(schema_url, **kw))
    yield TestClient(app, base_url=LOCAL)


def council(db: Conn, isin: str, scripts: dict[str, Any]) -> int:
    return run_full(db, Router(scripts), settings(), isin, AS_OF, now=lambda: NOW).run_id


def test_web_disclaimer_is_word_for_word() -> None:
    assert f'"{DISCLAIMER}"' in (WEB / "components" / "disclaimer.tsx").read_text().replace(
        '=\n  "', '= "'
    )


@pytest.mark.integration
def test_no_verdict_is_404(client: TestClient, market: list[str]) -> None:
    r = client.get(f"/council/{market[0]}/latest")
    assert r.status_code == 404 and "make council" in r.json()["detail"]
    assert client.get("/council/runs/999").status_code == 404


@pytest.mark.integration
def test_latest_verdict_with_round3(client: TestClient, db: Conn, market: list[str]) -> None:
    run_id = council(db, market[0], split_scripts())
    r = client.get(f"/council/{market[0].lower()}/latest")
    assert r.status_code == 200
    body = r.json()
    assert body["run_id"] == run_id and body["disclaimer"] == DISCLAIMER

    v = body["verdict"]
    assert v["rounds"] == 3 and v["analysts_counted"] == 5 and v["analysts_total"] == 5
    assert v["round2_dispersion"] == pytest.approx(38.83, abs=0.01)
    assert v["round2_conviction"] == pytest.approx(3 / 3.6)
    assert v["conviction"] == pytest.approx(-15 / 3.6) and v["action"] == "HOLD"
    assert body["chair"]["status"] == "VALID" and "HOLD" in body["chair"]["summary"]

    agents = {a["agent_id"]: a for a in body["agents"]}
    assert [a["role"] for a in body["agents"]] == ["analyst"] * 5 + ["advocate"] * 2
    assert agents["deep_reasoner"]["weight"] == 1.5 and agents["risk_on"]["weight"] is None
    news = agents["news_catalyst"]
    assert [x["score"] for x in news["rounds"]] == [60, 60, 30]
    assert news["final_round"] == 3 and news["score"] == 30 and news["counted"]

    # evidence resolved from the pack and the calc log
    deep_points = agents["deep_reasoner"]["rounds"][0]["key_points"]
    calc = deep_points[0]["evidence"][0]
    assert calc["kind"] == "calc" and calc["ref"] == "dcf_1" and calc["found"]
    assert "implied_growth_pct" in calc["value"]["outputs"]
    data = agents["news_catalyst"]["rounds"][0]["key_points"][0]["evidence"][0]
    assert data == {"kind": "data", "ref": "mgmt.guidance", "value": data["value"], "found": True}
    assert deep_points[0]["label"] == "verified" and deep_points[0]["labelled_by"] == "verifier"

    # the timeline: every rebuttal resolved to its target claim and labelled
    t1, t2, t3 = body["timeline"]
    assert t1["verifier"] == {"verified": 8, "unverified": 0, "false": 0}
    assert len(t2["rebuttals"]) == 5 and t2["dispersion_after"] == v["round2_dispersion"]
    for rb in t2["rebuttals"]:
        assert rb["target_agent"] in ("deep_reasoner", "news_catalyst")
        assert rb["target_claim"] and rb["target_label"] == "verified"
        assert rb["label"] == "verified" and rb["shown_as"].endswith("1")
    by = [(rb["by"], rb["target_agent"]) for rb in t2["rebuttals"]]
    assert ("capital_preserver", "news_catalyst") in by
    assert [(c["agent_id"], c["point"]) for c in t3["contested"]] == [
        ("deep_reasoner", 1),
        ("news_catalyst", 1),
        ("industry_macro", 1),
    ]
    assert all(c["claim"] for c in t3["contested"])
    assert [(rb["by"], rb["target_agent"]) for rb in t3["rebuttals"]] == [
        ("risk_on", "industry_macro")
    ]
    move = next(m for m in t3["moves"] if m["agent_id"] == "news_catalyst")
    assert (move["before"], move["after"]) == (60, 30) and "Cut by 30" in move["reason"]
    assert t3["dispersion_after"] == v["dispersion"]

    # what would flip it: C is -4.17, so +19.17 to ACCUMULATE or -10.83 to REDUCE
    flips = {f["direction"]: f for f in body["flips"]}
    assert flips["up"]["action"] == "ACCUMULATE" and flips["up"]["at"] == 15
    assert flips["up"]["change"] == pytest.approx(15 + 15 / 3.6)
    assert flips["down"]["action"] == "REDUCE"
    assert len(body["would_change"]) == 3
    assert body["would_change"][0]["agent_id"] == "deep_reasoner"  # largest v, first in order
    assert body["bear"][0]["agent_id"] == "deep_reasoner"
    assert all(p["direction"] == "-" and p["label"] != "false" for p in body["bear"])

    assert "financials" in body["pack"] and "base_rates" not in body["pack"]
    company = body["company"]
    assert company["isin"] == market[0] and company["name"]
    assert company["close_rs"] > 0 and isinstance(company["change_1d_pct"], float)
    audit = body["audit"]
    assert audit["pack_sha256"] and audit["calc_calls"] >= 2
    calls = {c["agent_id"]: c for c in audit["calls"]}
    assert {"verifier", "chair"} <= calls.keys() and len(calls) == 9
    assert all(len(c["prompt_sha256"]) == 1 for c in audit["calls"])
    assert [h["run_id"] for h in body["history"]] == [run_id]


@pytest.mark.integration
def test_runs_by_id_and_latest_is_newest(client: TestClient, db: Conn, market: list[str]) -> None:
    first = council(db, market[0], scripts_for())
    second = council(db, market[0], scripts_for())
    latest = client.get(f"/council/{market[0]}/latest").json()
    assert latest["run_id"] == second
    assert [h["run_id"] for h in latest["history"]] == [second, first]
    old = client.get(f"/council/runs/{first}").json()
    assert old["run_id"] == first and old["verdict"]["rounds"] == 2
    assert len(old["timeline"]) == 2 and old["timeline"][1]["contested"] == []
    forced = [rb for rb in old["timeline"][1]["rebuttals"] if rb["by"] == "risk_on"]
    assert [rb["target_agent"] for rb in forced] == ["management_governance", "news_catalyst"]
