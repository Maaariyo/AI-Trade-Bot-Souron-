"""Council verdicts for the Stock Council page (Phase 5). Read only: runs are started
from the CLI (`make council`) until Phase 6 adds the queue."""

from fastapi import APIRouter, HTTPException

from services.council import view
from services.db import connect

router = APIRouter(prefix="/council")


@router.get("/{isin}/latest")
def latest(isin: str) -> view.CouncilView:
    isin = isin.strip().upper()
    with connect() as conn:
        run_id = view.latest_run_id(conn, isin)
        out = view.load(conn, run_id) if run_id is not None else None
    if out is None:
        raise HTTPException(
            status_code=404,
            detail=f"No council verdict for {isin} yet. Run `make council ISIN={isin}`.",
        )
    return out


@router.get("/runs/{run_id}")
def by_run(run_id: int) -> view.CouncilView:
    with connect() as conn:
        out = view.load(conn, run_id)
    if out is None:
        raise HTTPException(status_code=404, detail=f"No verdict for council run {run_id}.")
    return out
