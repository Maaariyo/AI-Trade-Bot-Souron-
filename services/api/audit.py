"""The audit log for /audit (Phase 6, CLAUDE.md rule 6). Read only: there is no route
here, or anywhere, that changes an audit row, and the services' database role can't."""

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from services.council import audit
from services.db import connect

router = APIRouter(prefix="/audit")


class AuditSummary(BaseModel):
    run_id: int
    isin: str
    name: str | None
    as_of: date
    started_at: datetime
    batch: bool
    setup: str
    pack_sha256: str
    outcome: str | None
    reason: str | None
    action: str | None
    cost_usd: Decimal
    calls: int
    calls_failed: int
    batched_calls: int
    models_requested: list[str]
    models_served: list[str]


class AuditDetail(AuditSummary):
    prompts: dict[str, str]
    missing: list[str]
    outputs: list[dict[str, Any]]
    claim_labels: list[dict[str, Any]]
    peer_labels: list[dict[str, Any]]
    calc_calls: list[dict[str, Any]]
    pack_tokens: int | None


def _summary(a: audit.RunAudit) -> AuditSummary:
    return AuditSummary(
        run_id=a.run_id,
        isin=a.isin,
        name=a.name,
        as_of=a.as_of,
        started_at=a.started_at,
        batch=a.batch,
        setup=a.setup,
        pack_sha256=a.pack_sha256,
        outcome=a.outcome,
        reason=a.reason,
        action=a.action,
        cost_usd=a.cost_usd,
        calls=a.calls,
        calls_failed=a.calls_failed,
        batched_calls=a.batched_calls,
        models_requested=a.models_requested,
        models_served=a.models_served,
    )


@router.get("/runs")
def runs(
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    before: int | None = None,
    isin: str | None = None,
) -> list[AuditSummary]:
    with connect() as conn:
        rows = audit.list_runs(
            conn, limit=limit, before=before, isin=isin.strip().upper() if isin else None
        )
    return [_summary(a) for a in rows]


@router.get("/runs/{run_id}")
def run(run_id: int) -> AuditDetail:
    with connect() as conn:
        a = audit.run_audit(conn, run_id)
        dump = audit.export(conn, run_id) if a is not None else None
    if a is None or dump is None:
        raise HTTPException(status_code=404, detail=f"No council run {run_id}.")
    pack = dump["pack"]
    return AuditDetail(
        **_summary(a).model_dump(),
        prompts=a.prompts,
        missing=a.missing,
        outputs=jsonable_encoder(dump["outputs"]),
        claim_labels=jsonable_encoder(dump["claim_labels"]),
        peer_labels=jsonable_encoder(dump["peer_labels"]),
        calc_calls=jsonable_encoder(dump["calc_calls"]),
        pack_tokens=pack["token_estimate"] if pack else None,
    )


@router.get("/runs/{run_id}/export")
def export(run_id: int) -> JSONResponse:
    """Everything stored for one run as a JSON download: run, data pack, every call with
    its request and raw response, outputs, labels, calc calls, usage, verdict, outcome."""
    with connect() as conn:
        dump = audit.export(conn, run_id)
    if dump is None:
        raise HTTPException(status_code=404, detail=f"No council run {run_id}.")
    return JSONResponse(
        jsonable_encoder(dump),
        headers={"Content-Disposition": f'attachment; filename="council-run-{run_id}.json"'},
    )
