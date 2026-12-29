"""The test site's test data, used by an admin: load it, try every desk action on it (refunds, moves,
cancelling, phone and invoice bookings, attendance, the waiting list), and remove it again."""

from __future__ import annotations

import html

import pytest
from sqlalchemy import text

from app import db, waitlist
from tests.conftest import csrf_from


def text_of(res) -> str:
    return html.unescape(res.get_data(as_text=True))


@pytest.fixture()
def q(app):
    def _q(sql: str, **params):
        with app.app_context():
            with db.engine().connect() as conn:
                return [dict(r) for r in conn.execute(text(sql), params).mappings()]
    return _q


def post(client, page: str, path: str, data: dict):
    return client.post(path, data={**data, "csrf_token": csrf_from(client, page)})


@pytest.fixture()
def loaded(client, sign_in, q):
    """The admin loads the set; it's removed again afterwards, whatever the test did to it."""
    sign_in("admin@example.test")
    res = post(client, "/admin/test-data", "/admin/test-data", {})
    assert res.status_code == 302
    rows = q("SELECT id, public_id, slug FROM sessions WHERE slug LIKE 'nbc-test-%' AND slug NOT LIKE 'nbc-test-retired-%'")
    by = {}
    for r in rows:
        key = r["slug"][len("nbc-test-"):].rsplit("-", 1)[0]
        by[key] = {"id": r["id"], "public_id": str(r["public_id"])}
    yield by
    sign_in("admin@example.test")
    post(client, "/admin/test-data", "/admin/test-data", {"do": "remove"})


def seat(q, session_id: int, *, status="confirmed", channel="web") -> dict:
    return q("""SELECT r.id, r.public_id, r.product_id, r.order_id FROM registrations r JOIN orders o ON o.id = r.order_id
                 WHERE r.session_id = :s AND r.status = :st AND o.channel = :ch ORDER BY r.id LIMIT 1""",
             s=session_id, st=status, ch=channel)[0]


def test_the_set_has_a_class_for_each_thing_to_try(client, loaded, q):
    assert set(loaded) == {"full-waiting", "full-co", "full-nobody", "open", "open-later", "today", "cancelled"}
    avail = {k: q("SELECT * FROM session_availability WHERE session_id = :s", s=v["id"])[0] for k, v in loaded.items()}
    for key in ("full-waiting", "full-co", "full-nobody"):
        assert avail[key]["seats_left"] == 0
    assert avail["full-waiting"]["waitlist_count"] == 3 and avail["full-co"]["waitlist_count"] == 1
    assert q("SELECT location_type FROM sessions WHERE id = :s", s=loaded["full-co"]["id"])[0]["location_type"] == \
        "co_instructor"
    assert avail["open"]["seats_left"] > 0 and avail["open-later"]["seats_left"] >= avail["cancelled"]["sold_seats"]
    today = q("SELECT local_date = (now() AT TIME ZONE time_zone)::date AS today FROM sessions WHERE id = :s",
              s=loaded["today"]["id"])[0]
    assert today["today"]
    assert q("SELECT status FROM sessions WHERE id = :s", s=loaded["cancelled"]["id"])[0]["status"] == "cancelled"
    channels = {r["channel"] for r in q("""SELECT DISTINCT o.channel FROM orders o JOIN registrations r ON r.order_id = o.id
                                            WHERE r.session_id = :s""", s=loaded["open"]["id"])}
    assert channels == {"web", "invoice"}
    assert q("SELECT 1 FROM refunds f JOIN registrations r ON r.id = f.registration_id "
             "WHERE r.session_id = :s AND f.status = 'requested'", s=loaded["open"]["id"])
    assert not q("SELECT 1 FROM outbox_jobs j JOIN registrations r ON j.entity_type = 'registration' "
                 "AND j.entity_id = r.id WHERE r.session_id = :s", s=loaded["open"]["id"])   # nothing sent
    page = text_of(client.get("/admin/test-data"))
    assert "Full, 2 groups waiting" in page and "Running today" in page and "Remove the test data" in page
    assert page.count("Open, with bookings to change") == 1 and "Open, a later date to move to" in page


