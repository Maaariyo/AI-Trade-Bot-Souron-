"""Settings for /settings (Phase 6): which keys are configured (never the keys), Connect
Kite, schedules, budget caps, the kill switch and the mode.

The .env values are the ceiling. From here the owner can lower a cap (never raise it past
.env), turn the kill switch on, or off again unless .env has it on, and pause the nightly
run. Every change is logged to settings_events, which is append-only.
"""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

import psycopg
from fastapi import APIRouter, Depends, HTTPException
from psycopg.rows import TupleRow
from pydantic import BaseModel, Field

from services.config import Settings, get_settings
from services.db import connect
from services.ingest.kite_auth import session_status
from services.llm.costs import effective_caps, spend
from services.worker import nightly
from services.worker.prices_job import SCHEDULE_HOURS_MINUTES

router = APIRouter(prefix="/settings")
Conn = psycopg.Connection[TupleRow]


def utcnow() -> datetime:
    return datetime.now(UTC)


Now = Annotated[datetime, Depends(utcnow)]
SettingsDep = Annotated[Settings, Depends(get_settings)]


class Keys(BaseModel):
    anthropic: bool
    upstox: bool
    kite: bool


class KillSwitch(BaseModel):
    on: bool
    env: bool
    settings: bool


CENTS = Decimal("0.01")


class CapSet(BaseModel):
    per_run_usd: Decimal | None
    per_day_usd: Decimal | None
    per_month_usd: Decimal | None

    @classmethod
    def of(cls, run: object, day: object, month: object) -> "CapSet":
        def usd(v: object) -> Decimal | None:
            return None if v is None else Decimal(str(v)).quantize(CENTS)

        return cls(per_run_usd=usd(run), per_day_usd=usd(day), per_month_usd=usd(month))


class Caps(BaseModel):
    env: CapSet
    override: CapSet
    effective: CapSet


class SpendOut(BaseModel):
    today_usd: Decimal
    month_usd: Decimal
    reserved_usd: Decimal


class NightlyOut(BaseModel):
    enabled: bool
    run_at: str
    deadline: str
    top_n: int
    max_stocks: int
    per_stock_usd: Decimal
    measured: bool
    room_usd: Decimal
    capacity: int


class Schedule(BaseModel):
    job: str
    when: str


class KiteOut(BaseModel):
    price_source: Literal["upstox", "kite"]
    connected: bool
    expires_at: datetime | None
    login_path: str


class Event(BaseModel):
    at: datetime
    field: str
    old: str | None
    new: str | None
    reason: str | None


class SettingsOut(BaseModel):
    mode: Literal["personal", "publish"]
    keys: Keys
    kill_switch: KillSwitch
    caps: Caps
    spend: SpendOut
    nightly: NightlyOut
    schedules: list[Schedule]
    kite: KiteOut
    events: list[Event]


Usd = Annotated[Decimal, Field(gt=0, max_digits=10, decimal_places=2)]
Reason = Annotated[str | None, Field(max_length=200)]


class KillSwitchIn(BaseModel):
    on: bool
    reason: Reason = None


class CapsIn(BaseModel):
    """A cap of null clears the override, so the .env cap applies."""

    per_run_usd: Usd | None = None
    per_day_usd: Usd | None = None
    per_month_usd: Usd | None = None
    reason: Reason = None


class NightlyIn(BaseModel):
    enabled: bool
    reason: Reason = None


def _set(secret: Any) -> bool:
    return secret is not None and bool(secret.get_secret_value().strip())


def _hhmm(t: Any) -> str:
    return f"{t.hour:02d}:{t.minute:02d}"


def schedules(settings: Settings) -> list[Schedule]:
    first, last = SCHEDULE_HOURS_MINUTES[0], SCHEDULE_HOURS_MINUTES[-1]
    cfg = settings.nightly
    return [
        Schedule(
            job="prices",
            when=f"Mon-Fri {first[0]:02d}:{first[1]:02d} IST, retried hourly until "
            f"{last[0]:02d}:{last[1]:02d}",
        ),
        Schedule(
            job="nightly",
            when=f"Mon-Fri {_hhmm(cfg.run_at)} IST; batches not back by "
            f"{_hhmm(cfg.deadline)} IST finish on the standard API",
        ),
        Schedule(job="queue", when="every minute, on the standard API"),
        Schedule(job="fundamentals", when="Saturday 07:30 IST"),
    ]


def _overrides(conn: Conn, *, lock: bool = False) -> tuple[Any, ...]:
    row = conn.execute(
        "SELECT kill_switch, per_run_usd, per_day_usd, per_month_usd, nightly_enabled "
        "FROM app_settings" + (" FOR UPDATE" if lock else "")
    ).fetchone()
    assert row is not None, "app_settings has no row; run the migrations"
    return tuple(row)


