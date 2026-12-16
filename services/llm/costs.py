"""Token costs, the usage ledger, and the budget check (CLAUDE.md rule 7).

Call `check_budget` (or `reserve`) before every LLM request, with a worst-case estimate.
It refuses when the kill switch is on, or when today's or this month's
spend (IST calendar) plus the estimate would pass the caps.

Caps and the kill switch. The .env values are the ceiling. /settings can set lower caps
and turn the kill switch on (app_settings); the effective cap is the lower of the two and
the switch is on if either says so.

Holds. A call in flight is not billed yet, so its worst-case estimate is held in
llm_holds until it is. `reserve` checks the caps and writes the hold under one advisory
lock, so runs in other threads and processes see each other's in-flight spend: forty
parallel council runs can't each pass the daily cap on their own.
"""

import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import psycopg
from psycopg.rows import TupleRow

from services.config import Settings
from services.money import IST

log = logging.getLogger(__name__)

MILLION = Decimal(1_000_000)
BUDGET_LOCK = 7_301_7007  # serialises check-and-hold across sessions


class BudgetExceeded(RuntimeError):
    pass


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    web_search_requests: int = 0
    web_fetch_requests: int = 0
    thinking_tokens: int = 0  # part of output_tokens; reported for measurement, not billed twice
    cache_write_1h_tokens: int = 0  # part of cache_write_tokens, written with the 1-hour TTL

    @property
    def prompt_tokens(self) -> int:
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(*(getattr(self, f) + getattr(other, f) for f in self.__dataclass_fields__))


def cost_usd(settings: Settings, model: str, usage: Usage, *, batch: bool) -> Decimal:
    pricing = settings.pricing
    if model not in pricing.models:
        raise KeyError(f"no price configured for {model}; add it to PricingConfig")
    p = pricing.models[model]
    long_ctx = (
        p.long_context_threshold is not None and usage.prompt_tokens > p.long_context_threshold
    )
    in_rate = Decimal(str(p.long_input if long_ctx and p.long_input else p.input))
    out_rate = Decimal(str(p.long_output if long_ctx and p.long_output else p.output))
    write_1h = min(usage.cache_write_1h_tokens, usage.cache_write_tokens)
    write_5m = usage.cache_write_tokens - write_1h
    total = (
        Decimal(usage.input_tokens) * in_rate
        + Decimal(write_5m) * in_rate * Decimal(str(pricing.cache_write_multiplier))
        + Decimal(write_1h) * in_rate * Decimal(str(pricing.cache_write_1h_multiplier))
        + Decimal(usage.cache_read_tokens) * Decimal(str(p.cache_read))
        + Decimal(usage.output_tokens) * out_rate
    ) / MILLION
    if batch:
        total *= Decimal(str(pricing.batch_discount))
    total += Decimal(usage.web_search_requests) * Decimal(str(pricing.web_search_usd))
    return total.quantize(Decimal("0.000001"))


def _ist_start(day: date) -> datetime:
    return datetime.combine(day, time(0, 0), tzinfo=IST)


def spend_since(conn: psycopg.Connection[TupleRow], since: datetime) -> Decimal:
    row = conn.execute(
        "SELECT coalesce(sum(cost_usd), 0) FROM llm_usage WHERE at >= %s", (since,)
    ).fetchone()
    return Decimal(row[0]) if row else Decimal(0)


def reserved_usd(conn: psycopg.Connection[TupleRow], *, now: datetime | None = None) -> Decimal:
    """Worst-case cost of work submitted but not billed: guidance batches not yet
    collected, plus the holds of LLM calls in flight that have not expired."""
    row = conn.execute(
        "SELECT (SELECT coalesce(sum(estimate_usd), 0) FROM extraction_runs "
        "        WHERE status = 'SUBMITTED') "
        "     + (SELECT coalesce(sum(estimate_usd), 0) FROM llm_holds "
        "        WHERE expires_at > coalesce(%s, now()))",
        (now,),
    ).fetchone()
    return Decimal(row[0]) if row else Decimal(0)


@dataclass(frozen=True)
class Caps:
    per_run_usd: Decimal
    per_day_usd: Decimal
    per_month_usd: Decimal
    kill_switch: bool
    env_kill_switch: bool
    db_kill_switch: bool


def effective_caps(conn: psycopg.Connection[TupleRow], settings: Settings) -> Caps:
    """The lower of each .env cap and its /settings override; the switch is on if either is."""
    env = settings.budget
    row = conn.execute(
        "SELECT kill_switch, per_run_usd, per_day_usd, per_month_usd FROM app_settings"
    ).fetchone()
    db_kill, run_o, day_o, month_o = row if row else (False, None, None, None)

    def lower(env_cap: float, override: Decimal | None) -> Decimal:
        cap = Decimal(str(env_cap))
        return min(cap, Decimal(override)) if override is not None else cap

    return Caps(
        per_run_usd=lower(env.per_run_usd, run_o),
        per_day_usd=lower(env.per_day_usd, day_o),
        per_month_usd=lower(env.per_month_usd, month_o),
        kill_switch=settings.kill_switch or bool(db_kill),
        env_kill_switch=settings.kill_switch,
        db_kill_switch=bool(db_kill),
    )


@dataclass(frozen=True)
class Spend:
    today_usd: Decimal
    month_usd: Decimal
    reserved_usd: Decimal


def spend(conn: psycopg.Connection[TupleRow], *, now: datetime) -> Spend:
    today = now.astimezone(IST).date()
    return Spend(
        today_usd=spend_since(conn, _ist_start(today)),
        month_usd=spend_since(conn, _ist_start(today.replace(day=1))),
        reserved_usd=reserved_usd(conn, now=now),
    )


