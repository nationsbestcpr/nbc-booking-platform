"""The booking console (/console): who gets it, finding a booking, its page, notes, city limits.

Demo accounts (password demo-password): admin@ (the console is the Superadmin's fallback desk; customer service
works in the Ops Hub, 0031), and the student booking "Student Alder 1" in Richmond.
"""

from __future__ import annotations

import html
import uuid

import pytest
from sqlalchemy import text

from app import db
from tests.conftest import csrf_from
from tests.test_api import api, make_key  # noqa: F401  (fixture)
from tests.test_desk import run  # noqa: F401  (fixture)


def text_of(res) -> str:
    return html.unescape(res.get_data(as_text=True))


@pytest.fixture()
def q(app):
    def _q(sql: str, **params):
        with app.app_context():
            return db.connection().execute(text(sql), params).mappings().all()
    return _q


@pytest.fixture()
def alder(q):
    return q("SELECT public_id, id FROM registrations WHERE attendee_email = 'alder1@example.test' "
             "ORDER BY id LIMIT 1")[0]


def test_the_superadmin_has_the_desk_and_customer_service_has_no_sign_in(app, client, sign_in):
    """0031: customer service works in the Ops Hub; the booking console here is the Superadmin's fallback desk."""
    from werkzeug.security import generate_password_hash
    email = f"hub-{uuid.uuid4().hex[:8]}@example.test"
    with app.app_context(), db.transaction() as conn:
        uid = conn.execute(text("INSERT INTO user_accounts (email, display_name, status) VALUES (:e, 'Hub', 'active') "
                                "RETURNING id"), {"e": email}).scalar_one()
        conn.execute(text("INSERT INTO user_roles (user_account_id, role_code) VALUES (:u, 'customer_service')"),
                     {"u": uid})
        conn.execute(text("INSERT INTO user_identities (user_account_id, provider, subject, password_hash) "
                          "VALUES (:u, 'password', :e, :h)"), {"u": uid, "e": email, "h": generate_password_hash("pw-12345678")})
    assert sign_in(email, "pw-12345678").status_code == 400                    # the Ops Hub's role: no sign-in
    assert "/sign-in" in client.get("/console").headers.get("Location", "")
    sign_in("admin@example.test")
    page = text_of(client.get("/console"))
    assert "Find a student or booking" in page

def test_admins_keep_their_dashboard_and_get_a_link_to_the_desk(client, sign_in):
    sign_in("admin@example.test")
    assert client.get("/dashboard").headers["Location"].endswith("/admin")
    assert 'href="/console/desk"' in client.get("/admin").get_data(as_text=True)     # the fallback desk
    assert client.get("/console").status_code == 200


@pytest.mark.parametrize("email", ["alder1@example.test", "marcus.hale@example.test"])
def test_customers_and_instructors_cant_open_the_desk(client, sign_in, email):
    sign_in(email)
    for path in ("/console", "/console/find?q=alder", "/console/new", "/console/approvals"):
        assert client.get(path).status_code == 403, path


def test_find_lists_students_of_the_next_classes(client, sign_in, alder):
    sign_in("admin@example.test")
    page = text_of(client.get("/console/find"))
    assert "Student Alder 1" in page and "First Aid / CPR / AED" in page and "Henrico (Three Chopt)" in page
    assert page.index("Sat, Jan 16, 2027") < page.index("Student Alder 1")       # grouped under its class


def test_find_by_name_email_or_booking_number(client, sign_in, alder):
    sign_in("admin@example.test")
    for term in ("Alder 1", "alder1@example", str(alder["public_id"])[:8]):
        page = text_of(client.get(f"/console/find?q={term}"))
        assert "Student Alder 1" in page and f"/console/bookings/{alder['public_id']}" in page, term
    assert "No students match" in text_of(client.get("/console/find?q=nobody-by-this-name"))


@pytest.mark.parametrize("filters, shown", [
    ("course=FA_CPR_AED&city=richmond-va", True),
    ("course=BLS", False),
    ("city=houston-tx", False),
    ("when=past30", False),
    ("status=cancelled", False),
    ("status=all&when=any&channel=web", True),
    ("from=2027-01-16&to=2027-01-16", True),
    ("from=2027-01-17", False),
])
def test_find_filters(client, sign_in, filters, shown):
    sign_in("admin@example.test")
    assert ("Student Alder 1" in text_of(client.get(f"/console/find?{filters}"))) is shown, filters


