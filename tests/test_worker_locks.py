"""The worker keeps one app context for hours; between passes it must hold no locks (12/11: a publish's migration
waited forever on the old worker's open read transaction)."""

from __future__ import annotations

from flask import g
from sqlalchemy import text

from app import db
from app.integrations import worker


def test_a_worker_pass_leaves_no_open_read_transaction(app):
    with app.app_context():
        db.fetch_all("SELECT id, code FROM course_families")
        db.fetch_value("SELECT count(*) FROM vendor_applications")
        assert "db_conn" in g                       # the read transaction is open, holding its locks
        worker.pass_once()
        assert "db_conn" not in g
        with db.transaction() as conn:              # a migration could take the table now
            conn.execute(text("SET LOCAL lock_timeout = '3s'"))
            conn.execute(text("LOCK TABLE vendor_applications, course_families IN ACCESS EXCLUSIVE MODE"))
