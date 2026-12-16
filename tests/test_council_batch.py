"""Phase 6: run outcomes, budget aborts, and the nightly batch gateway, on the fake API."""

import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from psycopg.rows import TupleRow

from services.config import Settings
from services.council.agent import run_council
from services.council.batch import BatchGateway, custom_id_for, reconcile_orphans, ref_of
from services.council.orchestrator import FullRun, RunAborted, run_full
from services.council.transport import BatchRequestError, ResendStandard, StandardTransport
from services.db import connect
from services.factors.compute import run_screen
from services.llm.costs import Usage, cost_usd
from tests.fake_claude import (
    FakeBatches,
    StatelessAPI,
    council_reply,
    msg,
    text,
    verifier_reply,
)
from tests.synthetic import AS_OF, seed_market

Conn = psycopg.Connection[TupleRow]
NOW = datetime(2026, 11, 20, 18, tzinfo=UTC)  # 23:30 IST
FAST = {"gather_s": 0.05, "max_gather_s": 0.5, "poll_s": 0.05}


def settings(**over: Any) -> Settings:
    return Settings(_env_file=None, nightly=FAST | over.pop("nightly", {}), **over)


@pytest.fixture
def market(db: Conn) -> list[str]:
    isins = seed_market(db, per_industry=3)
    run_screen(db, AS_OF)
    return isins


class Clock:
    def __init__(self, t: datetime = NOW) -> None:
        self.t = t

    def __call__(self) -> datetime:
        return self.t


def gateway(
    api: StatelessAPI,
    s: Settings,
    conn: Conn | None = None,
    *,
    clock: Callable[[], datetime] = lambda: NOW,
    deadline: datetime = NOW + timedelta(hours=6),
) -> BatchGateway:
    return BatchGateway(api, s, deadline=deadline, conn=conn, now=clock).start()


def call_params(n: int = 0, **extra: Any) -> dict[str, Any]:
    return {
        "model": "claude-haiku-5-5",
        "max_tokens": 100,
        "system": [{"type": "text", "text": "Verifier"}],
        "messages": [{"role": "user", "content": f"hello {n}"}],
        **extra,
    }


def echo(request: dict[str, Any]) -> dict[str, Any]:
    return msg([text(str(request["messages"][0]["content"]))])


# --- Outcomes and budget aborts ------------------------------------------------------------


def outcome(db: Conn, run_id: int) -> tuple[str, str | None]:
    row = db.execute(
        "SELECT status, reason FROM council_run_outcomes WHERE run_id = %s", (run_id,)
    ).fetchone()
    assert row is not None
    return row[0], row[1]


@pytest.mark.integration
def test_completed_run_writes_its_outcome(db: Conn, market: list[str]) -> None:
    run = run_full(db, StatelessAPI(), settings(), market[1], AS_OF, now=lambda: NOW)
    assert outcome(db, run.run_id) == ("completed", None)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        db.execute("UPDATE council_run_outcomes SET status = 'failed'")


@pytest.mark.integration
def test_budget_refusal_aborts_the_run_without_a_verdict(db: Conn, market: list[str]) -> None:
    api = StatelessAPI()
    started: list[int] = []
    with pytest.raises(RunAborted, match="Round 1") as info:
        run_full(
            db,
            api,
            settings(budget={"per_run_usd": 0.0001}),
            market[1],
            AS_OF,
            now=lambda: NOW,
            on_start=started.append,
        )
    run_id = info.value.run_id
    assert started == [run_id] and api.requests == []
    status, reason = outcome(db, run_id)
    assert status == "aborted" and reason is not None and "per-run cap" in reason
    assert db.execute("SELECT count(*) FROM council_verdicts").fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM llm_holds").fetchone() == (0,)


