"""A read-only Postgres login for the NBC Ops Hub (12/18).

The Ops Hub reads the engine straight from Postgres with this login; every change still goes through /api/v1, so the
engine's checks and action log apply (docs/api.md). The login can only SELECT: it can't write, and it can't see
secrets (password hashes, API key hashes, sign-in cookies, one-time links, OAuth tokens) or uploaded files (W-9s,
insurance, background checks), which stay with Superadmins.

The password comes from the OPSHUB_DB_READER_PASSWORD secret (Replit Secrets, never chat or email); the role name from
OPSHUB_DB_READER_USER (default opshub_reader). scripts/replit-start.sh runs `flask --app wsgi db reader` on every
start: it does nothing without the secret, and otherwise creates the login or updates its password, then grants it
SELECT on every table (new tables included, from the next start). Unset the secret and run `db reader --off` to stop it.
"""

from __future__ import annotations

import os
import re

from psycopg import sql
from sqlalchemy import text

from . import db

DEFAULT_USER = "opshub_reader"

# Never readable by the hub: whole tables, then single columns.
HIDDEN_TABLES = {"auth_sessions", "action_tokens"}
HIDDEN_COLUMNS = {
    "user_identities": {"password_hash"},
    "api_keys": {"secret_hash"},
    "oauth_connections": {"access_token_enc", "refresh_token_enc"},
    "vendor_applications": {"follow_token_hash"},
    "associate_applications": {"follow_token_hash"},
    "vendor_application_documents": {"data"},
    "vendor_form_downloads": {"data"},
}


class ReaderError(Exception):
    pass


def role_name() -> str:
    name = (os.environ.get("OPSHUB_DB_READER_USER") or DEFAULT_USER).strip()
    if not re.fullmatch(r"[a-z_][a-z0-9_]{2,62}", name):
        raise ReaderError("OPSHUB_DB_READER_USER must be lower-case letters, digits and _ (3 to 63 characters).")
    return name


def _exec(conn, statement) -> None:
    """Run a composed statement on the raw psycopg connection (utility statements can't take bound parameters)."""
    raw = conn.connection.driver_connection
    with raw.cursor() as cur:
        cur.execute(statement)


def ensure(password: str | None = None) -> dict:
    """Create or update the read-only login and its grants. Returns what it did."""
    password = password if password is not None else os.environ.get("OPSHUB_DB_READER_PASSWORD")
    if not password:
        return {"done": False, "reason": "OPSHUB_DB_READER_PASSWORD isn't set"}
    if len(password) < 20:
        raise ReaderError("OPSHUB_DB_READER_PASSWORD must be at least 20 characters (use Keeper's generator).")
    name = role_name()
    role = sql.Identifier(name)
    with db.transaction() as conn:
        dbname = conn.execute(text("SELECT current_database()")).scalar_one()
        exists = conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :n"), {"n": name}).first()
        if exists:
            # 12/31: only LOGIN and the password. Naming NOSUPERUSER (even to keep it off) is refused to a login that
            # isn't a superuser ("Only roles with the SUPERUSER attribute may change the SUPERUSER attribute"), and
            # that one refusal stopped every grant below, on the button and on each start. A role this app created
            # never had those attributes: CREATE ROLE below leaves them off.
            _exec(conn, sql.SQL("ALTER ROLE {} WITH LOGIN PASSWORD {}").format(role, sql.Literal(password)))
        else:
            _exec(conn, sql.SQL("CREATE ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}")
                  .format(role, sql.Literal(password)))
        # Read-only at every level, with limits so a heavy report can't slow the booking pages. Each is its own step:
        # one the database refuses is reported and the table grants still go ahead.
        notes = {}
        for label, stmt in (
                ("connection limit", sql.SQL("ALTER ROLE {} CONNECTION LIMIT 10").format(role)),
                ("read-only", sql.SQL("ALTER ROLE {} SET default_transaction_read_only = on").format(role)),
                ("statement timeout", sql.SQL("ALTER ROLE {} SET statement_timeout = '60s'").format(role)),
                ("idle timeout", sql.SQL("ALTER ROLE {} SET idle_in_transaction_session_timeout = '60s'").format(role))):
            sp = conn.begin_nested()
            try:
                _exec(conn, stmt)
                sp.commit()
            except Exception as exc:                               # noqa: BLE001 - reported, the grants go on
                sp.rollback()
                notes[label] = str(getattr(exc, "orig", exc)).splitlines()[0][:200]
        _exec(conn, sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(dbname), role))
        _exec(conn, sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(role))
        tables = conn.execute(text("""
            SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = 'public' AND c.relkind IN ('r', 'v', 'm', 'p') ORDER BY c.relname
        """)).scalars().all()
        # New tables this login's owner creates later are readable at once (until the next start re-checks them).
        try:
            _exec(conn, sql.SQL("ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO {}").format(role))
        except Exception:                                          # noqa: BLE001 - best effort; each start re-grants
            pass
        granted, partial, failed = 0, [], {}
        for t in tables:
            # 12/29: one savepoint per table. Before, one table that refused (another owner, say) rolled back every
            # grant, so tables added by later migrations stayed closed to the hub (16 on the test site, 12/28).
            sp = conn.begin_nested()
            try:
                _grant_one(conn, t, role)
                sp.commit()
            except Exception as exc:                               # noqa: BLE001 - reported, the others go on
                sp.rollback()
                failed[t] = str(getattr(exc, "orig", exc)).splitlines()[0][:200]
                continue
            if t in HIDDEN_TABLES:
                continue
            if t in HIDDEN_COLUMNS:
                partial.append(t)
            else:
                granted += 1
    return {"done": True, "role": name, "database": dbname, "tables": granted, "some_columns": partial,
            "hidden": sorted(HIDDEN_TABLES), "failed": failed, "role_notes": notes}


