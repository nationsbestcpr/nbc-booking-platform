"""12/29 testing notes: accounts the engine makes get a temporary password and must choose their own first; a seat
booked for someone else sends ONE email (booking + way in); a welcome email on sign-up; company contacts get the
same; receipts and payments; history trails."""

from __future__ import annotations

import uuid

from tests.conftest import csrf_from
from tests.test_desk import leave_the_demo_as_found, paid_seat, q, run, text_of  # noqa: F401


def a_class(q):
    return q("""SELECT s.id FROM sessions s JOIN session_products sp ON sp.session_id = s.id
                 JOIN products p ON p.id = sp.product_id AND p.short_name = 'Adult only'
                WHERE s.status = 'scheduled' AND s.starts_at > now()
                  AND (SELECT seats_left FROM session_availability WHERE session_id = s.id) > 0
                ORDER BY s.starts_at DESC LIMIT 1""")[0]["id"]


def test_a_temporary_password_signs_in_then_the_window_makes_them_choose_their_own(app, client, sign_in, run, q):
    from app import account_setup, db
    email = f"temp-{uuid.uuid4().hex[:8]}@example.test"
    with app.app_context():
        with db.transaction() as conn:
            uid, made = account_setup.ensure_account(conn, email, "Tia", "Temp")
            pw = account_setup.issue_temp_password(conn, uid)
            assert made and pw and pw.startswith("NBC-")
        with db.transaction() as conn:          # a second email before they sign in: a fresh one
            assert account_setup.issue_temp_password(conn, uid) is not None
            pw = account_setup.issue_temp_password(conn, uid)
    sign_in(email, pw)
    page = client.get("/my")
    assert "Choose Your" in text_of(page) and 'name="confirm_password"' in page.get_data(as_text=True)
    # Nothing else can be changed until then.
    res = client.post("/account/profile", data={"csrf_token": csrf_from(client, "/my"), "display_name": "X"})
    assert res.status_code == 403
    # The temporary one can't be kept, and the two must match.
    res = client.post("/account/choose-password", data={"csrf_token": csrf_from(client, "/my"), "password": pw,
                                                         "confirm_password": pw, "next": "/my"}, follow_redirects=True)
    assert "not the temporary one" in text_of(res)
    res = client.post("/account/choose-password", data={"csrf_token": csrf_from(client, "/my"),
                                                         "password": "my-own-password-9", "confirm_password": "nope",
                                                         "next": "/my"}, follow_redirects=True)
    assert "don't match" in text_of(res)
    res = client.post("/account/choose-password", data={"csrf_token": csrf_from(client, "/my"),
                                                         "password": "my-own-password-9",
                                                         "confirm_password": "my-own-password-9", "next": "/my"},
                      follow_redirects=True)
    assert "Your password is saved" in text_of(res) and 'name="confirm_password"' not in res.get_data(as_text=True)
    assert q("SELECT email_verified_at IS NOT NULL AS v FROM user_accounts WHERE id = :u", u=uid)[0]["v"]
    sign_in(email, pw)                          # the temporary password no longer works
    assert "Choose Your" not in text_of(client.get("/my"))
    sign_in(email, "my-own-password-9")
    assert client.get("/my").status_code == 200
    with app.app_context():
        with db.transaction() as conn:          # they have their own way in now: no new temporary password
            assert account_setup.issue_temp_password(conn, uid) is None
    run("DELETE FROM user_accounts WHERE id = :u", u=uid)