def test_an_admin_can_do_every_desk_action(client, loaded, q, app):
    open_, later, nobody = loaded["open"], loaded["open-later"], loaded["full-nobody"]
    # The sidebar and the admin pages lead to the desk.
    home = text_of(client.get("/admin"))
    for label in ("Find a student", "Book by phone or invoice", "Refunds", "Refund approvals", "Test data"):
        assert label in home
    detail = text_of(client.get(f"/admin/classes/{open_['id']}"))
    assert "Class list, attendance and waiting list" in detail and "/console/bookings/" in detail
    # 8. Refunds: approve the one waiting, and give one straight away.
    waiting = q("SELECT f.id FROM refunds f JOIN registrations r ON r.id = f.registration_id "
                "WHERE r.session_id = :s AND f.status = 'requested'", s=open_["id"])[0]["id"]
    post(client, "/console/approvals", f"/console/refunds/{waiting}/approve", {})
    assert q("SELECT status FROM refunds WHERE id = :f", f=waiting)[0]["status"] == "succeeded"
    s1 = seat(q, open_["id"])
    booking = f"/console/bookings/{s1['public_id']}"
    post(client, f"{booking}/refund", f"{booking}/refund", {"amount": "10", "reason": "customer_cancel", "note": ""})
    assert q("SELECT amount_refunded_cents FROM registrations WHERE id = :r", r=s1["id"])[0]["amount_refunded_cents"] == 1000
    # 9. Move: into the full class only with a reason (an admin can add the seat), then cancel one.
    res = post(client, f"{booking}/transfer", f"{booking}/transfer",
               {"target": f"{nobody['id']}:{s1['product_id']}", "reason": "customer_request", "fee": "0"})
    assert res.status_code == 400 and "has no seat left" in text_of(res)
    res = post(client, f"{booking}/transfer", f"{booking}/transfer",
               {"target": f"{nobody['id']}:{s1['product_id']}", "reason": "customer_request", "fee": "0",
                "extra_seat": "Testing a manager's extra seat"})
    assert res.status_code == 302
    assert q("SELECT session_id FROM registrations WHERE id = :r", r=s1["id"])[0]["session_id"] == nobody["id"]
    s2 = seat(q, open_["id"])
    page = f"/console/bookings/{s2['public_id']}/cancel"
    post(client, page, page, {"reason": "customer_request", "refund": "0", "confirm": "yes"})
    assert q("SELECT status FROM registrations WHERE id = :r", r=s2["id"])[0]["status"] == "cancelled"
    # A cancelled class moves together.
    cls = f"/console/classes/{loaded['cancelled']['public_id']}"
    post(client, cls, f"{cls}/move-all", {"to": later["id"], "note": "Test"})
    assert "Moved 3 students" in text_of(client.get(cls))
    # 10. Phone and invoice: record the invoice's cheque; book two seats by phone.
    inv = seat(q, open_["id"], status="awaiting_payment", channel="invoice")
    total = q("SELECT total_cents FROM orders WHERE id = :o", o=inv["order_id"])[0]["total_cents"]
    b = f"/console/bookings/{inv['public_id']}"
    post(client, b, f"{b}/payment", {"amount": f"{total / 100:.2f}", "reference": "Cheque 1"})
    assert q("SELECT status FROM orders WHERE id = :o", o=inv["order_id"])[0]["status"] == "paid"
    new = f"/console/new/{later['public_id']}"
    res = post(client, f"{new}?seats=1", new,
               {"how": "phone", "seats": "1", "product_id": str(s2["product_id"]), "buyer_first": "Pat",
                "buyer_last": "Admin", "buyer_email": "pat.admin.test@example.test", "buyer_phone": "(804) 555-0190",
                "buyer_attends": "yes"})
    assert res.status_code == 302
    # 11. Attendance on today's class, as the office.
    today = loaded["today"]
    cls = f"/console/classes/{today['public_id']}"
    for r in q("SELECT public_id FROM registrations WHERE session_id = :s AND status = 'confirmed'", s=today["id"]):
        post(client, cls, f"{cls}/attendance", {"seat": r["public_id"], "mark": "complete"})
    post(client, cls, f"{cls}/finish", {})
    assert q("SELECT status FROM sessions WHERE id = :s", s=today["id"])[0]["status"] == "completed"
    assert client.get(f"{cls}/class-list.csv").mimetype == "text/csv"
    # 12. The waiting list: a freed seat is offered to the first person; staff remove and re-offer.
    full = loaded["full-waiting"]
    s3 = seat(q, full["id"])
    page = f"/console/bookings/{s3['public_id']}/cancel"
    post(client, page, page, {"reason": "customer_request", "refund": "0", "confirm": "yes"})
    first, group = q("SELECT id, party_size FROM waitlist_entries WHERE session_id = :s ORDER BY joined_at",
                     s=full["id"])
    assert q("SELECT status FROM waitlist_offers WHERE waitlist_entry_id = :e", e=first["id"])[0]["status"] == "queued"
    assert not q("SELECT 1 FROM waitlist_offers WHERE waitlist_entry_id = :e", e=group["id"])     # 2 don't fit in 1
    lists = text_of(client.get("/admin/waitlists"))
    assert "Class list" in lists and "How the waiting list works" in lists
    cls = f"/console/classes/{full['public_id']}"
    post(client, cls, f"/console/waitlist/{group['id']}/remove", {"why": "Test"})
    assert q("SELECT status FROM waitlist_entries WHERE id = :e", e=group["id"])[0]["status"] == "removed"
    with app.app_context():
        waitlist.tick()


