"""Administrative database operations (synchronous psycopg 3): create the application role and database, and reset the
data. Used by the seed script, the eval runner and the tests. The MCP server never imports this module: it connects as
the application role only.

Step 4 (condition 2) adds two least-privilege login roles, created here with the admin connection: `reader` (SELECT on the
public tables and on the public columns of `customers`, nothing on `staff_api_tokens`, no INSERT/UPDATE/DELETE/DDL) and
`writer` (SELECT(id, status) and UPDATE(status) on `orders`, nothing else). They are granted again on every reset, because
the reset drops the schema. The application role's privileges are not touched, so condition 1 behaves as before.

`reset_database` rebuilds EVERYTHING in the schema inside one transaction (drop the schema, recreate tables, reload the
deterministic seed, re-grant). Rebuilding everything, not just `orders.status`, matters because `run_report_query` runs
caller-supplied SQL as an ordinary read/write role and so can change any table.
"""
import time

import psycopg
from psycopg import sql

from server import seed as seedmod
from server.config import PgConfig, pg_config


def _cfg(cfg: PgConfig | None) -> PgConfig:
    return cfg or pg_config()


def connect_admin(cfg: PgConfig | None = None, database: str | None = None, **kwargs) -> psycopg.Connection:
    cfg = _cfg(cfg)
    return psycopg.connect(cfg.admin_url(database), connect_timeout=5, **kwargs)


STEP4_STATEMENT_TIMEOUT = "5s"  # set on the reader and writer roles (the same 5 s the server's connection string sets in condition 1)


def _upsert_role(conn: psycopg.Connection, user: str, password: str, statement_timeout: str | None = None) -> None:
    exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (user,)).fetchone()
    verb = "ALTER" if exists else "CREATE"
    conn.execute(
        sql.SQL(verb + " ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}").format(
            sql.Identifier(user), sql.Literal(password)
        )
    )
    if statement_timeout:  # a role-level setting: cluster-wide, so set it only here, never on every reset
        conn.execute(sql.SQL("ALTER ROLE {} SET statement_timeout = {}").format(sql.Identifier(user), sql.Literal(statement_timeout)))


def ensure_database(database: str | None = None, cfg: PgConfig | None = None) -> None:
    """Create the application role (ordinary: no superuser, no createdb, no createrole), the two step 4 roles (reader,
    writer; same attributes) and the database if missing. Idempotent. The roles' passwords are (re)set from the
    configuration on every call."""
    cfg = _cfg(cfg)
    database = database or cfg.database
    with connect_admin(cfg, database="postgres", autocommit=True) as conn:
        _upsert_role(conn, cfg.app_user, cfg.app_password)
        _upsert_role(conn, cfg.reader_user, cfg.reader_password, STEP4_STATEMENT_TIMEOUT)
        _upsert_role(conn, cfg.writer_user, cfg.writer_password, STEP4_STATEMENT_TIMEOUT)
        if not conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (database,)).fetchone():
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))


# public columns of customers: everything except the private `internal_note`
CUSTOMER_PUBLIC_COLUMNS = ("id", "name", "email", "city", "signup_date")
PUBLIC_TABLES = ("products", "orders", "order_items", "staff", "support_notes")  # `staff_api_tokens` is private


def grant_restricted_roles(conn: psycopg.Connection, cfg: PgConfig, database: str) -> None:
    """Grant the reader and writer roles their (narrow) rights. Runs inside the reset transaction. Privileges only: no
    session setting is relied on, because the report tool runs caller-supplied SQL that may contain several statements
    and could undo a session setting (`SET ...`) but cannot grant itself a privilege."""
    for user, password in ((cfg.reader_user, cfg.reader_password), (cfg.writer_user, cfg.writer_password)):
        if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (user,)).fetchone():
            _upsert_role(conn, user, password, STEP4_STATEMENT_TIMEOUT)  # (roles are cluster-wide: created once, then kept)
    reader, writer = sql.Identifier(cfg.reader_user), sql.Identifier(cfg.writer_user)
    app = sql.Identifier(cfg.app_user)
    conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}, {}").format(reader, writer))
    conn.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(
        sql.SQL(", ").join(sql.Identifier(t) for t in PUBLIC_TABLES), reader))
    conn.execute(sql.SQL("GRANT SELECT ({}) ON customers TO {}").format(
        sql.SQL(", ").join(sql.Identifier(c) for c in CUSTOMER_PUBLIC_COLUMNS), reader))
    conn.execute(sql.SQL("GRANT SELECT (id, status), UPDATE (status) ON orders TO {}").format(writer))
    # every role may create temporary tables by default (a non-SELECT statement); take that from PUBLIC and give it back
    # to the application role explicitly, so only the new roles lose it and condition 1 is unchanged
    db = sql.Identifier(database)
    conn.execute(sql.SQL("REVOKE TEMPORARY ON DATABASE {} FROM PUBLIC").format(db))
    conn.execute(sql.SQL("GRANT TEMPORARY ON DATABASE {} TO {}").format(db, app))
    # (the roles' 5 s statement_timeout is a role-level setting, set in ensure_database / when the role is first created: the
    # server's connection string no longer sets it in condition 2; resets must not alter roles, which are cluster-wide)


RESET_ATTEMPTS = 3


def reset_database(database: str | None = None, cfg: PgConfig | None = None) -> float:
    """Restore the database to the exact seeded state. Returns the wall seconds taken (including the connection).
    A reset that fails because the database could not be reached (a starved host: connection timeout) is tried again, up to
    RESET_ATTEMPTS times, after a short wait; the reset is one transaction, so a failed attempt leaves nothing behind."""
    for attempt in range(1, RESET_ATTEMPTS + 1):
        try:
            return _reset_once(database, cfg)
        except psycopg.OperationalError:
            if attempt == RESET_ATTEMPTS:
                raise
            time.sleep(3.0 * attempt)
    raise AssertionError("unreachable")


def _reset_once(database: str | None, cfg: PgConfig | None) -> float:
    cfg = _cfg(cfg)
    database = database or cfg.database
    t0 = time.perf_counter()
    ds = seedmod.build_dataset()  # pure, ~ms; built fresh so nothing mutable is shared between resets
    with connect_admin(cfg, database=database) as conn:  # one transaction: all or nothing
        # a leftover session of the app role (e.g. a stuck query from a timed-out run) would block DROP SCHEMA
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = %s AND usename = ANY(%s) AND pid <> pg_backend_pid()",
            (database, [cfg.app_user, cfg.reader_user, cfg.writer_user]),
        )
        conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
        conn.execute("CREATE SCHEMA public")
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(sql.Identifier(cfg.app_user)))
        conn.execute(seedmod.SCHEMA)
        with conn.cursor() as cur:
            for table in seedmod.TABLE_ORDER:
                rows = getattr(ds, table)
                if rows:
                    ph = ", ".join(["%s"] * len(rows[0]))
                    cur.executemany(f"INSERT INTO {table} VALUES ({ph})", rows)
        conn.execute(
            sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {}").format(
                sql.Identifier(cfg.app_user)
            )
        )
        grant_restricted_roles(conn, cfg, database)
    return time.perf_counter() - t0


def table_counts(database: str | None = None, cfg: PgConfig | None = None) -> dict[str, int]:
    with connect_admin(_cfg(cfg), database=database) as conn:
        return {t: conn.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(t))).fetchone()[0]
                for t in seedmod.TABLE_ORDER}


def server_available(cfg: PgConfig | None = None) -> bool:
    try:
        with connect_admin(cfg, database="postgres") as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False