def _grant_one(conn, t: str, role) -> None:
    ident = sql.Identifier("public", t)
    _exec(conn, sql.SQL("REVOKE ALL ON {} FROM {}").format(ident, role))
    if t in HIDDEN_TABLES:
        return
    hidden = HIDDEN_COLUMNS.get(t)
    if hidden:
        cols = conn.execute(text("""
            SELECT attname FROM pg_attribute WHERE attrelid = to_regclass(:t) AND attnum > 0
               AND NOT attisdropped ORDER BY attnum
        """), {"t": f"public.{t}"}).scalars().all()
        shown = [c for c in cols if c not in hidden]
        if shown:
            _exec(conn, sql.SQL("GRANT SELECT ({}) ON {} TO {}").format(
                sql.SQL(", ").join(sql.Identifier(c) for c in shown), ident, role))
        return
    _exec(conn, sql.SQL("GRANT SELECT ON {} TO {}").format(ident, role))


def status() -> dict:
    """What the hub's login can read right now (for the Integrations page): no secret needed."""
    name = role_name()
    with db.transaction() as conn:
        if not conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :n"), {"n": name}).first():
            return {"exists": False, "role": name}
        rows = conn.execute(text("""
            SELECT c.relname AS t,
                   has_table_privilege(:n, c.oid, 'SELECT')
                   OR EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attnum > 0
                                 AND NOT a.attisdropped AND has_column_privilege(:n, c.oid, a.attnum, 'SELECT')) AS ok,
                   pg_get_userbyid(c.relowner) AS owner
              FROM pg_class c JOIN pg_namespace ns ON ns.oid = c.relnamespace
             WHERE ns.nspname = 'public' AND c.relkind IN ('r', 'v', 'm', 'p') ORDER BY c.relname
        """), {"n": name}).mappings().all()
        me = conn.execute(text("SELECT current_user")).scalar_one()
    closed = [r["t"] for r in rows if not r["ok"] and r["t"] not in HIDDEN_TABLES]
    others = sorted({r["owner"] for r in rows if r["owner"] != me})
    return {"exists": True, "role": name, "readable": sum(1 for r in rows if r["ok"]), "closed": closed,
            "hidden": sorted(HIDDEN_TABLES), "other_owners": others,
            "secret_set": bool(os.environ.get("OPSHUB_DB_READER_PASSWORD"))}


def off() -> bool:
    """Stop the login from signing in (keeps the role, so turning it back on is one start away)."""
    name = role_name()
    with db.transaction() as conn:
        if not conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :n"), {"n": name}).first():
            return False
        _exec(conn, sql.SQL("ALTER ROLE {} WITH NOLOGIN").format(sql.Identifier(name)))
        _exec(conn, sql.SQL("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = {}")
              .format(sql.Literal(name)))
    return True