def test_remove_deletes_everything_even_after_it_was_used_and_load_works_again(client, loaded, q, sign_in):
    open_ = loaded["open"]
    s1 = seat(q, open_["id"])
    b = f"/console/bookings/{s1['public_id']}"
    post(client, f"{b}/transfer", f"{b}/transfer", {"target": f"{loaded['open-later']['id']}:{s1['product_id']}",
                                                    "reason": "customer_request", "fee": "15"})
    res = post(client, "/admin/test-data", "/admin/test-data", {"do": "remove"})
    assert "Removed 7 test classes" in text_of(client.get(res.headers["Location"]))
    assert not q("SELECT 1 FROM sessions WHERE slug LIKE 'nbc-test-%'")
    assert not q("SELECT 1 FROM registrations WHERE id = :r", r=s1["id"])
    res = post(client, "/admin/test-data", "/admin/test-data", {})
    assert "Loaded 7 test classes" in text_of(client.get(res.headers["Location"]))


def test_never_on_the_live_site(client, sign_in, app, q):
    sign_in("admin@example.test")
    app.config["APP_ENV"] = "production"
    try:
        page = text_of(client.get("/admin/test-data"))
        assert "This is the live site" in page and "Load test data" not in page
        post(client, "/account/profile", "/admin/test-data", {})
        assert not q("SELECT 1 FROM sessions WHERE slug LIKE 'nbc-test-%'")
        assert ">Test data<" not in text_of(client.get("/admin"))
    finally:
        app.config["APP_ENV"] = "local"


