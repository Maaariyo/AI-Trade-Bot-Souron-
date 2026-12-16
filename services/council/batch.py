"""The nightly batch gateway: many concurrent council runs, one stream of Message Batches.

Each council run keeps its own agent loop (agent.py) on its own thread. When a run makes
a call in batch mode, `send` parks it here and blocks. A background thread submits what
has gathered as one Message Batch once no new call has arrived for `gather_s` seconds
(or the oldest has waited `max_gather_s`), polls every `poll_s`, and hands each result
back to the thread that asked. A run's next turn (a calc result, a paused turn, a retry,
the next round) is just another call that joins the next batch. Batches cost half the
standard token price; searches cost the same.

Deadline (SPEC Phase 6): calls not back by 06:00 IST finish on the standard API. At the
deadline, calls not yet submitted are handed back at once, and batches in flight are
cancelled. Results that finished before the cancel are used; the rest are handed back.
A handed-back call raises ResendStandard, and the agent sends it again on the standard
API after a fresh budget check at standard prices. After the deadline every new call goes
straight to the standard API.

Errors. An `invalid_request_error` result is the API refusing the request itself, as a
400 would on the standard API (BatchRequestError). Expired results and server errors are
handed back for the standard API. Two failures make the gateway give up on a batch: its
results can't be read `RESULT_TRIES` polls in a row, or the batch API can't be reached
for `UNREACHABLE_AFTER` past the deadline. Its undelivered calls are handed back, and
because the batch may still have billed for them, a batch-level hold for its full
estimate keeps counting against the caps (a handed-back call releases its own hold when
it is resent). The batch stays 'submitted' and drops out of polling, so
`reconcile_orphans` settles it later.

Bookkeeping. Each batch has a council_batches row; the holds of its calls are tagged
with its id. `owner_seen_at` is refreshed on every poll. `reconcile_orphans` settles
batches nobody is polling (a crash, or a batch the gateway gave up on): it cancels them,
records in llm_usage what they billed for results no call received, and releases their
holds.
"""

import json
import logging
import re
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import Future
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol

import psycopg
from psycopg.rows import TupleRow
from psycopg.types.json import Jsonb

from services.config import NightlyConfig, Settings
from services.council.agent import usage_of
from services.council.transport import (
    BATCH_HOLD,
    STANDARD_HOLD,
    BatchRequestError,
    ResendStandard,
    Served,
)
from services.llm.costs import record_usage

log = logging.getLogger(__name__)

ORPHAN_AFTER = timedelta(minutes=15)
RESULT_TRIES = 5
UNREACHABLE_AFTER = timedelta(minutes=30)
DEADLINE_POLL_S = 10.0
TICK_S = 0.2


class BatchesAPI(Protocol):
    """`anthropic.Anthropic().beta.messages.batches`, or a fake in tests."""

    def create(self, **kwargs: Any) -> Any: ...

    def retrieve(self, batch_id: str) -> Any: ...

    def cancel(self, batch_id: str) -> Any: ...

    def results(self, batch_id: str) -> Iterable[Any]: ...


class MessagesWithBatches(Protocol):
    """`anthropic.Anthropic().beta.messages`: `create` plus `batches`."""

    @property
    def batches(self) -> BatchesAPI: ...

    def create(self, **kwargs: Any) -> Any: ...


def _jsonable(x: Any) -> Any:
    if hasattr(x, "model_dump"):
        return x.model_dump(mode="json", exclude_none=True)
    if isinstance(x, dict):
        return {k: _jsonable(v) for k, v in x.items()}
    if isinstance(x, list | tuple):
        return [_jsonable(v) for v in x]
    return x


def custom_id_for(ref: str, n: int) -> str:
    """1-64 characters of [A-Za-z0-9_-]: the call's audit ref plus a counter."""
    return f"{re.sub(r'[^A-Za-z0-9_-]', '-', ref)[:50]}-c{n}"


def ref_of(custom_id: str) -> str:
    return custom_id.rsplit("-c", 1)[0]