def test_booking_page_shows_the_whole_picture(client, sign_in, alder):
    sign_in("admin@example.test")
    page = text_of(client.get(f"/console/bookings/{alder['public_id']}"))
    for part in ("Student Alder 1", "alder1@example.test", "Henrico (Three Chopt)", "Booked",
                 "Payments", "Refunds", "Notes", "GHL and history", "Move to another class",
                 "Cancel the booking", "Refund"):
        assert part in page, part


def test_move_and_cancel_pages_show_the_facts_and_change_nothing_until_sent(client, sign_in, alder, q):
    sign_in("admin@example.test")
    before = q("SELECT status, session_id FROM registrations WHERE id = :i", i=alder["id"])[0]
    move = text_of(client.get(f"/console/bookings/{alder['public_id']}/transfer"))
    assert "Move the seat" in move and "What the rules look at" in move and "Refund and transfer rules" in move
    cancel = text_of(client.get(f"/console/bookings/{alder['public_id']}/cancel"))
    assert "Cancel the booking" in cancel and "goes back on sale at once" in cancel
    assert client.get(f"/console/bookings/{alder['public_id']}/delete").status_code == 404
    assert q("SELECT status, session_id FROM registrations WHERE id = :i", i=alder["id"])[0] == before


def test_notes_are_saved_and_logged(client, sign_in, alder, q):
    sign_in("admin@example.test")
    path = f"/console/bookings/{alder['public_id']}"
    body = f"Asked about parking {uuid.uuid4().hex[:6]}"
    res = client.post(f"{path}/notes", data={"csrf_token": csrf_from(client, path), "body": body})
    assert res.status_code == 302 and res.headers["Location"].endswith("#notes")
    assert body in text_of(client.get(path))
    note = q("SELECT id FROM notes WHERE body = :b", b=body)[0]
    assert q("SELECT 1 FROM audit_log WHERE action = 'booking.note_add' AND entity_id = :r "
             "AND after->>'note_id' = :n", r=alder["id"], n=str(note["id"]))
    assert client.post(f"{path}/notes", data={"body": "no token"}).status_code == 400   # CSRF


def test_refund_approvals_are_for_the_superadmin(client, sign_in):
    sign_in("marcus.hale@example.test")
    assert client.get("/console/approvals").status_code in (302, 403)
    sign_in("admin@example.test")
    assert client.get("/console/approvals").status_code == 200
    assert 'href="/console/approvals"' in client.get("/console").get_data(as_text=True)

def test_phone_booking_starts_from_the_class_search(client, sign_in, q):
    sign_in("admin@example.test")
    page = text_of(client.get("/console/new"))
    assert "Pick the class" in page and "/console/new/" in page and "per page" in page
    sid = q("""SELECT s.public_id FROM sessions s JOIN session_availability a ON a.session_id = s.id
                JOIN metros m ON m.id = s.metro_id
               WHERE s.status = 'scheduled' AND s.is_published AND s.starts_at > now() AND a.seats_left > 0
                 AND m.booking_system = 'engine' ORDER BY s.starts_at LIMIT 1""")[0]["public_id"]
    page = text_of(client.get(f"/console/new/{sid}"))
    assert "Card, by payment link" in page and "Invoice or PO" in page and "Never take card numbers" in page


def test_signing_in_takes_staff_to_their_dashboard_and_customers_to_classes(client, post_form):
    res = post_form("/sign-in", {"email": "cs@example.test", "password": "demo-password"})
    assert res.status_code == 302 and res.headers["Location"] == "/dashboard"
    assert client.get("/dashboard").headers["Location"].endswith("/console")
    with client.session_transaction() as sess:
        sess.clear()
    res = post_form("/sign-in", {"email": "alder1@example.test", "password": "demo-password"})
    assert res.headers["Location"] == "/"
    with client.session_transaction() as sess:
        sess.clear()
    res = post_form("/sign-in", {"email": "cs@example.test", "password": "demo-password", "next": "/console/new"})
    assert res.headers["Location"] == "/console/new"                  # a page they asked for still wins