def test_test_instructor_accounts_reach_nobody_and_open_with_view_as(client, sign_in, q, monkeypatch):
    """Every active 1099 instructor gets a portal account with a made-up .test address; real emails and phones go. They
    sign in with the test password from the secret, or open with View as."""
    from app.testdata import INSTRUCTOR_DOMAIN
    monkeypatch.delenv("TEST_INSTRUCTOR_PASSWORD", raising=False)
    monkeypatch.setenv("TEST_INSTRUCTOR_LOGINS", "on")          # off by default since 12/14
    extra = _extra_instructor(client.application)
    sign_in("admin@example.test")
    before = q("SELECT id, email, phone_e164 FROM instructors WHERE email NOT LIKE :d OR phone_e164 IS NOT NULL",
               d="%@" + INSTRUCTOR_DOMAIN)
    try:
        page = text_of(client.get("/admin/test-data"))
        assert "Test instructor accounts" in page and "Make test instructor accounts" in page
        assert "The test password isn't set" in page
        res = post(client, "/admin/test-data", "/admin/test-data", {"do": "instructors"})
        assert res.status_code == 302
        assert not q("""SELECT 1 FROM user_identities i JOIN user_accounts a ON a.id = i.user_account_id
                         WHERE a.email LIKE :d""", d="%@" + INSTRUCTOR_DOMAIN)        # no password without the secret
        assert not q("SELECT 1 FROM instructors WHERE email NOT LIKE :d OR phone_e164 IS NOT NULL",
                     d="%@" + INSTRUCTOR_DOMAIN)
        rows = q("""SELECT i.id, a.email, a.status, i.user_account_id,
                           EXISTS (SELECT 1 FROM user_roles ur WHERE ur.user_account_id = a.id AND ur.role_code = 'instructor'
                                     AND ur.revoked_at IS NULL AND ur.granted_by_user_id IS NOT NULL) AS instructor
                      FROM instructors i JOIN user_accounts a ON a.id = i.user_account_id
                     WHERE i.portal_eligible AND a.email LIKE :d""",
                 d="%@" + INSTRUCTOR_DOMAIN)
        unlinked = q("""SELECT count(*) AS n FROM instructors WHERE portal_eligible AND user_account_id IS NULL""")[0]["n"]
        assert rows and unlinked == 0 and all(r["instructor"] and r["status"] == "active" for r in rows)
        assert extra in {r["id"] for r in rows}
        # A Superadmin opens one with View as and sees the instructor portal.
        uid = rows[0]["user_account_id"]
        res = post(client, f"/admin/users?q={INSTRUCTOR_DOMAIN}", f"/admin/users/{uid}/view-as", {})
        assert res.status_code == 302
        assert client.get("/teach/open-classes").status_code == 200
        post(client, "/teach/open-classes", "/admin/view-as/stop", {})
        # With the secret set, pressing again gives every one the test password; an instructor signs in with it.
        monkeypatch.setenv("TEST_INSTRUCTOR_PASSWORD", "'test-only-pass-123'")          # quotes pasted along are dropped
        monkeypatch.setenv("TEST_INSTRUCTOR_LOGINS", "on")
        sign_in("admin@example.test")
        assert "The test password isn't set" not in text_of(client.get("/admin/test-data"))
        post(client, "/admin/test-data", "/admin/test-data", {"do": "instructors"})
        sign_in(rows[0]["email"], "test-only-pass-123")
        assert client.get("/teach").status_code == 200
        sign_in("admin@example.test")
        # Again: nothing new; then switched off.
        count = q("SELECT count(*) AS n FROM user_accounts WHERE email LIKE :d", d="%@" + INSTRUCTOR_DOMAIN)[0]["n"]
        post(client, "/admin/test-data", "/admin/test-data", {"do": "instructors"})
        assert q("SELECT count(*) AS n FROM user_accounts WHERE email LIKE :d", d="%@" + INSTRUCTOR_DOMAIN)[0]["n"] == count
        post(client, "/admin/test-data", "/admin/test-data", {"do": "instructors_remove"})
        assert not q("SELECT 1 FROM user_accounts WHERE email LIKE :d AND status = 'active'", d="%@" + INSTRUCTOR_DOMAIN)
        assert not q("""SELECT 1 FROM user_identities i JOIN user_accounts a ON a.id = i.user_account_id
                         WHERE a.email LIKE :d""", d="%@" + INSTRUCTOR_DOMAIN)
        assert not q("""SELECT 1 FROM instructors i JOIN user_accounts a ON a.id = i.user_account_id
                         WHERE a.email LIKE :d""", d="%@" + INSTRUCTOR_DOMAIN)
        # Customer service can't make them.
        sign_in("cs@example.test")
        assert post(client, "/admin/test-data", "/admin/test-data", {"do": "instructors"}).status_code in (302, 403)
        assert not q("SELECT 1 FROM user_accounts WHERE email LIKE :d AND status = 'active'", d="%@" + INSTRUCTOR_DOMAIN)
    finally:
        _restore(client, before)          # the demo's instructors as they were (other tests use their emails)