@dataclass
class _Req:
    custom_id: str
    ref: str
    params: dict[str, Any]
    betas: tuple[str, ...]
    size: int
    enqueued: float
    future: "Future[Served]" = field(default_factory=Future)


@dataclass
class _Batch:
    id: str
    reqs: dict[str, _Req]
    submitted: datetime
    canceling: bool = False
    result_failures: int = 0


@dataclass
class GatewayStats:
    batches: int = 0
    requests: int = 0
    succeeded: int = 0
    handed_back: int = 0
    errored: int = 0
    deadline_hit: bool = False


class BatchGateway:
    """A Transport (transport.py) for the nightly run. Call `start()` first, `close()` last.

    `conn` is a dedicated autocommit connection used only by the gateway's own thread.
    """

    def __init__(
        self,
        api: MessagesWithBatches,
        settings: Settings,
        *,
        deadline: datetime,
        conn: psycopg.Connection[TupleRow] | None = None,
        nightly_id: int | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.api = api
        self.settings = settings
        self.cfg: NightlyConfig = settings.nightly
        self.deadline = deadline
        self.conn = conn
        self.nightly_id = nightly_id
        self.now = now
        self.clock = clock
        self.stats = GatewayStats()
        self._pending: list[_Req] = []
        self._inflight: dict[str, _Batch] = {}
        self._last_arrival = 0.0
        self._last_poll = 0.0
        self._counter = 0
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # --- Transport -----------------------------------------------------------------------

    def accepts_batch(self) -> bool:
        return self.now() < self.deadline

    def hold_ttl(self, batch: bool) -> timedelta:
        return BATCH_HOLD if batch else STANDARD_HOLD

    def send(self, params: dict[str, Any], *, batch: bool, ref: str) -> Served:
        if not batch:
            return Served(self.api.create(**params), batch=False)
        if not self.accepts_batch():
            raise ResendStandard("the 06:00 IST batch deadline has passed")
        body = _jsonable(params)
        if "fallbacks" in body:
            raise ValueError("a batch request can't carry fallbacks")
        betas = tuple(body.pop("betas", ()) or ())
        with self._lock:
            self._counter += 1
            req = _Req(
                custom_id=custom_id_for(ref, self._counter),
                ref=ref,
                params=body,
                betas=betas,
                size=len(json.dumps(body, ensure_ascii=False)),
                enqueued=self.clock(),
            )
            self._pending.append(req)
            self._last_arrival = req.enqueued
        self._wake.set()
        return req.future.result()

    # --- Lifecycle -----------------------------------------------------------------------

    def start(self) -> "BatchGateway":
        self._thread = threading.Thread(target=self._loop, name="batch-gateway", daemon=True)
        self._thread.start()
        return self

    def close(self) -> None:
        """Stop the loop. Calls still waiting are handed back for the standard API."""
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=30)
        with self._lock:
            waiting, self._pending = self._pending, []
        # Batches still in flight may yet bill: hold their estimates (as when giving up)
        # before their calls are handed back and release their own holds.
        for b in list(self._inflight.values()):
            self._hold_batch(b)
            waiting += list(b.reqs.values())
        self._inflight.clear()
        for r in waiting:
            self._hand_back(r, "the batch gateway closed")

    def __enter__(self) -> "BatchGateway":
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.close()

    # --- The loop ------------------------------------------------------------------------

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # never let the loop die with calls waiting on it
                log.exception("batch gateway tick failed")
            self._wake.wait(TICK_S)
            self._wake.clear()

    def tick(self) -> None:
        """One pass: hand back or submit what is waiting, then poll if it is time."""
        past_deadline = not self.accepts_batch()
        if past_deadline:
            self.stats.deadline_hit = self.stats.deadline_hit or bool(
                self._pending or self._inflight
            )
            with self._lock:
                late, self._pending = self._pending, []
            for r in late:
                self._hand_back(r, "the 06:00 IST deadline passed before it was submitted")
            for b in list(self._inflight.values()):
                if not b.canceling:
                    self._cancel(b)
        else:
            ready = self._take_ready()
            if ready:
                self._submit(ready)
        interval = DEADLINE_POLL_S if past_deadline else self.cfg.poll_s
        if self._inflight and self.clock() - self._last_poll >= interval:
            self._last_poll = self.clock()
            self._poll()

    def _take_ready(self) -> list[_Req]:
        with self._lock:
            if not self._pending:
                return []
            now = self.clock()
            quiet = now - self._last_arrival >= self.cfg.gather_s
            old = now - self._pending[0].enqueued >= self.cfg.max_gather_s
            full = len(self._pending) >= self.cfg.max_batch_requests
            if not (quiet or old or full):
                return []
            ready, self._pending = self._pending, []
            return ready

    def _chunks(self, reqs: list[_Req]) -> list[tuple[tuple[str, ...], list[_Req]]]:
        """Group by beta headers (they apply to a whole batch), then split by size."""
        groups: dict[tuple[str, ...], list[_Req]] = {}
        for r in reqs:
            groups.setdefault(r.betas, []).append(r)
        out: list[tuple[tuple[str, ...], list[_Req]]] = []
        for betas, group in groups.items():
            chunk: list[_Req] = []
            size = 0
            for r in group:
                if chunk and (
                    len(chunk) >= self.cfg.max_batch_requests
                    or size + r.size > self.cfg.max_batch_bytes
                ):
                    out.append((betas, chunk))
                    chunk, size = [], 0
                chunk.append(r)
                size += r.size
            if chunk:
                out.append((betas, chunk))
        return out

    def _submit(self, reqs: list[_Req]) -> None:
        for betas, chunk in self._chunks(reqs):
            kwargs: dict[str, Any] = {
                "requests": [{"custom_id": r.custom_id, "params": r.params} for r in chunk]
            }
            if betas:
                kwargs["betas"] = list(betas)
            try:
                created = self.api.batches.create(**kwargs)
            except Exception as exc:
                log.warning("batch submit failed: %s", exc)
                for r in chunk:
                    self._hand_back(r, f"the batch submit failed: {type(exc).__name__}")
                continue
            batch = _Batch(created.id, {r.custom_id: r for r in chunk}, self.now())
            self._inflight[batch.id] = batch
            self.stats.batches += 1
            self.stats.requests += len(chunk)
            self._record_submitted(batch)
            log.info("submitted batch %s with %d calls", batch.id, len(chunk))

    def _cancel(self, b: _Batch) -> None:
        b.canceling = True
        try:
            self.api.batches.cancel(b.id)
        except Exception as exc:  # it may have ended already; the poll will tell
            log.warning("cancel of batch %s failed: %s", b.id, exc)
        self._db(
            "UPDATE council_batches SET status = 'canceling' "
            "WHERE id = %s AND status = 'submitted'",
            (b.id,),
        )

    def _poll(self) -> None:
        if self._inflight:
            self._db(
                "UPDATE council_batches SET owner_seen_at = %s WHERE id = ANY(%s)",
                (self.now(), list(self._inflight)),
            )
        for b in list(self._inflight.values()):
            try:
                status = self.api.batches.retrieve(b.id)
            except Exception as exc:
                log.warning("retrieve of batch %s failed: %s", b.id, exc)
                if self.now() - max(b.submitted, self.deadline) > UNREACHABLE_AFTER:
                    self._abandon(b)
                continue
            if status.processing_status != "ended":
                continue
            self._collect(b, getattr(status, "request_counts", None))

    def _collect(self, b: _Batch, counts: Any) -> None:
        seen: set[str] = set()
        try:
            for item in self.api.batches.results(b.id):
                r = b.reqs.get(item.custom_id)
                if r is None:
                    continue
                seen.add(item.custom_id)
                self._deliver(b, r, item.result)
        except Exception as exc:
            b.result_failures += 1
            log.warning(
                "results of batch %s failed (%d of %d): %s",
                b.id,
                b.result_failures,
                RESULT_TRIES,
                exc,
            )
            if (
                b.result_failures < RESULT_TRIES
                and self.now() - max(b.submitted, self.deadline) <= UNREACHABLE_AFTER
            ):
                return  # try again next poll; already-delivered futures are skipped
            self._give_up(b, f"its results could not be read: {exc}")
            return
        for cid, r in b.reqs.items():
            if cid not in seen and not r.future.done():
                self._hand_back(r, "the batch returned no result for it")
        del self._inflight[b.id]
        self._db(
            "UPDATE council_batches SET status = 'collected', ended_at = %s, counts = %s "
            "WHERE id = %s",
            (self.now(), Jsonb(_jsonable(counts) if counts is not None else None), b.id),
        )

    def _deliver(self, b: _Batch, r: _Req, result: Any) -> None:
        if r.future.done():
            return
        kind = getattr(result, "type", None)
        if kind == "succeeded":
            self.stats.succeeded += 1
            r.future.set_result(Served(result.message, True, b.id, r.custom_id))
        elif kind == "errored":
            err = getattr(getattr(result, "error", None), "error", None)
            etype = str(getattr(err, "type", "error"))
            message = str(getattr(err, "message", "batch request failed"))
            if etype == "invalid_request_error":
                self.stats.errored += 1
                r.future.set_exception(
                    BatchRequestError(
                        f"{etype}: {message}", invalid=True, batch_id=b.id, custom_id=r.custom_id
                    )
                )
            else:
                self._hand_back(r, f"the batch returned {etype}", b.id)
        elif kind == "canceled":
            self._hand_back(r, "its batch was cancelled at the 06:00 IST deadline", b.id)
        else:
            self._hand_back(r, f"its batch result was {kind}", b.id)

    def _abandon(self, b: _Batch) -> None:
        self._give_up(b, "the batch API was unreachable after the deadline")

    def _give_up(self, b: _Batch, reason: str) -> None:
        """Hand back what the batch hasn't delivered and stop polling it. It may still
        have billed, so hold its full estimate until `reconcile_orphans` settles it."""
        log.error("giving up on batch %s (%s); its calls go to the standard API", b.id, reason)
        self._hold_batch(b)
        for r in b.reqs.values():
            self._hand_back(r, reason, b.id)
        del self._inflight[b.id]

    def _hold_batch(self, b: _Batch) -> None:
        """Hold a batch's full estimate under its id until `reconcile_orphans` records
        what it billed and releases the hold. Called before its calls are handed back,
        while their own holds still exist. If the batch's council_batches row is missing
        (its bookkeeping failed at submit), the row is written now from those holds, so
        reconcile can find it."""
        if self.conn is None:
            return
        try:
            row = self.conn.execute(
                "SELECT estimate_usd FROM council_batches WHERE id = %s", (b.id,)
            ).fetchone()
            if row is None:
                refs = [r.ref for r in b.reqs.values()]
                est = self.conn.execute(
                    "SELECT coalesce(sum(estimate_usd), 0) FROM llm_holds "
                    "WHERE ref = ANY(%s) OR batch_id = %s",
                    (refs, b.id),
                ).fetchone()
                estimate = est[0] if est else 0
                self.conn.execute(
                    "INSERT INTO council_batches (id, nightly_id, submitted_at, requests, "
                    "estimate_usd, status, owner_seen_at) "
                    "VALUES (%s, %s, %s, %s, %s, 'submitted', %s) ON CONFLICT (id) DO NOTHING",
                    (b.id, self.nightly_id, b.submitted, len(b.reqs), estimate, b.submitted),
                )
            else:
                estimate = row[0]
            self.conn.execute(
                "INSERT INTO llm_holds (ref, estimate_usd, batch_id, expires_at) "
                "VALUES (%s, %s, %s, %s)",
                (f"batch:{b.id}", estimate, b.id, self.now() + BATCH_HOLD),
            )
        except psycopg.Error:
            log.exception("could not hold batch %s; its spend counts only once reconciled", b.id)

    def _hand_back(self, r: _Req, reason: str, batch_id: str | None = None) -> None:
        if not r.future.done():
            self.stats.handed_back += 1
            r.future.set_exception(ResendStandard(reason, batch_id, r.custom_id))

    # --- Bookkeeping ---------------------------------------------------------------------

    def _record_submitted(self, b: _Batch) -> None:
        """Tag the calls' holds with the batch and add its council_batches row. A failure
        here is logged, never raised: the batch is already submitted and its calls must
        still be collected, and the rest of this submit must still go out."""
        if self.conn is None:
            return
        refs = [r.ref for r in b.reqs.values()]
        try:
            row = self.conn.execute(
                "WITH tagged AS (UPDATE llm_holds SET batch_id = %s WHERE ref = ANY(%s) "
                "RETURNING estimate_usd) SELECT coalesce(sum(estimate_usd), 0) FROM tagged",
                (b.id, refs),
            ).fetchone()
            self.conn.execute(
                "INSERT INTO council_batches (id, nightly_id, submitted_at, requests, "
                "estimate_usd, status, owner_seen_at) "
                "VALUES (%s, %s, %s, %s, %s, 'submitted', %s)",
                (
                    b.id,
                    self.nightly_id,
                    b.submitted,
                    len(b.reqs),
                    row[0] if row else 0,
                    b.submitted,
                ),
            )
        except psycopg.Error:
            log.exception("bookkeeping for batch %s failed; it is still collected", b.id)

    def _db(self, query: str, params: tuple[Any, ...]) -> None:
        if self.conn is None:
            return
        try:
            self.conn.execute(query, params)
        except psycopg.Error:
            log.exception("batch bookkeeping failed")