# --- Refunds ---------------------------------------------------------------------------

@pytest.fixture()
def seat(app, q):
    """A fresh paid test seat (no card: test site without Stripe) in a class with room."""
    email = f"refund-{uuid.uuid4().hex[:8]}@example.test"
    with app.app_context(), db.transaction() as conn:
        sp = conn.execute(text("""
            SELECT sp.session_id, sp.product_id, sp.price_cents FROM session_products sp
              JOIN session_availability a ON a.session_id = sp.session_id
              JOIN sessions s ON s.id = sp.session_id JOIN metros m ON m.id = s.metro_id
             WHERE a.seats_left > 0 AND s.starts_at > now() AND m.slug = 'richmond-va' AND sp.is_offered
             ORDER BY a.seats_left DESC, s.starts_at LIMIT 1""")).mappings().one()
        o = conn.execute(text("""INSERT INTO orders (channel, buyer_first_name, buyer_last_name, buyer_email, livemode,
                                    subtotal_cents, total_cents, status, paid_at, amount_paid_cents)
                                 VALUES ('web', 'Ref', 'Und', :e, false, :p, :p, 'paid', now(), :p) RETURNING id"""),
                         {"e": email, "p": sp["price_cents"]}).scalar_one()
        h = conn.execute(text("""INSERT INTO seat_holds (session_id, order_id, kind, quantity, expires_at)
                                 VALUES (:s, :o, 'checkout', 1, now() + interval '15 minutes') RETURNING id"""),
                         {"s": sp["session_id"], "o": o}).scalar_one()
        conn.execute(text("""INSERT INTO registrations (order_id, seat_hold_id, session_id, product_id, attendee_first_name,
                               attendee_last_name, attendee_email, unit_price_cents, status, confirmed_at, amount_paid_cents)
                             VALUES (:o, :h, :s, :p, 'Ref', 'Und', :e, :c, 'confirmed', now(), :c)"""),
                     {"o": o, "h": h, "s": sp["session_id"], "p": sp["product_id"], "e": email, "c": sp["price_cents"]})
        conn.execute(text("UPDATE seat_holds SET status = 'converted', released_at = now() WHERE id = :h"), {"h": h})
    yield q("SELECT id, public_id, amount_paid_cents, attendee_email FROM registrations WHERE attendee_email = :e",
            e=email)[0]
    with app.app_context(), db.transaction() as conn:     # give the seat back, so other tests' seat counts hold
        conn.execute(text("""UPDATE registrations SET status = 'cancelled', cancelled_at = now(),
                                    cancel_reason_code = 'admin' WHERE attendee_email = :e"""), {"e": email})


def ask_refund(client, seat, amount: str, reason: str = "customer_cancel", note: str = ""):
    page = f"/console/bookings/{seat['public_id']}/refund"
    return client.post(page, data={"csrf_token": csrf_from(client, page), "amount": amount, "reason": reason,
                                   "note": note})


def test_a_refund_the_ops_hub_asks_for_waits_for_approval_then_goes_through(client, sign_in, seat, q, api, run):
    """0031: the Ops Hub asks for a refund for one of its staff (no booking-app account); while Refund approvers has
    members it waits; the Superadmin approves it on the fallback desk. The log names the hub's person."""
    k = make_key(client, sign_in, permissions=["alerts.settings", "refund.issue"])
    assert api("PUT", "/alert-settings", k, who="admin@example.test",
               json={"groups": {"refund_approvers": ["celine.hub@example.test"]}}).status_code == 200
    try:
        asked = api("POST", f"/bookings/{seat['public_id']}/refunds", k, who="ivy.hub@example.test",
                    json={"amount_cents": 5000, "reason": "customer_cancel"})
        assert asked.json["data"]["status"] == "requested", asked.json
        refund = q("SELECT * FROM refunds WHERE registration_id = :r", r=seat["id"])[0]
        assert refund["requires_manager_approval"] and refund["amount_cents"] == 5000
        logged = q("SELECT after FROM audit_log WHERE action = 'refund.request' AND entity_id = :r", r=seat["id"])
        assert logged[-1]["after"]["for"] == "ivy.hub@example.test"
        sign_in("admin@example.test")
        assert "Ref Und" in text_of(client.get("/console/approvals"))
        res = client.post(f"/console/refunds/{refund['id']}/approve",
                          data={"csrf_token": csrf_from(client, "/console/approvals"), "back": "/console/approvals"})
        assert res.headers["Location"] == "/console/approvals"
        done = q("SELECT status, approved_by_user_id FROM refunds WHERE id = :i", i=refund["id"])[0]
        assert done["status"] == "succeeded" and done["approved_by_user_id"]          # test seat: no card to refund
        assert q("SELECT amount_refunded_cents FROM registrations WHERE id = :r",
                 r=seat["id"])[0]["amount_refunded_cents"] == 5000
    finally:
        run("DELETE FROM staff_group_members WHERE group_code = 'refund_approvers'")