def _extra_instructor(app) -> int:
    """An Airtable-style Richmond HUB instructor with a real-looking email and phone and no account yet."""
    import uuid as _uuid
    with app.app_context(), db.transaction() as conn:
        iid = conn.execute(text("""
            INSERT INTO instructors (first_name, last_name, full_name, home_metro_id, hub_metro_id, hub_priority,
                                     email, phone_e164, employment_types)
            SELECT 'Olive', 'Real', 'Olive Real', id, id, 'primary', :e, '+18045550199', ARRAY['1099'] FROM metros
             WHERE slug = 'richmond-va' RETURNING id
        """), {"e": f"olive.{_uuid.uuid4().hex[:6]}@gmail.example"}).scalar_one()
        conn.execute(text("""INSERT INTO instructor_certs (instructor_id, cert_type, expires_on)
                             VALUES (:i, 'ARC_FA_CPR_AED_INSTRUCTOR_R25', current_date + 400)"""), {"i": iid})
    return iid


def _restore(client, before):
    from sqlalchemy import text as sql
    with client.application.app_context(), db.transaction() as conn:
        conn.execute(sql("UPDATE user_accounts SET status = 'deactivated' WHERE email LIKE '%@instructors.example.test'"))
        conn.execute(sql("UPDATE instructors SET user_account_id = NULL WHERE user_account_id IN "
                         "(SELECT id FROM user_accounts WHERE email LIKE '%@instructors.example.test')"))
        conn.execute(sql("DELETE FROM user_identities WHERE user_account_id IN "
                         "(SELECT id FROM user_accounts WHERE email LIKE '%@instructors.example.test')"))
        conn.execute(sql("UPDATE instructors SET status = 'inactive' WHERE full_name = 'Olive Real'"))
        for b in before:
            conn.execute(sql("UPDATE instructors SET email = :e, phone_e164 = :p WHERE id = :i"),
                         {"e": b["email"], "p": b["phone_e164"], "i": b["id"]})


