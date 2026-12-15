"""Read-only views of the council audit trail (CLAUDE.md rule 6), for /audit and the checks.

A run's audit is complete when everything rule 6 lists is there: the data pack by hash,
the prompt hashes, the requested and served model of every call, the raw outputs, the
verifier labels, the calc calls, the cost, and how the run ended. `missing_parts` names
whatever isn't. Nothing here writes.
"""

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import psycopg
from psycopg.rows import TupleRow

from services.council.agent import COUNCIL

Conn = psycopg.Connection[TupleRow]


@dataclass
class RunAudit:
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
    prompts: dict[str, str] = field(default_factory=dict)  # "agent r1" -> prompt sha256
    outputs: int = 0
    labels: int = 0
    calc_calls: int = 0
    missing: list[str] = field(default_factory=list)


def missing_parts(conn: Conn, run_id: int) -> list[str]:
    """What rule 6 needs for this run that isn't stored. [] means complete."""
    row = conn.execute(
        """
        SELECT r.pack_sha256, p.sha256 IS NOT NULL, o.status, v.run_id IS NOT NULL
        FROM council_runs r
        LEFT JOIN council_packs p ON p.sha256 = r.pack_sha256
        LEFT JOIN council_run_outcomes o ON o.run_id = r.id
        LEFT JOIN council_verdicts v ON v.run_id = r.id
        WHERE r.id = %s
        """,
        (run_id,),
    ).fetchone()
    if row is None:
        return ["the run row"]
    _, has_pack, outcome, has_verdict = row
    missing: list[str] = []
    if not has_pack:
        missing.append("the data pack")
    if outcome is None:
        missing.append("the outcome")
    if outcome == "completed" and not has_verdict:
        missing.append("the verdict")
    calls = conn.execute(
        """
        SELECT count(*),
               count(*) FILTER (WHERE prompt_sha256 = '' OR schema_sha256 = ''),
               count(*) FILTER (WHERE error IS NULL AND (model_served IS NULL
                                                         OR response IS NULL)),
               count(*) FILTER (WHERE error IS NULL AND NOT EXISTS (
                   SELECT 1 FROM llm_usage u
                   WHERE u.request_ref = 'run' || c.run_id || '-' || c.agent_id
                                         || '-r' || c.round || '-' || c.seq))
        FROM council_calls c WHERE c.run_id = %s
        """,
        (run_id,),
    ).fetchone()
    assert calls is not None
    n_calls, no_hash, no_model, no_cost = calls
    if outcome == "completed" and n_calls == 0:
        missing.append("the API calls")
    if no_hash:
        missing.append(f"prompt hashes on {no_hash} calls")
    if no_model:
        missing.append(f"served model or raw response on {no_model} calls")
    if no_cost:
        missing.append(f"cost records for {no_cost} calls")
    if outcome == "completed":
        agents = {
            r[0]
            for r in conn.execute(
                "SELECT agent_id FROM agent_outputs WHERE run_id = %s AND round = 1", (run_id,)
            ).fetchall()
        }
        absent = [a for a in COUNCIL if a not in agents]
        if absent:
            missing.append(f"Round 1 outputs of {', '.join(absent)}")
        claims = conn.execute(
            "SELECT count(*) FROM agent_outputs WHERE run_id = %s AND status = 'VALID' "
            "AND jsonb_array_length(opinion -> 'key_points') > 0",
            (run_id,),
        ).fetchone()
        labels = conn.execute(
            "SELECT count(*) FROM council_claim_labels WHERE run_id = %s", (run_id,)
        ).fetchone()
        if claims and claims[0] and labels and not labels[0]:
            missing.append("verifier labels")
        used = conn.execute(
            """
            SELECT count(*) FROM council_calls c,
                 jsonb_array_elements(c.response -> 'content') b
            WHERE c.run_id = %s AND b ->> 'type' = 'tool_use'
              AND b ->> 'name' NOT IN ('web_search', 'web_fetch')
            """,
            (run_id,),
        ).fetchone()
        logged = conn.execute(
            "SELECT count(*) FROM council_calc_calls WHERE run_id = %s", (run_id,)
        ).fetchone()
        if used and logged and used[0] > logged[0]:
            missing.append(f"{used[0] - logged[0]} calc or valuation calls")
    return missing