def load(conn: Conn, settings: Settings, *, now: datetime) -> SettingsOut:
    caps = effective_caps(conn, settings)
    db_kill, run_o, day_o, month_o, enabled = _overrides(conn)
    s = spend(conn, now=now)
    room = nightly.admit(conn, settings, [], now=now)
    capacity = int(room.room_usd // room.per_stock_usd) if room.per_stock_usd > 0 else 0
    kite = session_status(conn, now=now)
    env = settings.budget
    events = conn.execute(
        "SELECT at, field, old, new, reason FROM settings_events ORDER BY id DESC LIMIT 20"
    ).fetchall()
    return SettingsOut(
        mode=settings.mode,
        keys=Keys(
            anthropic=_set(settings.anthropic_api_key),
            upstox=_set(settings.upstox_analytics_token),
            kite=_set(settings.kite_api_key) and _set(settings.kite_api_secret),
        ),
        kill_switch=KillSwitch(on=caps.kill_switch, env=caps.env_kill_switch, settings=db_kill),
        caps=Caps(
            env=CapSet.of(env.per_run_usd, env.per_day_usd, env.per_month_usd),
            override=CapSet.of(run_o, day_o, month_o),
            effective=CapSet.of(caps.per_run_usd, caps.per_day_usd, caps.per_month_usd),
        ),
        spend=SpendOut(today_usd=s.today_usd, month_usd=s.month_usd, reserved_usd=s.reserved_usd),
        nightly=NightlyOut(
            enabled=enabled,
            run_at=_hhmm(settings.nightly.run_at),
            deadline=_hhmm(settings.nightly.deadline),
            top_n=settings.nightly.top_n,
            max_stocks=settings.nightly.max_stocks,
            per_stock_usd=room.per_stock_usd,
            measured=room.measured,
            room_usd=room.room_usd,
            capacity=capacity,
        ),
        schedules=schedules(settings),
        kite=KiteOut(
            price_source=settings.price_source,
            connected=kite.connected,
            expires_at=kite.expires_at,
            login_path="/kite/login",
        ),
        events=[Event(at=e[0], field=e[1], old=e[2], new=e[3], reason=e[4]) for e in events],
    )


def _log(conn: Conn, field: str, old: object, new: object, reason: str | None) -> None:
    def text(v: object) -> str | None:
        if isinstance(v, bool):
            return "on" if v else "off"
        return None if v is None else str(v)

    if text(old) != text(new):
        conn.execute(
            "INSERT INTO settings_events (field, old, new, reason) VALUES (%s, %s, %s, %s)",
            (field, text(old), text(new), reason),
        )


def _update(conn: Conn, changes: dict[str, object]) -> None:
    sets = ", ".join(f"{k} = %({k})s" for k in changes)
    conn.execute(f"UPDATE app_settings SET {sets}, updated_at = now()", changes)


@router.get("")
def get(settings: SettingsDep, now: Now) -> SettingsOut:
    with connect() as conn:
        return load(conn, settings, now=now)


@router.put("/kill-switch")
def kill_switch(body: KillSwitchIn, settings: SettingsDep, now: Now) -> SettingsOut:
    """On: no new LLM call starts, and runs in progress abort at their next call. Calls
    already sent, including submitted batches, still finish and are billed."""
    if not body.on and settings.kill_switch:
        raise HTTPException(
            status_code=409,
            detail="The kill switch is on in .env (KILL_SWITCH=true). Change it there and "
            "restart the api and worker to turn it off.",
        )
    with connect() as conn:
        old = _overrides(conn, lock=True)[0]
        _update(conn, {"kill_switch": body.on})
        _log(conn, "kill_switch", old, body.on, body.reason)
        conn.commit()
        return load(conn, settings, now=now)


@router.put("/caps")
def caps(body: CapsIn, settings: SettingsDep, now: Now) -> SettingsOut:
    env = settings.budget
    ceilings = {
        "per_run_usd": env.per_run_usd,
        "per_day_usd": env.per_day_usd,
        "per_month_usd": env.per_month_usd,
    }
    new = {k: getattr(body, k) for k in ceilings}
    over = [
        f"{k} ${Decimal(v).quantize(CENTS)} is above the .env cap of "
        f"${Decimal(str(ceilings[k])).quantize(CENTS)}"
        for k, v in new.items()
        if v is not None and v > Decimal(str(ceilings[k]))
    ]
    if over:
        raise HTTPException(
            status_code=422,
            detail="Settings can only lower a cap: " + "; ".join(over) + ". Raise it in .env.",
        )
    with connect() as conn:
        _, run_o, day_o, month_o, _ = _overrides(conn, lock=True)
        old = {"per_run_usd": run_o, "per_day_usd": day_o, "per_month_usd": month_o}
        _update(conn, new)
        for k in ceilings:
            _log(conn, k, old[k], new[k], body.reason)
        conn.commit()
        return load(conn, settings, now=now)


@router.put("/nightly")
def nightly_enabled(body: NightlyIn, settings: SettingsDep, now: Now) -> SettingsOut:
    with connect() as conn:
        old = _overrides(conn, lock=True)[4]
        _update(conn, {"nightly_enabled": body.enabled})
        _log(conn, "nightly_enabled", old, body.enabled, body.reason)
        conn.commit()
        return load(conn, settings, now=now)
