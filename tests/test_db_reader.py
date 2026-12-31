"""The Ops Hub's read-only Postgres login (app/db_reader.py): it reads, never writes, and never sees secrets."""

from __future__ import annotations

import psycopg
import pytest
from sqlalchemy import text

from app import db, db_reader

ROLE = "opshub_reader_test"
PASSWORD = "test-only-reader-password-1234"


def _connect(dbname: str):
    return psycopg.connect(host="127.0.0.1", dbname=dbname, user=ROLE, password=PASSWORD, connect_timeout=5)


def _drop(app) -> None:
    with app.app_context(), db.transaction() as conn:
        if conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :n"), {"n": ROLE}).first():
            conn.execute(text(f"DROP OWNED BY {ROLE}"))
            conn.execute(text(f"DROP ROLE {ROLE}"))


def test_the_reader_login_reads_but_never_writes_or_sees_secrets(app, monkeypatch):
    monkeypatch.setenv("OPSHUB_DB_READER_USER", ROLE)
    with app.app_context():
        assert db_reader.ensure(password="")["done"] is False          # no secret, nothing happens
        with pytest.raises(db_reader.ReaderError):
            db_reader.ensure(password="short")
        try:
            r = db_reader.ensure(password=PASSWORD)
            dbname = r["database"]
            assert r["done"] and r["tables"] > 50 and "user_identities" in r["some_columns"]
            try:
                probe = _connect(dbname)
            except psycopg.OperationalError as exc:
                pytest.skip(f"this Postgres doesn't take password sign-ins over TCP: {exc}")
            with probe as c:
                assert c.execute("SELECT count(*) FROM sessions").fetchone()[0] >= 0
                assert c.execute("SELECT count(*) FROM registrations").fetchone()[0] >= 0
                c.execute("SELECT user_account_id, provider FROM user_identities LIMIT 1")
                for sql in ("SELECT password_hash FROM user_identities", "SELECT secret_hash FROM api_keys",
                            "SELECT * FROM auth_sessions", "SELECT * FROM action_tokens",
                            "SELECT data FROM vendor_application_documents",
                            "SELECT access_token_enc FROM oauth_connections"):
                    with pytest.raises(psycopg.errors.InsufficientPrivilege):
                        c.execute(sql)
                    c.rollback()
                with pytest.raises((psycopg.errors.ReadOnlySqlTransaction, psycopg.errors.InsufficientPrivilege)):
                    c.execute("UPDATE sessions SET capacity = capacity WHERE false")
                c.rollback()
                assert c.execute("SHOW default_transaction_read_only").fetchone()[0] == "on"
            # Running again (every start) keeps it working and picks up the same grants.
            assert db_reader.ensure(password=PASSWORD)["done"]
            assert db_reader.off() is True
            with pytest.raises(psycopg.OperationalError):
                _connect(dbname).close()
        finally:
            _drop(app)


def test_one_table_that_refuses_doesnt_close_the_others(app, monkeypatch):
    """12/28: 16 newer tables stayed closed to the hub because one refused grant rolled back every grant."""
    monkeypatch.setenv("OPSHUB_DB_READER_USER", ROLE)
    real = db_reader._grant_one

    def refuse_one(conn, t, role):
        if t == "class_changes":
            raise RuntimeError("must be owner of table class_changes")
        real(conn, t, role)

    monkeypatch.setattr(db_reader, "_grant_one", refuse_one)
    with app.app_context():
        try:
            r = db_reader.ensure(password=PASSWORD)
            assert r["failed"] == {"class_changes": "must be owner of table class_changes"}
            st = db_reader.status()
            assert st["exists"] and st["closed"] == ["class_changes"]          # only that one
            assert "team_alerts" not in st["closed"] and "credit_codes" not in st["closed"]
            monkeypatch.setattr(db_reader, "_grant_one", real)
            db_reader.ensure(password=PASSWORD)
            assert db_reader.status()["closed"] == []                          # the next start opens it
        finally:
            _drop(app)


def test_the_integrations_page_shows_the_hub_login_and_opens_tables(app, client, sign_in, monkeypatch):
    monkeypatch.setenv("OPSHUB_DB_READER_USER", ROLE)
    monkeypatch.delenv("OPSHUB_DB_READER_PASSWORD", raising=False)
    try:
        with app.app_context():
            db_reader.ensure(password=PASSWORD)
        sign_in("admin@example.test")
        page = client.get("/admin/integrations").get_data(as_text=True)
        assert "Ops Hub read-only database login" in page and "OPSHUB_DB_READER_PASSWORD" in page
        from tests.conftest import csrf_from
        res = client.post("/admin/integrations/reader",
                          data={"csrf_token": csrf_from(client, "/admin/integrations")}, follow_redirects=True)
        assert "Nothing was opened" in res.get_data(as_text=True)           # no secret on this copy
        monkeypatch.setenv("OPSHUB_DB_READER_PASSWORD", PASSWORD)
        res = client.post("/admin/integrations/reader",
                          data={"csrf_token": csrf_from(client, "/admin/integrations")}, follow_redirects=True)
        assert "now reads every table" in res.get_data(as_text=True)
    finally:
        _drop(app)


def test_a_login_that_isnt_a_superuser_can_still_open_the_tables(app, monkeypatch):
    """12/31 on the test site: the database refused "ALTER ROLE … NOSUPERUSER" (only a superuser may name that
    attribute), so the button gave an error page and every start stopped before opening any table (19 closed).
    Updating an existing login now only sets LOGIN and the password, and a refused limit doesn't stop the grants."""
    monkeypatch.setenv("OPSHUB_DB_READER_USER", ROLE)
    real = db_reader._exec
    seen = []

    def like_the_test_site(conn, statement):
        s = statement.as_string(conn.connection.driver_connection)
        seen.append(s)
        if s.startswith("ALTER ROLE") and "SUPERUSER" in s:
            raise RuntimeError("permission denied to alter role")
        if "CONNECTION LIMIT" in s:
            raise RuntimeError("permission denied to set the connection limit")
        return real(conn, statement)

    with app.app_context():
        try:
            db_reader.ensure(password=PASSWORD)                         # creates the login
            monkeypatch.setattr(db_reader, "_exec", like_the_test_site)
            r = db_reader.ensure(password=PASSWORD)                     # the login exists: the case that broke
            assert r["done"] and not r["failed"] and r["tables"] > 50, r
            assert "connection limit" in r["role_notes"] and "read-only" not in r["role_notes"]
            assert any(s.startswith("ALTER ROLE") and "PASSWORD" in s for s in seen)
            assert db_reader.status()["closed"] == []
        finally:
            monkeypatch.setattr(db_reader, "_exec", real)
            _drop(app)