_LIST = """
    SELECT r.id, r.isin, s.name, r.as_of, r.started_at, r.batch, r.setup, r.pack_sha256,
           o.status, o.reason, v.action,
           coalesce(o.cost_usd, (SELECT coalesce(sum(cost_usd), 0) FROM council_calls
                                 WHERE run_id = r.id)),
           (SELECT count(*) FROM council_calls WHERE run_id = r.id),
           (SELECT count(*) FROM council_calls WHERE run_id = r.id AND error IS NOT NULL),
           (SELECT count(*) FROM council_calls WHERE run_id = r.id AND batch_id IS NOT NULL),
           (SELECT coalesce(array_agg(DISTINCT model_requested), '{}') FROM council_calls
            WHERE run_id = r.id),
           (SELECT coalesce(array_agg(DISTINCT model_served)
                            FILTER (WHERE model_served IS NOT NULL), '{}')
            FROM council_calls WHERE run_id = r.id)
    FROM council_runs r
    JOIN securities s USING (isin)
    LEFT JOIN council_run_outcomes o ON o.run_id = r.id
    LEFT JOIN council_verdicts v ON v.run_id = r.id
"""


def _summary(row: tuple[Any, ...]) -> RunAudit:
    return RunAudit(
        run_id=row[0],
        isin=row[1],
        name=row[2],
        as_of=row[3],
        started_at=row[4],
        batch=row[5],
        setup=row[6],
        pack_sha256=row[7],
        outcome=row[8],
        reason=row[9],
        action=row[10],
        cost_usd=Decimal(row[11]),
        calls=row[12],
        calls_failed=row[13],
        batched_calls=row[14],
        models_requested=sorted(row[15]),
        models_served=sorted(row[16]),
    )


def list_runs(
    conn: Conn, *, limit: int = 50, before: int | None = None, isin: str | None = None
) -> list[RunAudit]:
    rows = conn.execute(
        _LIST + " WHERE (%s::bigint IS NULL OR r.id < %s) AND (%s::text IS NULL OR r.isin = %s)"
        " ORDER BY r.id DESC LIMIT %s",
        (before, before, isin, isin, limit),
    ).fetchall()
    return [_summary(r) for r in rows]


def run_audit(conn: Conn, run_id: int) -> RunAudit | None:
    row = conn.execute(_LIST + " WHERE r.id = %s", (run_id,)).fetchone()
    if row is None:
        return None
    out = _summary(row)
    out.prompts = {
        f"{a} r{n}": sha
        for a, n, sha in conn.execute(
            "SELECT DISTINCT agent_id, round, prompt_sha256 FROM council_calls "
            "WHERE run_id = %s ORDER BY round, agent_id",
            (run_id,),
        ).fetchall()
    }
    counts = conn.execute(
        "SELECT (SELECT count(*) FROM agent_outputs WHERE run_id = %(r)s), "
        "(SELECT count(*) FROM council_claim_labels WHERE run_id = %(r)s), "
        "(SELECT count(*) FROM council_calc_calls WHERE run_id = %(r)s)",
        {"r": run_id},
    ).fetchone()
    assert counts is not None
    out.outputs, out.labels, out.calc_calls = counts
    out.missing = missing_parts(conn, run_id)
    return out


def _rows(conn: Conn, query: str, run_id: int) -> list[dict[str, Any]]:
    cur = conn.execute(query, (run_id,))
    cols = [d.name for d in cur.description or []]
    return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]


def export(conn: Conn, run_id: int) -> dict[str, Any] | None:
    """Everything stored for one run, raw: for the /audit export."""
    run = _rows(conn, "SELECT * FROM council_runs WHERE id = %s", run_id)
    if not run:
        return None
    pack = _rows(
        conn,
        "SELECT p.* FROM council_packs p JOIN council_runs r ON r.pack_sha256 = p.sha256 "
        "WHERE r.id = %s",
        run_id,
    )
    return {
        "run": run[0],
        "pack": pack[0] if pack else None,
        "calls": _rows(conn, "SELECT * FROM council_calls WHERE run_id = %s ORDER BY id", run_id),
        "outputs": _rows(
            conn, "SELECT * FROM agent_outputs WHERE run_id = %s ORDER BY round, agent_id", run_id
        ),
        "claim_labels": _rows(
            conn, "SELECT * FROM council_claim_labels WHERE run_id = %s ORDER BY id", run_id
        ),
        "peer_labels": _rows(
            conn,
            "SELECT * FROM council_peer_labels WHERE run_id = %s ORDER BY viewer, label",
            run_id,
        ),
        "calc_calls": _rows(
            conn, "SELECT * FROM council_calc_calls WHERE run_id = %s ORDER BY id", run_id
        ),
        "usage": _rows(
            conn,
            "SELECT * FROM llm_usage WHERE request_ref LIKE 'run' || %s || '-%%' ORDER BY id",
            run_id,
        ),
        "verdict": next(
            iter(_rows(conn, "SELECT * FROM council_verdicts WHERE run_id = %s", run_id)), None
        ),
        "outcome": next(
            iter(_rows(conn, "SELECT * FROM council_run_outcomes WHERE run_id = %s", run_id)),
            None,
        ),
    }
