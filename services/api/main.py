"""FastAPI application. Routers arrive per phase. The API has no login: compose binds it
to 127.0.0.1, and it must stay off any public interface."""

import contextlib
from datetime import datetime
from typing import Literal

import psycopg
from fastapi import FastAPI
from pydantic import BaseModel
from starlette.middleware.trustedhost import TrustedHostMiddleware

from services.api.audit import router as audit_router
from services.api.council import router as council_router
from services.api.dashboard import router as dashboard_router
from services.api.guidance import router as guidance_router
from services.api.kite import router as kite_router
from services.api.runs import router as runs_router
from services.api.scores import router as scores_router
from services.api.settings import router as settings_router
from services.api.track_record import router as track_record_router
from services.api.watchlist import router as watchlist_router
from services.config import get_settings
from services.db import connect
from services.llm.costs import effective_caps

app = FastAPI(title="NiveshCouncil API", version="0.1.0")
# The API has no login and listens on 127.0.0.1 only. The Host check stops a web page you
# visit from reaching it through DNS rebinding (its own domain re-pointed at 127.0.0.1).
app.add_middleware(TrustedHostMiddleware, allowed_hosts=get_settings().api_allowed_hosts)
app.include_router(kite_router)
app.include_router(guidance_router)
app.include_router(scores_router)
app.include_router(council_router)
app.include_router(runs_router)
app.include_router(audit_router)
app.include_router(settings_router)
app.include_router(watchlist_router)
app.include_router(track_record_router)
app.include_router(dashboard_router)


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    db: Literal["ok", "unavailable"]
    worker_last_heartbeat: datetime | None
    mode: Literal["personal", "publish"]
    kill_switch: bool


@app.get("/health")
def health() -> HealthResponse:
    settings = get_settings()
    db: Literal["ok", "unavailable"] = "ok"
    heartbeat: datetime | None = None
    kill_switch = settings.kill_switch
    try:
        with connect(connect_timeout=2) as conn:
            row = conn.execute(
                "SELECT max(started_at) FROM job_runs "
                "WHERE job_name = 'heartbeat' AND status = 'succeeded'"
            ).fetchone()
            heartbeat = row[0] if row else None
            with contextlib.suppress(psycopg.errors.UndefinedTable):  # pre-Phase 6 schema
                kill_switch = effective_caps(conn, settings).kill_switch
    except psycopg.Error:
        db = "unavailable"
    return HealthResponse(
        status="ok" if db == "ok" else "degraded",
        db=db,
        worker_last_heartbeat=heartbeat,
        mode=settings.mode,
        kill_switch=kill_switch,
    )