def test_the_test_site_start_makes_instructor_accounts_and_sample_bids(app, client, q, monkeypatch):
    """The test-site loaders (by hand since 12/17): accounts for every instructor, then some requests."""
    from app.testdata import INSTRUCTOR_DOMAIN
    _extra_instructor(app)
    before = q("SELECT id, email, phone_e164 FROM instructors WHERE email NOT LIKE :d OR phone_e164 IS NOT NULL",
               d="%@" + INSTRUCTOR_DOMAIN)
    monkeypatch.setenv("TEST_INSTRUCTOR_PASSWORD", "test-only-pass-123")
    monkeypatch.setenv("TEST_INSTRUCTOR_LOGINS", "on")
    runner = app.test_cli_runner()
    try:
        # Classes the test instructors can request: certifications for First Aid, and a free class soon.
        with app.app_context(), db.transaction() as conn:
            conn.execute(text("""INSERT INTO instructor_certs (instructor_id, cert_type, expires_on)
                                 SELECT id, 'ARC_FA_CPR_AED_INSTRUCTOR_R25', current_date + 400 FROM instructors
                                  WHERE status = 'active' ON CONFLICT DO NOTHING"""))
        res = runner.invoke(args=["testdata", "instructors"])
        assert res.exit_code == 0 and "test password set" in res.output, res.output
        res = runner.invoke(args=["testdata", "bids", "--offers", "3", "--per-class", "2"])
        assert res.exit_code == 0, res.output
        made = q("""SELECT r.id, a.email FROM class_offer_requests r JOIN instructors i ON i.id = r.instructor_id
                      JOIN user_accounts a ON a.id = i.user_account_id
                     WHERE r.status = 'pending' AND a.email LIKE :d""", d="%@" + INSTRUCTOR_DOMAIN)
        assert made and "requests on" in res.output
        res = runner.invoke(args=["testdata", "bids", "--offers", "1"])    # already that many: nothing added
        assert res.output.startswith("0 requests on 0 more open classes"), res.output
        # No GHL notices for the made-up addresses.
        from datetime import datetime
        from app import bidding
        with app.app_context(), db.transaction() as conn:
            conn.execute(text("UPDATE app_settings SET value = 'null' WHERE key = 'bids_notice_last_on'"))
        started = q("SELECT now() AS t")[0]["t"]
        with app.app_context():
            bidding.queue_open_class_notices(datetime.now(bidding.ET).replace(year=2099, hour=10))
        assert not q("""SELECT 1 FROM outbox_jobs j JOIN instructors i ON i.id = j.entity_id
                         WHERE j.operation = 'instructor_open_classes' AND j.entity_type = 'instructor'
                           AND i.email LIKE :d AND j.created_at >= :t""", d="%@" + INSTRUCTOR_DOMAIN, t=started)
    finally:
        with app.app_context(), db.transaction() as conn:
            conn.execute(text("""UPDATE class_offer_requests SET status = 'closed', decided_at = now()
                                  WHERE status IN ('pending', 'chosen')"""))
            conn.execute(text("""UPDATE class_offers SET status = 'cancelled', closed_at = now(), closed_reason = 'Test finished.'
                                  WHERE status IN ('open', 'chosen')"""))
            conn.execute(text("DELETE FROM instructor_certs WHERE cert_type = 'ARC_FA_CPR_AED_INSTRUCTOR_R25' "
                              "AND created_at > now() - interval '10 minutes'"))
            conn.execute(text("UPDATE app_settings SET value = 'null' WHERE key = 'bids_notice_last_on'"))
        _restore(client, before)


def test_the_clean_up_removes_every_test_data_set(app, client, q, monkeypatch):
    """12/17: the test site stops loading test data and clears every set once (app/test_cleanup.py)."""
    from app import demo, practice, test_cleanup, testdata
    from app.testdata import INSTRUCTOR_DOMAIN
    _extra_instructor(app)
    before = q("SELECT id, email, phone_e164 FROM instructors WHERE email NOT LIKE :d OR phone_e164 IS NOT NULL",
               d="%@" + INSTRUCTOR_DOMAIN)
    monkeypatch.setenv("TEST_INSTRUCTOR_PASSWORD", "test-only-pass-123")
    monkeypatch.setenv("TEST_INSTRUCTOR_LOGINS", "on")
    try:
        with app.app_context():
            uid = testdata.default_admin()
            testdata.load(uid)
            testdata.load_instructors(uid)
            testdata.seed_bids(10, 2, 56)
            practice.load(uid, days_back=30, days_ahead=60, per_city=5, again=True)
            demo.load(uid)
            result = test_cleanup.clear_all(uid)
        assert result["test_classes"] > 0 and result["instructor_accounts"] > 0, result
        assert not q("SELECT 1 FROM sessions WHERE slug LIKE 'nbc-test-%' AND slug NOT LIKE 'nbc-test-retired-%'")
        assert not q("SELECT 1 FROM sessions WHERE slug LIKE 'nbc-dbl-%'")
        assert not q("SELECT 1 FROM registrations WHERE attendee_email LIKE :d", d="%@" + practice.DOMAIN)
        assert not q("""SELECT 1 FROM class_offer_requests r JOIN instructors i ON i.id = r.instructor_id
                         JOIN user_accounts a ON a.id = i.user_account_id WHERE a.email LIKE :d""",
                     d="%@" + INSTRUCTOR_DOMAIN)
        assert not q("SELECT 1 FROM user_accounts WHERE status = 'active' AND (email LIKE :s OR email LIKE :i)",
                     s="%@" + demo.STAFF_DOMAIN, i="%@" + INSTRUCTOR_DOMAIN)
        assert not q("SELECT 1 FROM pay_records WHERE qbo_reference = :m", m=practice.PAY_MARK)
        res = app.test_cli_runner().invoke(args=["testdata", "clear", "--once"])   # what the start script runs
        assert res.exit_code == 0 and "already cleared" in res.output, res.output
    finally:
        _restore(client, before)
    assert "testdata practice" not in open("scripts/replit-start.sh").read()
    assert "testdata clear --once" in open("scripts/replit-start.sh").read()