def test_through_the_ops_hub_only_the_refund_approvers_approve(client, sign_in, seat, q, api, run):
    """Checklist 4 (12/29): with Celine in Refund approvers, a refund the hub asks for waits for her. The hub's
    account approves only when it acts for her (or a Superadmin); for anyone else the engine refuses."""
    k = make_key(client, sign_in, permissions=["alerts.settings", "refund.issue", "refund.approve_large"])
    api("PUT", "/alert-settings", k, who="admin@example.test",
        json={"groups": {"refund_approvers": ["celine.hub@example.test"]}})
    try:
        asked = api("POST", f"/bookings/{seat['public_id']}/refunds", k, who="ivy.hub@example.test",
                    json={"amount_cents": 2500, "reason": "customer_cancel"})
        assert asked.json["data"]["status"] == "requested"
        rid = q("SELECT id FROM refunds WHERE registration_id = :r", r=seat["id"])[0]["id"]
        refused = api("POST", f"/refunds/{rid}/approve", k, who="ivy.hub@example.test")
        assert refused.status_code == 400 and "refund approver" in refused.json["error"]["message"]
        assert q("SELECT status FROM refunds WHERE id = :i", i=rid)[0]["status"] == "requested"
        ok = api("POST", f"/refunds/{rid}/approve", k, who="celine.hub@example.test")
        assert ok.status_code == 200, ok.json
        assert q("SELECT status FROM refunds WHERE id = :i", i=rid)[0]["status"] == "succeeded"
        logged = q("SELECT after FROM audit_log WHERE action LIKE 'refund.approve%' ORDER BY id DESC LIMIT 1")
        assert logged and logged[0]["after"].get("for_email") == "celine.hub@example.test"
    finally:
        run("DELETE FROM staff_group_members WHERE group_code = 'refund_approvers'")


def test_a_seat_never_gets_back_more_than_it_paid(client, sign_in, seat, q):
    sign_in("admin@example.test")
    ask_refund(client, seat, "60")
    paid = seat["amount_paid_cents"] / 100
    res = ask_refund(client, seat, f"{paid - 59:.2f}")                 # 1 dollar too much with the first one waiting
    assert res.status_code == 400 and "At most" in text_of(res)
    assert ask_refund(client, seat, "abc").status_code == 400
    res = ask_refund(client, seat, "5", reason="goodwill")
    assert res.status_code == 400 and "Add a note" in text_of(res)


def test_the_superadmin_turns_a_refund_down_and_refunds_straight_away(client, sign_in, seat, q, api, run):
    k = make_key(client, sign_in, permissions=["alerts.settings", "refund.issue"])
    api("PUT", "/alert-settings", k, who="admin@example.test",
        json={"groups": {"refund_approvers": ["celine.hub@example.test"]}})
    try:
        api("POST", f"/bookings/{seat['public_id']}/refunds", k, who="ivy.hub@example.test",
            json={"amount_cents": 1000, "reason": "customer_cancel"})
    finally:
        run("DELETE FROM staff_group_members WHERE group_code = 'refund_approvers'")
    sign_in("admin@example.test")
    waiting = q("SELECT id FROM refunds WHERE registration_id = :r AND status = 'requested'", r=seat["id"])[0]["id"]
    client.post(f"/console/refunds/{waiting}/turn-down",
                data={"csrf_token": csrf_from(client, "/console/refunds"), "why": "Outside the 7-day window"})
    turned = q("SELECT status, failure_reason FROM refunds WHERE id = :i", i=waiting)[0]
    assert turned["status"] == "rejected" and turned["failure_reason"] == "Outside the 7-day window"
    res = ask_refund(client, seat, "20")
    assert res.status_code == 302
    mine = q("SELECT status, requires_manager_approval FROM refunds WHERE registration_id = :r ORDER BY id DESC",
             r=seat["id"])[0]
    assert mine["status"] == "succeeded"

