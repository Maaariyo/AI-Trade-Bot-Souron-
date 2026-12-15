"""The dashboard's panels (SPEC section 8). Read only; alerts are served by /alerts."""

from dataclasses import asdict
from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from services.config import Settings, get_settings
from services.council.schemas import DISCLAIMER
from services.dashboard import BROAD, index_panels, sector_codes, todays_verdicts, watchlist_changes
from services.db import connect

router = APIRouter()
SettingsDep = Annotated[Settings, Depends(get_settings)]


class DashboardOut(BaseModel):
    indices: list[dict[str, Any]]
    sectors: list[dict[str, Any]]
    verdicts_as_of: date | None
    verdicts: list[dict[str, Any]]
    watchlist: list[dict[str, Any]]
    disclaimer: str = DISCLAIMER


@router.get("/dashboard")
def dashboard(settings: SettingsDep) -> DashboardOut:
    with connect() as conn:
        broad = index_panels(conn, BROAD)
        sectors = index_panels(conn, sector_codes(settings.kite.index_codes))
        as_of, verdicts = todays_verdicts(conn)
        watch = watchlist_changes(conn)
    # Sectors by today's move, best first; indices with no prices at the end.
    sectors.sort(key=lambda p: (p.change_1d is None, -(p.change_1d or 0.0), p.code))
    return DashboardOut(
        indices=[asdict(p) for p in broad],
        sectors=[asdict(p) for p in sectors],
        verdicts_as_of=as_of,
        verdicts=verdicts,
        watchlist=watch,
    )