def check_budget(
    conn: psycopg.Connection[TupleRow],
    settings: Settings,
    estimate_usd: Decimal,
    *,
    now: datetime,
    run_spent_usd: Decimal = Decimal(0),
) -> None:
    """Refuse a call that would take its run over the per-run cap (`run_spent_usd` is
    what the run has spent plus what it holds in flight), or pass the daily or monthly
    cap counting billed spend plus every hold and uncollected batch."""
    caps = effective_caps(conn, settings)
    if caps.kill_switch:
        where = ".env" if caps.env_kill_switch else "Settings"
        raise BudgetExceeded(f"kill switch is on ({where}); no LLM calls")
    if run_spent_usd + estimate_usd > caps.per_run_usd:
        raise BudgetExceeded(
            f"per-run cap ${caps.per_run_usd}: spent ${run_spent_usd:.4f}, "
            f"this call could add ${estimate_usd:.4f}"
        )
    s = spend(conn, now=now)
    day_spend = s.today_usd + s.reserved_usd
    month_spend = s.month_usd + s.reserved_usd
    if day_spend + estimate_usd > caps.per_day_usd:
        raise BudgetExceeded(
            f"daily cap ${caps.per_day_usd}: spent ${day_spend:.4f}, "
            f"this call could add ${estimate_usd:.4f}"
        )
    if month_spend + estimate_usd > caps.per_month_usd:
        raise BudgetExceeded(
            f"monthly cap ${caps.per_month_usd}: spent ${month_spend:.4f}, "
            f"this call could add ${estimate_usd:.4f}"
        )


@dataclass(frozen=True)
class Hold:
    id: int
    estimate_usd: Decimal


def reserve(
    conn: psycopg.Connection[TupleRow],
    settings: Settings,
    estimate_usd: Decimal,
    *,
    now: datetime,
    ref: str,
    ttl: timedelta,
    run_spent_usd: Decimal = Decimal(0),
) -> Hold:
    """Check the caps and hold the estimate, atomically across sessions. Raises
    BudgetExceeded. `conn` must be autocommit, so the hold is visible at once."""
    if not conn.autocommit:
        raise ValueError("reserve needs an autocommit connection")
    conn.execute("SELECT pg_advisory_lock(%s)", (BUDGET_LOCK,))
    try:
        check_budget(conn, settings, estimate_usd, now=now, run_spent_usd=run_spent_usd)
        row = conn.execute(
            "INSERT INTO llm_holds (ref, estimate_usd, created_at, expires_at) "
            "VALUES (%s, %s, %s, %s) RETURNING id",
            (ref, estimate_usd, now, now + ttl),
        ).fetchone()
    finally:
        conn.execute("SELECT pg_advisory_unlock(%s)", (BUDGET_LOCK,))
    assert row is not None
    return Hold(int(row[0]), estimate_usd)


def release(conn: psycopg.Connection[TupleRow], hold: Hold) -> None:
    conn.execute("DELETE FROM llm_holds WHERE id = %s", (hold.id,))


def priced_model(settings: Settings, *models: str | None) -> str:
    """The model to price a billed call by: the first candidate with a configured price,
    matching a dated snapshot ID ("claude-sonnet-5-5-20261201") to its base model; else
    the dearest configured model. Recording a billed call must never fail for want of a
    price, or its spend would vanish from the caps."""
    prices = settings.pricing.models
    for m in models:
        if not m:
            continue
        if m in prices:
            return m
        prefix = [base for base in prices if m.startswith(base + "-")]
        if prefix:
            return max(prefix, key=len)
    return max(prices, key=lambda k: (prices[k].output, prices[k].input))


def record_usage(
    conn: psycopg.Connection[TupleRow],
    settings: Settings,
    *,
    purpose: str,
    request_ref: str,
    model_requested: str,
    model_served: str | None,
    usage: Usage,
    batch: bool,
    at: datetime,
) -> Decimal:
    model = priced_model(settings, model_served, model_requested)
    if model != (model_served or model_requested):
        log.warning(
            "no price for %s (requested %s); priced as %s", model_served, model_requested, model
        )
    cost = cost_usd(settings, model, usage, batch=batch)
    conn.execute(
        """
        INSERT INTO llm_usage (at, purpose, request_ref, model_requested, model_served, batch,
            input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
            web_search_requests, web_fetch_requests, cost_usd)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            at,
            purpose,
            request_ref,
            model_requested,
            model_served,
            batch,
            usage.input_tokens,
            usage.output_tokens,
            usage.cache_read_tokens,
            usage.cache_write_tokens,
            usage.web_search_requests,
            usage.web_fetch_requests,
            cost,
        ),
    )
    return cost


def record_unconfirmed(
    conn: psycopg.Connection[TupleRow],
    *,
    purpose: str,
    request_ref: str,
    model_requested: str,
    cost: Decimal,
    batch: bool,
    at: datetime,
) -> None:
    """Book a call that may have been billed but returned no usage (a timeout or a lost
    connection) at its worst-case estimate, so the caps count it. The row has no tokens
    and its purpose ends in ":unconfirmed"; it is never revised (llm_usage is append-only),
    so the caps err on the side of spending less."""
    conn.execute(
        """
        INSERT INTO llm_usage (at, purpose, request_ref, model_requested, model_served, batch,
            cost_usd)
        VALUES (%s, %s, %s, %s, NULL, %s, %s)
        """,
        (at, f"{purpose}:unconfirmed", request_ref, model_requested, batch, cost),
    )