def test_threshold_lets_small_refunds_through_without_approval(app, client, sign_in, seat, q, api):
    """A refund the Ops Hub asks for at or under the threshold goes straight through; above it, it waits for the
    hub's approval call."""
    with app.app_context(), db.transaction() as conn:
        conn.execute(text("UPDATE app_settings SET value = '2500' WHERE key = 'large_refund_threshold_cents'"))
    try:
        k = make_key(client, sign_in, permissions=["refund.issue"])
        for cents in (2500, 2501):
            api("POST", f"/bookings/{seat['public_id']}/refunds", k, who="ivy.hub@example.test",
                json={"amount_cents": cents, "reason": "customer_cancel"})
        small, big = q("SELECT status FROM refunds WHERE registration_id = :r ORDER BY id", r=seat["id"])
        assert small["status"] == "succeeded" and big["status"] == "requested"
    finally:
        with app.app_context(), db.transaction() as conn:
            conn.execute(text("UPDATE app_settings SET value = 'null' WHERE key = 'large_refund_threshold_cents'"))

def test_refund_can_be_started_from_refunds_and_from_find(client, sign_in, seat):
    sign_in("admin@example.test")
    page = text_of(client.get(f"/console/refunds?who={seat['attendee_email']}"))
    assert "Start a refund" in page and f"/console/bookings/{seat['public_id']}/refund" in page
    assert "No paid seats match" in text_of(client.get("/console/refunds?who=nobody-at-all"))
    find = text_of(client.get(f"/console/find?q={seat['attendee_email']}"))
    assert f"/console/bookings/{seat['public_id']}/refund" in find and ">Open</a>" in find


def test_a_crash_shows_staff_the_error_on_the_test_site_only(app, client, sign_in, monkeypatch):
    from app.blueprints import console as console_bp

    def boom(*a, **k):
        raise RuntimeError("refund preview exploded")
    monkeypatch.setattr(console_bp, "_refund_page", boom)
    monkeypatch.setitem(app.config, "PROPAGATE_EXCEPTIONS", False)
    sign_in("admin@example.test")
    with app.app_context():
        reg = db.connection().execute(text("SELECT public_id FROM registrations WHERE status = 'confirmed' "
                                           "AND amount_paid_cents > 0 LIMIT 1")).scalar_one()
    res = client.get(f"/console/bookings/{reg}/refund")
    page = text_of(res)
    assert res.status_code == 500 and "Something went wrong on our side" in page and "reference" in page
    assert "RuntimeError: refund preview exploded" in page               # test site: staff see the cause
    monkeypatch.setitem(app.config, "APP_ENV", "production")
    page = text_of(client.get(f"/console/bookings/{reg}/refund"))
    assert "refund preview exploded" not in page                         # live site: only the reference


def test_db_verify_finds_nothing_missing(app):
    from app import schema_check
    with app.app_context():
        assert schema_check.missing() == []
    want = schema_check.expected()
    assert ("orders", "buyer_user_id") in want["columns"] and "orders_buyer_user_idx" in want["indexes"]
    assert ("orders", "check") not in want["columns"]


def test_db_repair_puts_a_dropped_column_back_and_is_harmless_otherwise(app):
    from pathlib import Path
    sql = (Path(__file__).resolve().parent.parent / "db" / "repair.sql").read_text()
    with app.app_context():
        with db.engine().connect() as conn:          # all in one transaction, rolled back at the end
            cur = conn.connection.dbapi_connection.cursor()
            cur.execute(sql)                          # on a complete database: changes nothing
            cur.execute("ALTER TABLE orders DROP COLUMN buyer_user_id")
            cur.execute(sql)
            cur.execute("""SELECT count(*) FROM information_schema.columns
                            WHERE table_name = 'orders' AND column_name = 'buyer_user_id'""")
            assert cur.fetchone()[0] == 1
            conn.rollback()
