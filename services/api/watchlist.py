"""The watchlist (Phase 6): every stock on it goes to the council each night, ahead of the
event-triggered stocks and the top of the screen."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from services.db import connect

router = APIRouter(prefix="/watchlist")


class WatchItem(BaseModel):
    isin: str
    name: str | None
    nse_symbol: str | None
    added_at: datetime
    note: str | None


class WatchIn(BaseModel):
    note: Annotated[str | None, Field(max_length=200)] = None


_SELECT = (
    "SELECT w.isin, s.name, s.nse_symbol, w.added_at, w.note "
    "FROM watchlist w JOIN securities s USING (isin)"
)


def _item(r: tuple[object, ...]) -> WatchItem:
    return WatchItem.model_validate(dict(zip(WatchItem.model_fields, r, strict=True)))


@router.get("")
def watchlist() -> list[WatchItem]:
    with connect() as conn:
        rows = conn.execute(_SELECT + " ORDER BY w.added_at, w.isin").fetchall()
    return [_item(r) for r in rows]


@router.put("/{isin}")
def add(isin: str, body: WatchIn | None = None) -> WatchItem:
    isin = isin.strip().upper()
    note = body.note if body else None
    with connect() as conn:
        if conn.execute("SELECT 1 FROM securities WHERE isin = %s", (isin,)).fetchone() is None:
            raise HTTPException(status_code=404, detail=f"Unknown ISIN {isin}.")
        conn.execute(
            "INSERT INTO watchlist (isin, note) VALUES (%s, %s) "
            "ON CONFLICT (isin) DO UPDATE SET note = coalesce(EXCLUDED.note, watchlist.note)",
            (isin, note),
        )
        row = conn.execute(_SELECT + " WHERE w.isin = %s", (isin,)).fetchone()
    assert row is not None
    return _item(row)


@router.delete("/{isin}", status_code=204)
def remove(isin: str) -> None:
    isin = isin.strip().upper()
    with connect() as conn:
        cur = conn.execute("DELETE FROM watchlist WHERE isin = %s", (isin,))
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail=f"{isin} is not on the watchlist.")