@pytest.mark.integration
def test_kill_switch_flipped_mid_run_stops_the_next_round(
    db: Conn, market: list[str], schema_url: str
) -> None:
    """The owner hits the kill switch in /settings while Round 1 is being verified: Round 2
    makes no call and the run is aborted."""
    labels = verifier_reply()
    base = council_reply()

    def reply(request: dict[str, Any]) -> dict[str, Any]:
        if request["system"][0]["text"].startswith("# Verifier"):
            with connect(schema_url) as other:
                other.execute("UPDATE app_settings SET kill_switch = true")
            return labels(request)  # type: ignore[operator]
        return base(request)

    api = StatelessAPI(reply)
    with pytest.raises(RunAborted, match="Round 2") as info:
        run_full(db, api, settings(), market[1], AS_OF, now=lambda: NOW)
    status, reason = outcome(db, info.value.run_id)
    assert status == "aborted" and reason is not None and "kill switch is on (Settings)" in reason
    assert not any("cross-examination" in str(r["messages"]) for r in api.requests)


@pytest.mark.integration
def test_unexpected_error_marks_the_run_failed(db: Conn, market: list[str]) -> None:
    def broken(request: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("fake outage")

    with pytest.raises(RuntimeError, match="fake outage"):
        run_full(db, StatelessAPI(broken), settings(), market[1], AS_OF, now=lambda: NOW)
    run_id = db.execute("SELECT max(id) FROM council_runs").fetchone()
    assert run_id is not None
    status, reason = outcome(db, run_id[0])
    assert status == "failed" and reason == "RuntimeError: fake outage"


# --- The gateway on its own -----------------------------------------------------------------


def test_custom_ids_are_valid_and_map_back_to_the_ref() -> None:
    cid = custom_id_for("run123-management_governance-r3-12", 4567)
    assert cid == "run123-management_governance-r3-12-c4567" and len(cid) <= 64
    assert ref_of(cid) == "run123-management_governance-r3-12"
    long = custom_id_for("x" * 80 + " bad/chars", 1)
    assert len(long) <= 64 and set(long) <= set("x-c1")


def test_concurrent_calls_gather_into_one_batch() -> None:
    """Six calls parked before the gateway's loop starts go out as one batch (starting
    the loop after they park keeps the test independent of thread scheduling)."""
    api = StatelessAPI(echo)
    gw = BatchGateway(api, settings(), deadline=NOW + timedelta(hours=6), now=lambda: NOW)
    out: dict[int, str] = {}

    def one(n: int) -> None:
        served = gw.send(call_params(n), batch=True, ref=f"run1-a{n}-r1-1")
        assert served.batch and served.batch_id == "msgbatch_0001"
        out[n] = served.message.content[0].text

    threads = [threading.Thread(target=one, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for _ in range(500):
        if len(gw._pending) == 6:
            break
        time.sleep(0.01)
    gw.start()
    for t in threads:
        t.join(10)
    gw.close()
    assert out == {n: f"hello {n}" for n in range(6)}
    assert len(api.batches.created) == 1 and len(api.batches.created[0]["requests"]) == 6
    assert gw.stats.batches == 1 and gw.stats.succeeded == 6


def test_batch_requests_carry_no_fallbacks_and_group_betas() -> None:
    api = StatelessAPI(echo)
    gw = gateway(api, settings())
    with pytest.raises(ValueError, match="fallbacks"):
        gw.send(call_params(fallbacks="default"), batch=True, ref="r")
    t = threading.Thread(
        target=lambda: gw.send(call_params(1, betas=["beta-x"]), batch=True, ref="r1")
    )
    t.start()
    gw.send(call_params(2), batch=True, ref="r2")
    t.join(10)
    gw.close()
    by_betas = {tuple(c.get("betas", ())): c["requests"] for c in api.batches.created}
    assert set(by_betas) == {(), ("beta-x",)}
    assert all("betas" not in r["params"] for c in api.batches.created for r in c["requests"])


def test_result_errors_map_to_refusals_or_standard_resends() -> None:
    kinds = {"hello 0": "invalid", "hello 1": "errored", "hello 2": "expired"}
    batches = FakeBatches(outcome=lambda cid, p: kinds[p["messages"][0]["content"]])
    gw = gateway(StatelessAPI(echo, batches), settings())
    with pytest.raises(BatchRequestError) as invalid:
        gw.send(call_params(0), batch=True, ref="r0")
    assert invalid.value.invalid and invalid.value.batch_id == "msgbatch_0001"
    with pytest.raises(ResendStandard, match="api_error"):
        gw.send(call_params(1), batch=True, ref="r1")
    with pytest.raises(ResendStandard, match="expired"):
        gw.send(call_params(2), batch=True, ref="r2")
    gw.close()


def test_failed_submit_hands_calls_back() -> None:
    batches = FakeBatches()
    batches.fail_create = True
    gw = gateway(StatelessAPI(echo, batches), settings())
    with pytest.raises(ResendStandard, match="submit failed"):
        gw.send(call_params(), batch=True, ref="r")
    assert gw.send(call_params(), batch=False, ref="r").batch is False
    gw.close()


# --- A full council in batch mode ------------------------------------------------------------


def full(db: Conn, isin: str, api: Any, s: Settings, clock: Callable[[], datetime]) -> FullRun:
    return run_full(db, api, s, isin, AS_OF, now=clock)


@pytest.mark.integration
def test_full_council_runs_through_batches_at_half_price(
    db: Conn, market: list[str], schema_url: str
) -> None:
    s = settings()
    std = full(db, market[1], StandardTransport(StatelessAPI()), s, lambda: NOW)
    api = StatelessAPI()
    with connect(schema_url) as book:
        book.autocommit = True
        with gateway(api, s, book) as gw:
            run = full(db, market[2], gw, s, lambda: NOW)
    assert run.verdict.action == std.verdict.action
    assert run.cost_usd == std.cost_usd / 2  # same tokens, batch price, no searches
    batch_flag = db.execute("SELECT batch FROM council_runs WHERE id = %s", (run.run_id,))
    assert batch_flag.fetchone() == (True,)
    calls = db.execute(
        "SELECT count(*), count(batch_id) FROM council_calls WHERE run_id = %s", (run.run_id,)
    ).fetchone()
    assert calls is not None and calls[0] == calls[1] > 0
    usage = db.execute(
        "SELECT bool_and(batch) FROM llm_usage WHERE request_ref LIKE %s", (f"run{run.run_id}-%",)
    ).fetchone()
    assert usage == (True,)
    sent = [r["params"] for c in api.batches.created for r in c["requests"]]
    assert not any("fallbacks" in p or "betas" in p for p in sent)
    packs = [
        b["cache_control"]
        for p in sent
        for b in p["messages"][0]["content"]
        if isinstance(b, dict) and "cache_control" in b
    ]
    assert packs and all(c == {"type": "ephemeral", "ttl": "1h"} for c in packs)
    rows = db.execute("SELECT status, estimate_usd > 0 FROM council_batches").fetchall()
    assert rows and set(rows) == {("collected", True)}
    assert db.execute("SELECT count(*) FROM llm_holds").fetchone() == (0,)
    assert outcome(db, run.run_id) == ("completed", None)


@pytest.mark.integration
def test_calls_out_at_the_deadline_finish_on_the_standard_api(
    db: Conn, market: list[str], schema_url: str
) -> None:
    """The first batch never comes back before 06:00 IST: it is cancelled, its calls are
    logged and sent again on the standard API, and every later call goes there directly."""
    clock = Clock(NOW)
    deadline = NOW + timedelta(hours=1)
    batches = FakeBatches(hold=True)
    api = StatelessAPI(batches=batches)
    s = settings()

    def pass_deadline() -> None:
        for _ in range(200):
            if batches.created:
                clock.t = deadline + timedelta(seconds=1)
                return
            time.sleep(0.02)

    threading.Thread(target=pass_deadline).start()
    with connect(schema_url) as book:
        book.autocommit = True
        with gateway(api, s, book, clock=clock, deadline=deadline) as gw:
            run = full(db, market[1], gw, s, clock)
            assert gw.stats.deadline_hit
    assert len(batches.created) == 1 and batches.cancelled == ["msgbatch_0001"]
    resent = db.execute(
        "SELECT count(*) FROM council_calls WHERE run_id = %s AND batch_id = 'msgbatch_0001' "
        "AND error LIKE 'batch: %%resent on the standard API'",
        (run.run_id,),
    ).fetchone()
    assert resent == (len(batches.created[0]["requests"]),)
    std = db.execute(
        "SELECT count(*) FROM llm_usage WHERE request_ref LIKE %s AND NOT batch",
        (f"run{run.run_id}-%",),
    ).fetchone()
    assert std is not None and std[0] > 0
    assert outcome(db, run.run_id) == ("completed", None)
    assert db.execute("SELECT status FROM council_batches").fetchall() == [("collected",)]


@pytest.mark.integration
def test_invalid_request_in_a_batch_fails_the_agent_like_a_400(db: Conn, market: list[str]) -> None:
    batches = FakeBatches(outcome=lambda cid, p: "invalid")
    s = settings()
    with gateway(StatelessAPI(batches=batches), s) as gw:
        council = run_council(db, gw, s, market[1], AS_OF, ["industry_macro"], now=lambda: NOW)
    r = council.results[0]
    assert r.status == "FAILED" and "API refused the request" in r.errors[0]


# --- Orphans ------------------------------------------------------------------------------------


@pytest.mark.integration
def test_bookkeeping_failure_does_not_strand_calls(db: Conn) -> None:
    """Two calls with different betas go out as two batches in one submit. The first
    batch's council_batches insert fails (its id is already taken): that is logged, the
    second batch still goes out, and both calls get their results."""
    db.execute(
        "INSERT INTO council_batches (id, submitted_at, requests, estimate_usd, status, "
        "owner_seen_at) VALUES ('msgbatch_0001', %s, 1, 0, 'collected', %s)",
        (NOW, NOW),
    )
    api = StatelessAPI(echo)
    gw = BatchGateway(api, settings(), deadline=NOW + timedelta(hours=6), conn=db, now=lambda: NOW)
    out: dict[int, str] = {}

    def one(n: int, betas: list[str]) -> None:
        served = gw.send(call_params(n, betas=betas), batch=True, ref=f"run1-a{n}-r1-1")
        out[n] = served.message.content[0].text

    threads = [  # daemons, so a stranded call fails the test instead of hanging it
        threading.Thread(target=one, args=(1, ["beta-x"]), daemon=True),
        threading.Thread(target=one, args=(2, []), daemon=True),
    ]
    for t in threads:
        t.start()
    for _ in range(500):
        if len(gw._pending) == 2:
            break
        time.sleep(0.01)
    gw.start()
    for t in threads:
        t.join(10)
    gw.close()
    assert out == {1: "hello 1", 2: "hello 2"}
    assert len(api.batches.created) == 2


@pytest.mark.integration
def test_unreadable_results_are_handed_back_held_and_settled_later(
    db: Conn, market: list[str], schema_url: str
) -> None:
    """The first batch's results stream breaks after 3 results, every time. After
    RESULT_TRIES polls the gateway gives up: the 3 delivered calls stand, the rest go to
    the standard API, and a hold for the whole batch keeps counting against the caps,
    because the batch may have billed for results nobody received. The next reconcile
    records exactly those results and releases the hold."""
    s = settings()
    api = StatelessAPI()
    api.batches.fail_after = {"msgbatch_0001": 3}
    with connect(schema_url) as book:
        book.autocommit = True
        with gateway(api, s, book) as gw:
            run = full(db, market[2], gw, s, lambda: NOW)
    assert outcome(db, run.run_id) == ("completed", None)
    first = api.batches.created[0]["requests"]
    assert len(first) == 7  # Round 1: every agent's first call
    rows: dict[str, str] = dict(db.execute("SELECT id, status FROM council_batches").fetchall())
    assert rows["msgbatch_0001"] == "submitted"
    assert set(rows.values()) == {"submitted", "collected"}
    estimate = db.execute(
        "SELECT estimate_usd FROM council_batches WHERE id = 'msgbatch_0001'"
    ).fetchone()
    held = db.execute("SELECT ref, estimate_usd, batch_id FROM llm_holds").fetchall()
    assert estimate is not None and held == [("batch:msgbatch_0001", estimate[0], "msgbatch_0001")]
    calls = db.execute(
        "SELECT count(*) FILTER (WHERE response IS NOT NULL), "
        "count(*) FILTER (WHERE error LIKE 'batch: its results could not be read%%') "
        "FROM council_calls WHERE batch_id = 'msgbatch_0001'"
    ).fetchone()
    assert calls == (3, 4)

    api.batches.fail_after = {}
    out = reconcile_orphans(db, api, s, now=NOW + timedelta(minutes=20))
    assert out.settled == ["msgbatch_0001"] and out.cost_usd > 0
    refs = db.execute(
        "SELECT request_ref FROM llm_usage WHERE purpose = 'council:orphan' ORDER BY id"
    ).fetchall()
    delivered = {
        r[0]
        for r in db.execute(
            "SELECT batch_custom_id FROM council_calls "
            "WHERE batch_id = 'msgbatch_0001' AND response IS NOT NULL"
        ).fetchall()
    }
    assert len(refs) == 4 and not delivered & {r[0] for r in refs}
    assert db.execute("SELECT count(*) FROM llm_holds").fetchone() == (0,)
    status = db.execute("SELECT status FROM council_batches WHERE id = 'msgbatch_0001'")
    assert status.fetchone() == ("orphaned",)


@pytest.mark.integration
def test_orphaned_batches_are_cancelled_or_settled(db: Conn) -> None:
    s = settings()
    api = StatelessAPI(echo)
    for n in (1, 2):
        api.batches.create(
            requests=[{"custom_id": f"run9-verifier-r1-{n}-c{n}", "params": call_params(n)}]
        )
    old = NOW - timedelta(hours=1)
    for bid in ("msgbatch_0001", "msgbatch_0002"):
        db.execute(
            "INSERT INTO council_batches (id, submitted_at, requests, estimate_usd, status, "
            "owner_seen_at) VALUES (%s, %s, 1, 0.5, 'submitted', %s)",
            (bid, old, old),
        )
        db.execute(
            "INSERT INTO llm_holds (ref, estimate_usd, batch_id, expires_at) "
            "VALUES ('x', 0.5, %s, %s)",
            (bid, NOW + timedelta(hours=20)),
        )
    api.batches.hold = True
    api.batches.batches["msgbatch_0001"]["canceled"] = True  # this one has ended
    out = reconcile_orphans(db, api, s, now=NOW)
    assert out.settled == ["msgbatch_0001"] and out.canceled == ["msgbatch_0002"]
    assert out.cost_usd == 0  # its one request was cancelled before it ran
    statuses: dict[str, str] = dict(db.execute("SELECT id, status FROM council_batches").fetchall())
    assert statuses == {"msgbatch_0001": "orphaned", "msgbatch_0002": "canceling"}
    holds = db.execute("SELECT batch_id FROM llm_holds").fetchall()
    assert holds == [("msgbatch_0002",)]


@pytest.mark.integration
def test_settled_orphan_records_what_it_billed(db: Conn) -> None:
    s = settings()
    api = StatelessAPI(echo)
    api.batches.create(requests=[{"custom_id": "run9-verifier-r1-1-c1", "params": call_params()}])
    old = NOW - timedelta(hours=1)
    db.execute(
        "INSERT INTO council_batches (id, submitted_at, requests, estimate_usd, status, "
        "owner_seen_at) VALUES ('msgbatch_0001', %s, 1, 0.5, 'submitted', %s)",
        (old, old),
    )
    out = reconcile_orphans(db, api, s, now=NOW)
    expected = Usage(input_tokens=9000, output_tokens=700, cache_write_tokens=8000)
    assert out.cost_usd == cost_usd(s, "claude-haiku-5-5", expected, batch=True) > Decimal(0)
    row = db.execute(
        "SELECT purpose, request_ref, batch FROM llm_usage WHERE purpose = 'council:orphan'"
    ).fetchone()
    assert row == ("council:orphan", "run9-verifier-r1-1-c1", True)


def _park_one(gw: BatchGateway, ref: str) -> tuple[threading.Thread, list[BaseException]]:
    """Send one batched call from a thread; returns the thread and what it raised."""
    raised: list[BaseException] = []

    def one() -> None:
        try:
            gw.send(call_params(1), batch=True, ref=ref)
        except BaseException as e:
            raised.append(e)

    t = threading.Thread(target=one, daemon=True)
    t.start()
    return t, raised


def _wait_for(cond: Callable[[], bool]) -> None:
    for _ in range(500):
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("timed out")


@pytest.mark.integration
def test_close_holds_batches_still_in_flight(db: Conn) -> None:
    """A batch still running when the gateway closes may yet bill. Its calls go back to
    the standard API, so their own holds are released; a hold for the batch keeps its
    estimate counting until reconcile settles it."""
    ref = "run1-deep_reasoner-r1-1"
    db.execute(
        "INSERT INTO llm_holds (ref, estimate_usd, expires_at) VALUES (%s, 0.42, %s)",
        (ref, NOW + timedelta(hours=25)),
    )
    api = StatelessAPI(echo, FakeBatches(hold=True))
    gw = gateway(api, settings(), db)
    t, raised = _park_one(gw, ref)
    _wait_for(lambda: len(api.batches.created) == 1 and bool(gw._inflight))
    gw.close()
    t.join(5)
    assert len(raised) == 1 and isinstance(raised[0], ResendStandard)
    held = db.execute(
        "SELECT ref, estimate_usd, batch_id FROM llm_holds WHERE ref LIKE 'batch:%%'"
    ).fetchall()
    assert held == [("batch:msgbatch_0001", Decimal("0.420000"), "msgbatch_0001")]
    status = db.execute("SELECT status FROM council_batches WHERE id = 'msgbatch_0001'")
    assert status.fetchone() == ("submitted",)  # left for reconcile_orphans


@pytest.mark.integration
def test_giving_up_on_an_unrecorded_batch_still_holds_and_records_it(db: Conn) -> None:
    """If a batch's bookkeeping failed at submit, giving up on it writes its
    council_batches row from its calls' holds, and holds that estimate, so reconcile can
    still find and settle it."""
    ref = "run1-news_catalyst-r1-1"
    db.execute(
        "INSERT INTO llm_holds (ref, estimate_usd, expires_at) VALUES (%s, 0.25, %s)",
        (ref, NOW + timedelta(hours=25)),
    )
    api = StatelessAPI(echo, FakeBatches(hold=True))
    gw = BatchGateway(api, settings(), deadline=NOW + timedelta(hours=6), conn=db, now=lambda: NOW)
    gw._record_submitted = lambda b: None  # type: ignore[method-assign]  # its insert failed
    gw.start()
    t, raised = _park_one(gw, ref)
    _wait_for(lambda: bool(gw._inflight))
    assert db.execute("SELECT count(*) FROM council_batches").fetchone() == (0,)
    gw._give_up(gw._inflight["msgbatch_0001"], "test")
    t.join(5)
    gw.close()
    assert len(raised) == 1 and isinstance(raised[0], ResendStandard)
    row = db.execute(
        "SELECT status, estimate_usd FROM council_batches WHERE id = 'msgbatch_0001'"
    ).fetchone()
    assert row == ("submitted", Decimal("0.250000"))
    held = db.execute("SELECT estimate_usd FROM llm_holds WHERE batch_id = 'msgbatch_0001'")
    assert held.fetchall() == [(Decimal("0.250000"),)]