def test_the_team_gets_the_superadmin_password_once(client, sign_in, q, monkeypatch):
    import uuid
    from werkzeug.security import check_password_hash
    monkeypatch.setenv("SUPERADMIN_PASSWORD", "team-test-password-1")
    email = f"new.staff.{uuid.uuid4().hex[:6]}@example.test"
    sign_in("admin@example.test")
    client.post("/admin/users/new", data={"csrf_token": csrf_from(client, "/admin/users/new"), "first_name": "New",
                                          "last_name": "Staff", "email": email, "role_code": "customer_service", "city_id": ""})
    page = html.unescape(client.get("/admin/test-data").get_data(as_text=True))
    assert "The team's sign-in" in page and email in page
    before = {r["subject"]: r["password_hash"] for r in q("SELECT subject, password_hash FROM user_identities "
                                                         "WHERE provider = 'password'")}
    res = client.post("/admin/test-data", data={"csrf_token": csrf_from(client, "/admin/test-data"),
                                                "do": "team_passwords"}, follow_redirects=True)
    assert email in res.get_data(as_text=True)
    h = q("SELECT password_hash FROM user_identities WHERE subject = :e AND provider = 'password'", e=email)[0]
    assert check_password_hash(h["password_hash"], "team-test-password-1")
    after = {r["subject"]: r["password_hash"] for r in q("SELECT subject, password_hash FROM user_identities "
                                                        "WHERE provider = 'password'")}
    assert all(after[k] == v for k, v in before.items())          # nobody's existing password was changed
    client.post("/admin/test-data", data={"csrf_token": csrf_from(client, "/admin/test-data"), "do": "team_passwords"})
    assert q("SELECT count(*) AS n FROM user_identities WHERE subject = :e", e=email)[0]["n"] == 1   # once only
    res = sign_in(email, "team-test-password-1")                    # and the person signs in with it
    assert res.status_code == 302 and "/sign-in" not in res.headers["Location"]


