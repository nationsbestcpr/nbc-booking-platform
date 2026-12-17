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
