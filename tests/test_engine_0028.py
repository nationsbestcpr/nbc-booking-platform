"""0028: only active 1099 instructors (Airtable STATUS Active + Employment Type 1099) can sign in to the portal."""
import uuid

import pytest
from sqlalchemy import text

from app import db


def _instructor(conn, types, status="active"):
    e = f"rule.{uuid.uuid4().hex[:8]}@example.test"
    uid = conn.execute(text("INSERT INTO user_accounts (email, display_name, status) VALUES (:e, 'Rule Test', 'active') "
                            "RETURNING id"), {"e": e}).scalar_one()
    admin = conn.execute(text("SELECT id FROM user_accounts WHERE email = 'admin@example.test'")).scalar_one()
    conn.execute(text("INSERT INTO user_roles (user_account_id, role_code, granted_by_user_id) "
                      "VALUES (:u, 'instructor', :a)"), {"u": uid, "a": admin})
    iid = conn.execute(text("""INSERT INTO instructors (first_name, last_name, full_name, email, status, employment_types,
                                                         user_account_id)
                               VALUES ('Rule', 'Test', 'Rule Test', :e, :s, :t, :u) RETURNING id"""),
                       {"e": e, "s": status, "t": types, "u": uid}).scalar_one()
    return uid, iid


def _status(conn, uid):
    return conn.execute(text("SELECT status, deactivated_reason FROM user_accounts WHERE id = :u"), {"u": uid}).one()


def test_only_active_1099_instructors_can_sign_in(app):
    with app.app_context(), db.transaction() as conn:
        ok, ok_i = _instructor(conn, ["1099", "Associate"])
        assoc, assoc_i = _instructor(conn, ["Associate"])
        lead, _ = _instructor(conn, ["1099"], status="lead")
        assert tuple(_status(conn, ok)) == ("active", None)
        assert tuple(_status(conn, assoc)) == ("deactivated", "not_active_1099")
        assert tuple(_status(conn, lead)) == ("deactivated", "not_active_1099")
        # Airtable changes: the 1099 one goes inactive; the associate becomes 1099.
        conn.execute(text("UPDATE instructors SET status = 'inactive' WHERE id = :i"), {"i": ok_i})
        conn.execute(text("UPDATE instructors SET employment_types = ARRAY['1099'] WHERE id = :i"), {"i": assoc_i})
        assert tuple(_status(conn, ok)) == ("deactivated", "not_active_1099")
        assert tuple(_status(conn, assoc)) == ("active", None)
        # Removed from Airtable: deactivated too.
        conn.execute(text("UPDATE instructors SET source_deleted_at = now() WHERE id = :i"), {"i": assoc_i})
        assert tuple(_status(conn, assoc)) == ("deactivated", "not_active_1099")


def test_the_database_refuses_to_switch_on_an_ineligible_instructor(app):
    with app.app_context():
        with db.transaction() as conn:
            uid, _ = _instructor(conn, ["Associate"])
        with pytest.raises(Exception, match="only active 1099 instructors can sign in"):
            with db.transaction() as conn:
                conn.execute(text("UPDATE user_accounts SET status = 'active' WHERE id = :u"), {"u": uid})


def test_staff_linked_to_an_instructor_record_keep_access(app):
    with app.app_context(), db.transaction() as conn:
        uid, _ = _instructor(conn, ["Associate"])
        admin = conn.execute(text("SELECT id FROM user_accounts WHERE email = 'admin@example.test'")).scalar_one()
        conn.execute(text("UPDATE user_roles SET revoked_at = now(), revoked_by_user_id = :a "
                          "WHERE user_account_id = :u"), {"u": uid, "a": admin})
        conn.execute(text("UPDATE user_accounts SET status = 'active' WHERE id = :u"), {"u": uid})
        conn.execute(text("INSERT INTO user_roles (user_account_id, role_code, granted_by_user_id) "
                          "VALUES (:u, 'customer_service', :a)"), {"u": uid, "a": admin})
        conn.execute(text("UPDATE instructors SET status = 'inactive' WHERE user_account_id = :u"), {"u": uid})
        assert tuple(_status(conn, uid)) == ("active", None)