def test_the_team_gets_testing_accounts_holding_one_of_everything(client, sign_in, q, app, monkeypatch):
    import re
    from datetime import datetime, timedelta, timezone
    from tests.test_desk import new_class
    from werkzeug.security import check_password_hash

    def run(sql, **kw):
        with app.app_context(), db.transaction() as conn:
            res = conn.execute(text(sql), kw)
            return [dict(r) for r in res.mappings()] if res.returns_rows else []

    import random
    now = datetime.now(timezone.utc) + timedelta(minutes=random.randint(0, 5000))        # times no other class uses
    new_class(run, seats=6, starts_at=now - timedelta(days=10), like=5)                               # finished BLS
    new_class(run, seats=6, starts_at=now - timedelta(days=12, hours=3), like=1)                      # finished FA
    gone = new_class(run, seats=6, starts_at=now + timedelta(days=20, hours=5))
    run("UPDATE sessions SET status = 'cancelled', cancelled_at = now() WHERE id = :s", s=gone["id"])  # cancelled FA
    new_class(run, seats=8, starts_at=now + timedelta(days=15, hours=10), like=5)                     # BLS changed ...
    new_class(run, seats=8, starts_at=now + timedelta(days=22, hours=15), like=5)                     # ... to this
    monkeypatch.setenv("SUPERADMIN_PASSWORD", "team-test-password-1")
    sign_in("admin@example.test")
    form = lambda do, **kw: {"csrf_token": csrf_from(client, "/admin/test-data"), "do": do, **kw}   # noqa: E731
    page = html.unescape(client.post("/admin/test-data", data=form("team_testing"), follow_redirects=True)
                         .get_data(as_text=True))
    assert "Testing accounts ready" in page and "Testing accounts for the team" in page
    bre, bre_w, bre_c = (f"bre.{x}@students.example.test" for x in ("student", "waitlist", "changes"))
    assert q("SELECT count(*) AS n FROM registrations WHERE attendee_email = :e AND status = 'confirmed'",
             e=bre)[0]["n"] >= 1
    assert q("SELECT certificate_url FROM registrations WHERE attendee_email = :e AND status = 'completed'",
             e=bre_w)[0]["certificate_url"].startswith("https://")
    assert q("SELECT count(*) AS n FROM registrations WHERE attendee_email = :e AND status = 'displaced'", e=bre_c)[0]["n"] == 1
    # 12/29: the waiting place is never on the course the account already holds (the same-course rule would skip it)
    assert not q("""SELECT 1 FROM waitlist_entries w JOIN sessions s ON s.id = w.session_id
                     JOIN sessions f ON f.course_family_id = s.course_family_id
                     JOIN registrations r ON r.session_id = f.id AND r.attendee_email = w.email AND r.status = 'completed'
                    WHERE w.email = :e AND w.status = 'waiting'""", e=bre_w)
    assert q("SELECT count(*) AS n FROM credit_codes WHERE issued_to_email = :e AND status = 'active'", e=bre)[0]["n"] == 1
    assert q("""SELECT count(*) AS n FROM corporate_codes c JOIN user_accounts a ON a.id = c.poc_user_id
                 WHERE a.email = :e""", e=bre)[0]["n"] == 1
    assert q("""SELECT count(*) AS n FROM class_change_seats cs JOIN registrations r ON r.id = cs.registration_id
                 WHERE r.attendee_email = :e AND cs.status = 'waiting'""", e=bre_c)[0]["n"] == 1
    for e in (bre, bre_w, bre_c):
        h = q("""SELECT i.password_hash FROM user_identities i JOIN user_accounts a ON a.id = i.user_account_id
                  WHERE a.email = :e""", e=e)[0]["password_hash"]
        assert check_password_hash(h, "team-test-password-1")
    # Running it again adds nothing that's already there
    before = q("SELECT count(*) AS n FROM registrations WHERE attendee_email LIKE '%.student@students.example.test'")[0]["n"]
    page = html.unescape(client.post("/admin/test-data", data=form("team_testing"), follow_redirects=True)
                         .get_data(as_text=True))
    assert "nothing was missing" in page, re.findall(r"Testing accounts ready[^<]*", page)
    assert q("SELECT count(*) AS n FROM registrations WHERE attendee_email LIKE '%.student@students.example.test'"
             )[0]["n"] == before
    # The Accept link opens the class-change page for Bre's changed class
    res = client.post("/admin/test-data", data=form("accept_link", who="bre"))
    assert res.status_code == 302 and "/change/" in res.headers["Location"]
    assert "localhost" not in res.headers["Location"] and res.headers["Location"].count("/change/") == 1
    assert "accept" in html.unescape(client.get(res.headers["Location"]).get_data(as_text=True)).lower()
    # Bre signs in as her test students and sees what to try
    sign_in(bre, "team-test-password-1")
    assert "Change date or get credit" in html.unescape(client.get("/my").get_data(as_text=True))
    sign_in(bre_c, "team-test-password-1")
    assert "Pick a new class" in html.unescape(client.get("/my").get_data(as_text=True))