def test_a_seat_booked_for_someone_else_sends_one_email_with_the_booking_and_a_temporary_password(app, run, q):
    from app import account_setup, db
    from app.integrations import checkout, ghl
    sid = a_class(q)
    seat = paid_seat(run, q, sid)
    friend = f"friend-{uuid.uuid4().hex[:8]}@example.test"
    run("UPDATE registrations SET attendee_email = :f, attendee_first_name = 'Fay' WHERE id = :r", f=friend, r=seat["id"])
    with app.app_context():
        with db.transaction() as conn:
            checkout._booked_for_you(conn, seat["id"], friend, "Fay", "Friend")
    uid = q("SELECT id FROM user_accounts WHERE email = :e", e=friend)[0]["id"]
    assert q("SELECT 1 FROM user_roles WHERE user_account_id = :u AND role_code = 'student'", u=uid)
    jobs = q("""SELECT operation, payload FROM outbox_jobs WHERE entity_type = 'user_account' AND entity_id = :u""",
             u=uid)
    assert [j["operation"] for j in jobs] == ["account_message"] and jobs[0]["payload"]["kind"] == "booked_for_you"
    assert not q("SELECT 1 FROM outbox_jobs WHERE operation = 'send_invite' AND entity_id = :r", r=seat["id"])
    with app.app_context():
        m = ghl.account_message_content({"payload": jobs[0]["payload"]})
    assert "booked you a seat" in m["body"] and "Temporary password" in m["body"] and "Desk Test" in m["body"]
    assert m["link"].endswith(f"/sign-in?email={friend}") and len(m["body"]) < 2900
    assert q("SELECT must_change FROM user_identities WHERE user_account_id = :u", u=uid)[0]["must_change"]
    run("DELETE FROM outbox_jobs WHERE entity_type = 'user_account' AND entity_id = :u", u=uid)
    run("DELETE FROM user_accounts WHERE id = :u", u=uid)


def test_signing_up_queues_a_welcome_email(app, client, q, run):
    email = f"welcome-{uuid.uuid4().hex[:8]}@example.test"
    page = "/create-account"
    client.post(page, data={"csrf_token": csrf_from(client, page), "first_name": "Wes", "last_name": "Welcome",
                            "email": email, "password": "a-long-test-password-1", "intent": "student"})
    uid = q("SELECT id FROM user_accounts WHERE email = :e", e=email)[0]["id"]
    job = q("SELECT payload FROM outbox_jobs WHERE operation = 'account_message' AND entity_id = :u", u=uid)
    assert job and job[0]["payload"]["kind"] == "welcome"
    from app.integrations import ghl
    with app.app_context():
        m = ghl.account_message_content({"payload": job[0]["payload"]})
    assert m["subject"] == "Welcome to Nation's Best CPR" and "Temporary password" not in m["body"]
    run("DELETE FROM outbox_jobs WHERE entity_type = 'user_account' AND entity_id = :u", u=uid)
    run("DELETE FROM user_accounts WHERE id = :u", u=uid)


def test_receipts_and_payments_and_the_history_trail(app, client, sign_in, run, q):
    sid = a_class(q)
    seat = paid_seat(run, q, sid)
    uid = q("SELECT id FROM user_accounts WHERE email = 'student@example.test'")
    if not uid:
        return
    run("UPDATE orders SET buyer_user_id = :u WHERE id = :o", u=uid[0]["id"], o=seat["order_id"])
    run("""INSERT INTO payments (order_id, method, status, amount_cents, received_at, livemode)
           SELECT id, 'card', 'succeeded', total_cents, now(), false FROM orders WHERE id = :o""", o=seat["order_id"])
    sign_in("student@example.test")
    page = text_of(client.get("/my/payments"))
    assert "Your receipts" in page and "Transaction history" in page and "Payment by card" in page
    order = q("SELECT public_id FROM orders WHERE id = :o", o=seat["order_id"])[0]["public_id"]
    receipt = client.get(f"/my/orders/{order}/receipt").get_data(as_text=True)
    assert "RECEIPT" in receipt and "Billed to" in receipt
    booking = text_of(client.get(f"/my/bookings/{seat['public_id']}"))
    assert "What's happened with this booking" in booking and "Paid $" in booking
    from app import history
    with app.app_context():
        staff = history.booking_trail(seat["id"], "staff")
        trail = history.class_trail(sid, "staff")
    assert any(e["text"].startswith("Booked") for e in staff)
    assert any("Desk Test booked" == e["text"] for e in trail)


