import uuid

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import TupleRow

from services.db import connect
from services.migrate import (
    MIGRATIONS_DIR,
    apply_migrations,
    audit_tables,
    ensure_login_role,
    migration_files,
)


def test_migration_files_are_numbered_and_sorted() -> None:
    files = migration_files()
    assert files, f"no migrations in {MIGRATIONS_DIR}"
    stems = [f.stem for f in files]
    assert stems == sorted(stems)
    assert all(s[:4].isdigit() for s in stems)


@pytest.mark.integration
def test_requires_autocommit(owner_url: str) -> None:
    with connect(owner_url) as conn, pytest.raises(ValueError):
        apply_migrations(conn)


@pytest.mark.integration
def test_apply_is_idempotent(schema_conn: psycopg.Connection[TupleRow]) -> None:
    first = apply_migrations(schema_conn)
    assert first == [f.stem for f in migration_files()]
    assert apply_migrations(schema_conn) == []


@pytest.mark.integration
def test_job_runs_rejects_unknown_status(schema_conn: psycopg.Connection[TupleRow]) -> None:
    apply_migrations(schema_conn)
    with pytest.raises(psycopg.errors.CheckViolation):
        schema_conn.execute("INSERT INTO job_runs (job_name, status) VALUES ('x', 'done')")


AUDIT = {
    "agent_outputs",
    "council_calc_calls",
    "council_calls",
    "council_claim_labels",
    "council_packs",
    "council_peer_labels",
    "council_run_outcomes",
    "council_runs",
    "council_verdicts",
    "llm_usage",
    "settings_events",
}


@pytest.mark.integration
def test_app_role_cannot_change_audit_rows(owner_url: str) -> None:
    """CLAUDE.md rule 6 at the privilege level: the services' role can INSERT and SELECT
    audit rows but has no UPDATE, DELETE or TRUNCATE on them; other tables stay writable."""
    with connect(owner_url) as owner:
        owner.autocommit = True
        apply_migrations(owner)
        assert set(audit_tables(owner)) == AUDIT
    with connect(owner_url) as app:
        app.autocommit = True
        app.execute("SET ROLE nivesh_app")
        app.execute("INSERT INTO settings_events (field, old, new) VALUES ('x', 'a', 'b')")
        assert app.execute("SELECT count(*) FROM settings_events").fetchone() == (1,)
        for stmt in (
            "UPDATE settings_events SET new = 'c'",
            "DELETE FROM settings_events",
            "TRUNCATE settings_events",
            "DELETE FROM llm_usage",
            "UPDATE council_verdicts SET action = 'BUY'",
            "INSERT INTO schema_migrations (version) VALUES ('9999_x')",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                app.execute(stmt)
        app.execute("UPDATE app_settings SET kill_switch = true")
        app.execute("INSERT INTO job_runs (job_name, status) VALUES ('x', 'running')")
        app.execute("UPDATE job_runs SET status = 'succeeded'")
        app.execute("DELETE FROM llm_holds")


@pytest.mark.integration
def test_login_role_joins_the_app_role(owner_url: str) -> None:
    user = f"nivesh_test_{uuid.uuid4().hex[:8]}"
    with connect(owner_url) as owner:
        owner.autocommit = True
        apply_migrations(owner)
        try:
            ensure_login_role(owner, user, "first-password")
            ensure_login_role(owner, user, "second-password")  # idempotent: updates it
            row = owner.execute(
                "SELECT rolcanlogin, rolsuper, pg_has_role(%s, 'nivesh_app', 'member') "
                "FROM pg_roles WHERE rolname = %s",
                (user, user),
            ).fetchone()
            assert row == (True, False, True)
        finally:
            owner.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(user)))
