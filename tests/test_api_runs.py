"""The Phase 6 routes: /runs (queue, nightly, calls, re-run), /audit (read only, export),
/settings (caps, kill switch, nightly) and /watchlist."""

from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from psycopg.rows import TupleRow

import services.api.main as main_api
from services.api import audit as audit_api
from services.api import runs as runs_api
from services.api import settings as settings_api
from services.api import watchlist as watchlist_api
from services.api.main import app
from services.config import Settings, get_settings
from services.council.orchestrator import run_full
from services.db import connect
from services.factors.compute import run_screen
from services.worker import queue as q
from tests.fake_claude import StatelessAPI
from tests.synthetic import AS_OF, seed_market
from tests.test_nightly import NOW, go, hooks
from tests.test_nightly import settings as nightly_settings

LOCAL = "http://localhost"  # the API answers only to local host names

Conn = psycopg.Connection[TupleRow]


@pytest.fixture
def market(db: Conn) -> list[str]:
    isins = seed_market(db, per_industry=3)
    run_screen(db, AS_OF)
    return isins


@pytest.fixture
def env() -> dict[str, Any]:
    return {}


@pytest.fixture
def client(
    monkeypatch: pytest.MonkeyPatch, schema_url: str, db: Conn, env: dict[str, Any]
) -> Iterator[TestClient]:
    for mod in (runs_api, audit_api, settings_api, watchlist_api, main_api):
        monkeypatch.setattr(mod, "connect", lambda url=None, **kw: connect(schema_url, **kw))
    s = nightly_settings(**env)
    monkeypatch.setattr(runs_api, "get_settings", lambda: s)
    monkeypatch.setattr(main_api, "get_settings", lambda: s)
    monkeypatch.setattr(settings_api, "utcnow", lambda: NOW)
    app.dependency_overrides[get_settings] = lambda: s
    app.dependency_overrides[settings_api.utcnow] = lambda: NOW
    yield TestClient(app, base_url=LOCAL)
    app.dependency_overrides.clear()


def council(db: Conn, isin: str, s: Settings | None = None) -> int:
    run = run_full(db, StatelessAPI(), s or nightly_settings(), isin, AS_OF, now=lambda: NOW)
    return run.run_id


# --- /runs ---------------------------------------------------------------------------------------