def test_a_company_code_emails_its_contact_the_code_and_a_temporary_password(app, run, q, monkeypatch):
    from datetime import date, timedelta
    from app import corporate
    from app.integrations import ghl
    email = f"poc-{uuid.uuid4().hex[:8]}@example.test"
    admin = q("SELECT id FROM user_accounts WHERE email = 'admin@example.test'")[0]["id"]
    with app.test_request_context():
        from app import auth
        me = auth.load_user(admin)
        monkeypatch.setattr(auth, "current_user", lambda: me)
        made = corporate.create(company="Acme Clinic", poc_email=email, poc_first_name="Pat", poc_last_name="Contact",
                                seats=5, expires_on=date.today() + timedelta(days=30), course_codes=None)
    uid = q("SELECT id FROM user_accounts WHERE email = :e", e=email)[0]["id"]
    job = q("SELECT payload FROM outbox_jobs WHERE operation = 'account_message' AND entity_id = :u", u=uid)[0]
    assert job["payload"]["kind"] == "company_contact" and job["payload"]["code"] == made["code"]
    with app.app_context():
        m = ghl.account_message_content({"payload": job["payload"]})
    assert made["code"] in m["body"] and "Temporary password" in m["body"] and "/my/company" in m["link"]
    run("DELETE FROM outbox_jobs WHERE entity_type = 'user_account' AND entity_id = :u", u=uid)


def test_online_booking_closes_when_the_class_day_starts_but_phone_bookings_go_on(app, run, q):
    """12/29: no same-day online booking (then; 5 hours before class since 0039); customer service's phone link still works."""
    sid = q("""SELECT s.id FROM sessions s WHERE s.status = 'scheduled' AND s.starts_at > now() + interval '3 days'
                 AND (SELECT seats_left FROM session_availability WHERE session_id = s.id) > 1
                 AND NOT EXISTS (SELECT 1 FROM assignments a WHERE a.session_id = s.id)
               ORDER BY s.starts_at LIMIT 1""")[0]["id"]
    old = q("SELECT starts_at, ends_at FROM sessions WHERE id = :s", s=sid)[0]
    run("""UPDATE sessions SET starts_at = now() + interval '20 minutes' + interval '1 second' * 0,
                               ends_at = now() + interval '2 hours'
            WHERE id = :s""", s=sid)
    row = q("SELECT sales_close_at, starts_at, time_zone FROM sessions WHERE id = :s", s=sid)[0]
    assert row["sales_close_at"] is not None and row["sales_close_at"] <= row["starts_at"]
    from sqlalchemy.exc import DBAPIError
    from sqlalchemy import text
    from app import db
    with app.app_context():
        try:
            with db.transaction() as conn:
                conn.execute(text("""INSERT INTO seat_holds (session_id, kind, quantity, expires_at)
                                     VALUES (:s, 'checkout', 1, now() + interval '15 minutes')"""), {"s": sid})
            refused = False
        except DBAPIError as exc:
            refused = "not on sale" in str(exc.orig)
        assert refused
        try:                                    # a phone booking by customer service passes the sales rule
            with db.transaction() as conn:      # (refused only by the hold's own order check here)
                conn.execute(text("""INSERT INTO seat_holds (session_id, kind, quantity, expires_at)
                                     VALUES (:s, 'phone_link', 1, now() + interval '15 minutes')"""), {"s": sid})
                conn.execute(text("DELETE FROM seat_holds WHERE session_id = :s AND kind = 'phone_link'"), {"s": sid})
        except DBAPIError as exc:
            assert "not on sale" not in str(exc.orig)
    from app.integrations import checkout
    with app.app_context():
        pub = q("SELECT public_id FROM sessions WHERE id = :s", s=sid)[0]["public_id"]
        s = checkout.bookable_session(str(pub))
        assert s is None or not s["on_sale"]
    # The setting at 0: sells until the class starts.
    run("UPDATE app_settings SET value = '0' WHERE key = 'checkout_online_close_hours'")
    assert q("SELECT sales_close_at FROM sessions WHERE id = :s", s=sid)[0]["sales_close_at"] is None
    run("UPDATE app_settings SET value = '5' WHERE key = 'checkout_online_close_hours'")
    run("UPDATE sessions SET starts_at = :a, ends_at = :b WHERE id = :s", a=old["starts_at"], b=old["ends_at"], s=sid)
