"""Demo sign-ins on the test site (app/demo.py): one account per kind of user, each with something to show, all
made-up addresses that are never sent to GHL; and pay lines for the practice students' finished classes."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from app import db, demo, practice, testdata
from app.integrations import outbox

PASSWORD = "test-only-pass-123"


@pytest.fixture()
def q(app):
    def _q(sql: str, **params):
        with app.app_context():
            with db.engine().connect() as conn:
                return [dict(r) for r in conn.execute(text(sql), params).mappings()]
    return _q


@pytest.fixture()
def demo_loaded(app, monkeypatch):
    monkeypatch.setenv("TEST_INSTRUCTOR_PASSWORD", PASSWORD)
    monkeypatch.setenv("TEST_INSTRUCTOR_LOGINS", "on")
    with app.app_context():
        uid = testdata.default_admin()
        practice.load(uid, days_back=60, days_ahead=120, per_city=30, again=True)
        r = demo.load(uid)
    yield {"uid": uid, "result": r}
    with app.app_context():
        demo.remove(uid)
        practice.remove(uid)


def test_every_kind_of_user_has_a_demo_sign_in(demo_loaded, q):
    assert demo_loaded["result"]["password"] and demo_loaded["result"]["staff"] == len(demo.STAFF)
    for role, email, _name, _shows in demo.STAFF:
        got = q("""SELECT a.status, array_agg(r.role_code) AS roles FROM user_accounts a
                     JOIN user_roles r ON r.user_account_id = a.id AND r.revoked_at IS NULL
                    WHERE a.email = :e GROUP BY a.status""", e=email)
        assert got and got[0]["status"] == "active" and role in got[0]["roles"], (email, got)
        assert outbox.is_practice_address(email)            # never sent to GHL or Stripe


def test_the_demo_student_has_bookings_and_the_student_role(demo_loaded, q):
    regs = q("SELECT status FROM registrations WHERE attendee_email = :e", e=demo.STUDENT)
    assert regs and {"confirmed"} <= {r["status"] for r in regs}, regs
    roles = q("""SELECT r.role_code FROM user_roles r JOIN user_accounts a ON a.id = r.user_account_id
                  WHERE a.email = :e AND r.revoked_at IS NULL""", e=demo.STUDENT)
    assert [r["role_code"] for r in roles] == ["student"]              # one role


def test_demo_staff_sign_in_with_the_test_password(demo_loaded, client, sign_in):
    res = sign_in(f"demo.admin@{demo.STAFF_DOMAIN}", PASSWORD)
    assert res.status_code == 302, res.get_data(as_text=True)[:500]
    # 0031: no demo customer service sign-in (customer service works in the Ops Hub)
    assert sign_in(f"demo.cs@{demo.STAFF_DOMAIN}", PASSWORD).status_code == 400


def test_finished_practice_classes_have_pay_lines(demo_loaded, q):
    rows = q("SELECT status, amount_cents FROM pay_records WHERE qbo_reference = :m", m=practice.PAY_MARK)
    if not q("""SELECT 1 FROM registrations r JOIN sessions s ON s.id = r.session_id
                 JOIN assignments a ON a.session_id = s.id AND a.role = 'lead' AND a.status IN ('assigned', 'completed')
                WHERE r.attendee_email LIKE :d AND s.starts_at < now()""", d="%@" + practice.DOMAIN):
        pytest.skip("no finished practice class with a lead instructor in this database")
    assert rows and all(r["amount_cents"] >= 0 for r in rows)


def test_missing_pay_lines_are_added_later(app, demo_loaded, q):
    q_rows = q("SELECT count(*) AS n FROM pay_records WHERE qbo_reference = :m", m=practice.PAY_MARK)[0]["n"]
    with app.app_context(), db.transaction() as conn:
        conn.execute(text("DELETE FROM pay_records WHERE qbo_reference = :m"), {"m": practice.PAY_MARK})
    with app.app_context():
        assert practice.add_pay_records() == q_rows
        assert practice.add_pay_records() == 0            # once only


def test_the_test_data_page_lists_the_demo_sign_ins(demo_loaded, client, sign_in):
    sign_in("admin@example.test")
    page = client.get("/admin/test-data").get_data(as_text=True)
    assert "Demo sign-ins" in page and f"demo.admin@{demo.STAFF_DOMAIN}" in page and demo.STUDENT in page
    assert f"demo.cs@{demo.STAFF_DOMAIN}" not in page


def test_instructors_have_requests_for_the_ops_hub(demo_loaded, q, client, app):
    rows = q("""SELECT r.kind, r.status FROM instructor_requests r JOIN instructors i ON i.id = r.instructor_id
                  JOIN user_accounts a ON a.id = i.user_account_id WHERE a.email LIKE :d AND r.status = 'open'""",
             d="%@instructors.example.test")
    if not q("""SELECT 1 FROM instructors i JOIN user_accounts a ON a.id = i.user_account_id
                 WHERE a.email LIKE :d AND a.status = 'active'""", d="%@instructors.example.test"):
        pytest.skip("no test instructor accounts in this database")
    assert {"availability"} <= {r["kind"] for r in rows}, rows
    with app.app_context():
        assert demo._instructor_requests() == 0                 # only while none are open


def test_switching_them_off(app, demo_loaded, q):
    with app.app_context():
        assert demo.remove(demo_loaded["uid"])["accounts"] == len(demo.STAFF) + 1
    assert not q("""SELECT 1 FROM user_accounts a JOIN user_roles r ON r.user_account_id = a.id
                     WHERE a.email LIKE :d AND r.revoked_at IS NULL AND r.role_code <> 'user'""",
                 d="%@" + demo.STAFF_DOMAIN)
    assert not q("SELECT 1 FROM user_accounts WHERE email LIKE :d AND status = 'active'", d="%@" + demo.STAFF_DOMAIN)


def test_never_on_the_live_site(app, monkeypatch):
    with app.app_context():
        monkeypatch.setitem(app.config, "APP_ENV", "production")
        with pytest.raises(testdata.TestDataError):
            demo.load(1)