@pytest.mark.integration
def test_rerun_queues_and_the_queue_view_tracks_it(
    client: TestClient, db: Conn, schema_url: str, market: list[str]
) -> None:
    r = client.post("/runs/queue", json={"isin": market[2].lower(), "reason": "new results"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["isin"] == market[2] and body["kill_switch"] is False
    assert client.post("/runs/queue", json={"isin": market[2]}).status_code == 409
    assert client.post("/runs/queue", json={"isin": "INE999Z99999"}).status_code == 404
    assert client.post("/runs/queue", json={"isin": "short"}).status_code == 422

    [queued] = client.get("/runs/queue").json()
    assert (queued["status"], queued["source"], queued["reason"]) == (
        "queued",
        "ui",
        "new results",
    )
    assert queued["run_id"] is None and queued["totals"]["calls"] == 0

    q.run_queue(
        db,
        nightly_settings(),
        now=lambda: NOW,
        api=StatelessAPI(),
        connect_run=hooks(schema_url).connect_run,
    )
    [done] = client.get("/runs/queue", params={"source": "ui"}).json()
    assert done["status"] == "done" and done["outcome"] == "completed"
    assert done["batch"] is False and done["action"] is not None
    totals = done["totals"]
    assert totals["calls"] > 10 and totals["failed_calls"] == 0
    assert totals["models_served"] == ["claude-haiku-5-5", "claude-sonnet-5-5"]
    assert Decimal(totals["cost_usd"]) > 0
    assert client.get("/runs/queue", params={"status": "queued"}).json() == []


@pytest.mark.integration
def test_rerun_with_the_kill_switch_on_says_it_waits(
    client: TestClient, db: Conn, market: list[str]
) -> None:
    db.execute("UPDATE app_settings SET kill_switch = true")
    body = client.post("/runs/queue", json={"isin": market[0]}).json()
    assert body["kill_switch"] is True and "kill switch is on" in body["note"]


@pytest.mark.integration
def test_run_calls_show_rounds_tokens_searches_and_served_models(
    client: TestClient, db: Conn, market: list[str]
) -> None:
    run_id = council(db, market[1])
    body = client.get(f"/runs/{run_id}/calls").json()
    assert body["outcome"] == "completed" and body["batch"] is False
    rounds = {r["round"]: r for r in body["rounds"]}
    assert {1, 2} <= set(rounds)
    assert {a["status"] for a in rounds[1]["agents"]} == {"VALID"}
    assert len(rounds[1]["agents"]) == 7
    calls = body["calls"]
    assert len(calls) == body["totals"]["calls"]
    assert sum(Decimal(c["cost_usd"]) for c in calls) == Decimal(body["totals"]["cost_usd"])
    assert sum(r["totals"]["calls"] for r in body["rounds"]) == len(calls)
    assert all(c["model_served"] for c in calls) and all(c["effort"] for c in calls)
    assert client.get("/runs/999999/calls").status_code == 404


@pytest.mark.integration
def test_nightly_views(client: TestClient, db: Conn, schema_url: str, market: list[str]) -> None:
    for isin in market[:2]:
        db.execute("INSERT INTO watchlist (isin) VALUES (%s)", (isin,))
    go(db, schema_url, nightly_settings(nightly={"top_n": 1}), StatelessAPI())
    [n] = client.get("/runs/nightly").json()
    assert n["status"] == "succeeded" and (n["selected"], n["done"], n["deferred"]) == (3, 3, 0)
    detail = client.get(f"/runs/nightly/{n['id']}").json()
    assert [s["step"] for s in detail["steps"]][:3] == ["token", "ingest", "screen"]
    assert [p["reason"] for p in detail["picks"]] == ["watchlist", "watchlist", "top 1"]
    assert {r["status"] for r in detail["requests"]} == {"done"}
    assert all(r["batch"] for r in detail["requests"])
    assert client.get("/runs/nightly/999").status_code == 404


# --- /audit --------------------------------------------------------------------------------------


@pytest.mark.integration
def test_audit_is_read_only_and_exports(client: TestClient, db: Conn, market: list[str]) -> None:
    run_id = council(db, market[1])
    [row] = client.get("/audit/runs").json()
    assert row["run_id"] == run_id and row["outcome"] == "completed"
    assert row["models_requested"] and row["models_served"]
    assert client.get("/audit/runs", params={"isin": market[0]}).json() == []
    d = client.get(f"/audit/runs/{run_id}").json()
    assert d["missing"] == [] and d["pack_tokens"] > 0
    assert len(d["outputs"]) >= 7 and d["claim_labels"] and len(d["calc_calls"]) == 2
    assert "deep_reasoner r1" in d["prompts"]
    r = client.get(f"/audit/runs/{run_id}/export")
    assert r.headers["content-disposition"] == f'attachment; filename="council-run-{run_id}.json"'
    dump = r.json()
    assert dump["run"]["id"] == run_id and dump["pack"]["sha256"] == d["pack_sha256"]
    assert len(dump["calls"]) == d["calls"] and dump["verdict"]["action"] == d["action"]
    assert client.get("/audit/runs/999999").status_code == 404
    assert client.get("/audit/runs/999999/export").status_code == 404
    routes = [r for r in audit_api.router.routes if isinstance(r, APIRoute)]
    assert len(routes) == 3 and {m for r in routes for m in r.methods or ()} == {"GET"}


# --- /settings -----------------------------------------------------------------------------------


@pytest.mark.integration
def test_settings_show_state_without_secrets(client: TestClient, db: Conn) -> None:
    r = client.get("/settings")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["keys"] == {"anthropic": False, "upstox": True, "kite": False}
    assert "test-token" not in r.text
    assert body["kill_switch"] == {"on": False, "env": False, "settings": False}
    assert body["caps"]["env"]["per_day_usd"] == "60.00"
    assert body["caps"]["override"]["per_day_usd"] is None
    assert body["nightly"]["enabled"] is True and body["nightly"]["run_at"] == "23:15"
    # $60 a day, 10% kept back, $0.60 a stock: 90 stocks of room.
    assert body["nightly"]["capacity"] == 90 and body["nightly"]["measured"] is False
    assert [s["job"] for s in body["schedules"]] == ["prices", "nightly", "queue", "fundamentals"]
    assert body["kite"]["price_source"] == "upstox" and body["kite"]["connected"] is False


@pytest.mark.integration
def test_caps_can_only_be_lowered(client: TestClient, db: Conn) -> None:
    r = client.put("/settings/caps", json={"per_day_usd": 61})
    assert r.status_code == 422 and "only lower" in r.json()["detail"]
    assert client.put("/settings/caps", json={"per_day_usd": 0}).status_code == 422
    body = client.put("/settings/caps", json={"per_day_usd": 12.5, "reason": "quiet week"}).json()
    assert body["caps"]["effective"]["per_day_usd"] == "12.50"
    assert body["caps"]["effective"]["per_run_usd"] == "5.00"
    assert body["events"][0] == {
        "at": body["events"][0]["at"],
        "field": "per_day_usd",
        "old": None,
        "new": "12.5",
        "reason": "quiet week",
    }
    body = client.put("/settings/caps", json={}).json()
    assert body["caps"]["effective"]["per_day_usd"] == "60.00"
    assert [e["field"] for e in body["events"]] == ["per_day_usd", "per_day_usd"]
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        db.execute("DELETE FROM settings_events")


@pytest.mark.integration
def test_kill_switch_from_settings(client: TestClient, db: Conn) -> None:
    body = client.put("/settings/kill-switch", json={"on": True, "reason": "test"}).json()
    assert body["kill_switch"] == {"on": True, "env": False, "settings": True}
    assert client.get("/health").json()["kill_switch"] is True
    body = client.put("/settings/kill-switch", json={"on": False}).json()
    assert body["kill_switch"]["on"] is False
    assert client.get("/health").json()["kill_switch"] is False
    assert [e["new"] for e in body["events"]] == ["off", "on"]


@pytest.mark.integration
@pytest.mark.parametrize("env", [{"kill_switch": True}])
def test_env_kill_switch_cant_be_turned_off_from_settings(client: TestClient) -> None:
    r = client.put("/settings/kill-switch", json={"on": False})
    assert r.status_code == 409 and "KILL_SWITCH" in r.json()["detail"]
    assert client.get("/settings").json()["kill_switch"]["on"] is True


@pytest.mark.integration
def test_nightly_can_be_paused(client: TestClient, db: Conn) -> None:
    assert (
        client.put("/settings/nightly", json={"enabled": False}).json()["nightly"]["enabled"]
        is False
    )
    assert db.execute("SELECT nightly_enabled FROM app_settings").fetchone() == (False,)


# --- /watchlist ----------------------------------------------------------------------------------


@pytest.mark.integration
def test_watchlist_add_list_remove(client: TestClient, market: list[str]) -> None:
    assert client.get("/watchlist").json() == []
    item = client.put(f"/watchlist/{market[0].lower()}", json={"note": "results due"}).json()
    assert item["isin"] == market[0] and item["note"] == "results due"
    assert client.put(f"/watchlist/{market[0]}").json()["note"] == "results due"
    assert [w["isin"] for w in client.get("/watchlist").json()] == [market[0]]
    assert client.put("/watchlist/INE999Z99999").status_code == 404
    assert client.delete(f"/watchlist/{market[0]}").status_code == 204
    assert client.delete(f"/watchlist/{market[0]}").status_code == 404
    assert client.get("/watchlist").json() == []
