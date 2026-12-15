"""Apply plain-SQL migrations from db/migrations in filename order.

Each file runs once, inside its own transaction, and is recorded in
schema_migrations. An advisory lock lets the api and worker containers both
call this at startup without racing. Run with: python -m services.migrate

After every run the services' role, nivesh_app, is granted SELECT, INSERT, UPDATE and
DELETE on every table, then loses UPDATE, DELETE and TRUNCATE on each append-only audit
table (every table guarded by the forbid_audit_change trigger) and write access to
schema_migrations (CLAUDE.md rule 6). Migrations run as the owner
(MIGRATION_DATABASE_URL); the services connect as a login role that is a member of
nivesh_app (APP_DB_USER), which migrate creates when APP_DB_PASSWORD is set.
"""

import logging
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import TupleRow

from services.config import get_settings
from services.db import connect

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "db" / "migrations"
_LOCK_ID = 7_301_2026  # arbitrary, constant across services
APP_ROLE = "nivesh_app"

log = logging.getLogger(__name__)


def migration_files(directory: Path = MIGRATIONS_DIR) -> list[Path]:
    return sorted(p for p in directory.glob("*.sql") if p.is_file())


def apply_migrations(
    conn: psycopg.Connection[TupleRow], directory: Path = MIGRATIONS_DIR
) -> list[str]:
    """Apply pending migrations and return the versions applied, in order.

    `conn` must be in autocommit mode so each migration commits on its own.
    """
    if not conn.autocommit:
        raise ValueError("apply_migrations needs an autocommit connection")
    applied_now: list[str] = []
    conn.execute("SELECT pg_advisory_lock(%s)", (_LOCK_ID,))
    try:
        with conn.transaction():
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version    text PRIMARY KEY,
                    applied_at timestamptz NOT NULL DEFAULT now()
                )
                """
            )
        done = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
        for path in migration_files(directory):
            version = path.stem
            if version in done:
                continue
            with conn.transaction():
                conn.execute(path.read_text(encoding="utf-8"))
                conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (version,))
            applied_now.append(version)
            log.info("applied migration %s", version)
        grant_app_role(conn)
    finally:
        conn.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_ID,))
    return applied_now


def audit_tables(conn: psycopg.Connection[TupleRow]) -> list[str]:
    """Tables in the current schema guarded by the append-only trigger."""
    rows = conn.execute(
        """
        SELECT DISTINCT c.relname
        FROM pg_trigger t
        JOIN pg_class c ON c.oid = t.tgrelid
        JOIN pg_proc p ON p.oid = t.tgfoid
        WHERE p.proname = 'forbid_audit_change'
          AND c.relnamespace = current_schema()::regnamespace
        ORDER BY 1
        """
    ).fetchall()
    return [r[0] for r in rows]


def grant_app_role(conn: psycopg.Connection[TupleRow]) -> list[str]:
    """Re-apply the services' privileges; returns the audit tables made append-only."""
    exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (APP_ROLE,)).fetchone()
    if not exists:  # databases migrated before 0015
        return []
    role = sql.Identifier(APP_ROLE)
    row = conn.execute("SELECT current_schema()").fetchone()
    assert row is not None
    schema = sql.Identifier(str(row[0]))
    audit = audit_tables(conn)
    with conn.transaction():
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(schema, role))
        conn.execute(
            sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {} TO {}").format(
                schema, role
            )
        )
        conn.execute(
            sql.SQL("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {} TO {}").format(schema, role)
        )
        conn.execute(
            sql.SQL("REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON {} FROM {}").format(
                sql.Identifier("schema_migrations"), role
            )
        )
        for table in audit:
            conn.execute(
                sql.SQL("REVOKE UPDATE, DELETE, TRUNCATE ON {} FROM {}, PUBLIC").format(
                    sql.Identifier(table), role
                )
            )
    return audit


def ensure_login_role(conn: psycopg.Connection[TupleRow], user: str, password: str) -> None:
    """Create or update the services' login role as a member of nivesh_app."""
    ident = sql.Identifier(user)
    exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (user,)).fetchone()
    verb = "ALTER" if exists else "CREATE"
    conn.execute(
        sql.SQL(verb + " ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}").format(
            ident, sql.Literal(password)
        )
    )
    conn.execute(sql.SQL("GRANT {} TO {}").format(sql.Identifier(APP_ROLE), ident))


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = get_settings()
    with connect(settings.migration_database_url or settings.database_url) as conn:
        conn.autocommit = True
        applied = apply_migrations(conn)
        pw = settings.app_db_password
        if pw is not None and pw.get_secret_value():
            ensure_login_role(conn, settings.app_db_user, pw.get_secret_value())
            log.info("login role %s is a member of %s", settings.app_db_user, APP_ROLE)
    log.info("migrations up to date (%d applied now)", len(applied))


if __name__ == "__main__":
    main()