@dataclass
class Reconciled:
    canceled: list[str] = field(default_factory=list)
    settled: list[str] = field(default_factory=list)
    cost_usd: Decimal = Decimal(0)


def reconcile_orphans(
    conn: psycopg.Connection[TupleRow],
    api: MessagesWithBatches,
    settings: Settings,
    *,
    now: datetime,
) -> Reconciled:
    """Settle batches nobody is polling (the process stopped, or the gateway gave up on
    them): cancel the ones still running; for the ones that ended, record what they billed
    for results no call received, and release their holds. Those results are not used;
    only the spend is recovered."""
    out = Reconciled()
    rows = conn.execute(
        "SELECT id, status FROM council_batches WHERE status IN ('submitted', 'canceling') "
        "AND owner_seen_at < %s ORDER BY submitted_at",
        (now - ORPHAN_AFTER,),
    ).fetchall()
    for batch_id, status in rows:
        try:
            info = api.batches.retrieve(batch_id)
            if info.processing_status != "ended":
                if status == "submitted":
                    api.batches.cancel(batch_id)
                    conn.execute(
                        "UPDATE council_batches SET status = 'canceling' WHERE id = %s",
                        (batch_id,),
                    )
                    out.canceled.append(batch_id)
                continue
            billed = Decimal(0)
            delivered = {
                r[0]
                for r in conn.execute(
                    "SELECT batch_custom_id FROM council_calls "
                    "WHERE batch_id = %s AND response IS NOT NULL",
                    (batch_id,),
                ).fetchall()
            }
            for item in api.batches.results(batch_id):
                result = item.result
                if getattr(result, "type", None) != "succeeded" or item.custom_id in delivered:
                    continue
                msg = result.message
                billed += record_usage(
                    conn,
                    settings,
                    purpose="council:orphan",
                    request_ref=item.custom_id,
                    model_requested=str(msg.model),
                    model_served=str(msg.model),
                    usage=usage_of(msg),
                    batch=True,
                    at=now,
                )
        except Exception as exc:
            log.warning("reconcile of batch %s failed: %s", batch_id, exc)
            continue
        with conn.transaction():
            conn.execute("DELETE FROM llm_holds WHERE batch_id = %s", (batch_id,))
            conn.execute(
                "UPDATE council_batches SET status = 'orphaned', ended_at = %s WHERE id = %s",
                (now, batch_id),
            )
        out.settled.append(batch_id)
        out.cost_usd += billed
    return out
