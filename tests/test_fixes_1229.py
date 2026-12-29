"""Fixes from Christopher's 12/29 testing review: a Superadmin approves refunds; the class feed tells the Ops Hub about
portal confirmations and "I can't teach it"; a waiting class change shows on My classes; the change-date window
reaches past the booked class; no seat counts on public pages."""

from __future__ import annotations

import html
from datetime import datetime, timedelta, timezone

from app import class_changes
from tests.conftest import csrf_from
from tests.test_api import api, make_key  # noqa: F401  (fixture)
from tests.test_desk import leave_the_demo_as_found, new_class, paid_seat, post, q, run, text_of  # noqa: F401
from tests.test_without_enrollware import assign, future_class


def test_a_superadmin_approves_a_refund_even_with_a_refund_approvers_group(client, sign_in, api, run, q):
    c = new_class(run, seats=3)
    seat = paid_seat(run, q, c["id"])
    k = make_key(client, sign_in, permissions=["alerts.settings", "refund.issue", "refund.approve_large"])
    api("PUT", "/alert-settings", k, who="admin@example.test", json={"groups": {"refund_approvers": ["manager@example.test"]}})
    try:
        asked = api("POST", f"/bookings/{seat['public_id']}/refunds", k, who="ops@example.test",
                    json={"amount_cents": 1000, "reason": "customer_cancel"})
        rid = asked.json["data"]["id"]
        assert asked.json["data"]["status"] == "requested"
        yes = api("POST", f"/refunds/{rid}/approve", k, who="admin@example.test")
        assert yes.status_code == 200, yes.json
        assert yes.json["data"]["status"] in ("succeeded", "processing")
    finally:
        run("DELETE FROM staff_group_members WHERE group_code = 'refund_approvers'")


def test_the_class_feed_says_who_confirmed_and_who_cant_teach(client, sign_in, api, run, q):
    c = future_class(run, days=4)
    aid = assign(run, c["id"], "priya.raman@example.test")
    k = make_key(client, sign_in, permissions=["class.view"])
    day = q("SELECT local_date FROM sessions WHERE id = :s", s=c["id"])[0]["local_date"].isoformat()

    def lead():
        rows = api("GET", f"/feeds/classes?from={day}&to={day}&limit=1000", k, who="admin@example.test").json["data"]
        mine = next(r for r in rows if r["public_id"] == c["public_id"])
        return next(i for i in mine["instructors"] if i["role"] == "lead")

    assert lead()["confirmed_at"] is None and lead()["cant_teach"] is None
    run("UPDATE assignments SET confirmed_at = now() WHERE id = :a", a=aid)
    assert lead()["confirmed_at"]
    run("""INSERT INTO instructor_requests (instructor_id, kind, assignment_id, reason, created_by_user_id)
           SELECT a.instructor_id, 'cant_teach', a.id, 'Family emergency', i.user_account_id
             FROM assignments a JOIN instructors i ON i.id = a.instructor_id WHERE a.id = :a""", a=aid)
    assert lead()["cant_teach"] == "Family emergency"


def test_my_classes_says_when_a_new_date_waits_for_an_answer(app, client, sign_in, run, q):
    a = new_class(run, seats=3)
    b = new_class(run, seats=3, starts_at=datetime.now(timezone.utc) + timedelta(days=900, minutes=17))
    seat = paid_seat(run, q, a["id"])
    run("UPDATE registrations SET attendee_email = 'riley.brooks@example.test' WHERE id = :r", r=seat["id"])
    with app.test_request_context():
        sign_in("admin@example.test")
        class_changes.replace(a["public_id"], b["public_id"], "date", "Test: my classes notice")
    sign_in("riley.brooks@example.test")
    home = html.unescape(text_of(client.get("/my")))
    assert "New date offered: please answer" in home and "See the new date" in home
    res = client.get(f"/my/bookings/{seat['public_id']}/class-change")
    assert res.status_code == 302 and res.headers["Location"].count("/change/") == 1
    assert "Is the new one OK?" in html.unescape(text_of(client.get(res.headers["Location"])))


def test_change_date_offers_dates_after_a_class_weeks_away(client, sign_in, run, q):
    soon = datetime.now(timezone.utc).replace(hour=15, minute=0, second=0, microsecond=0)
    booked = new_class(run, seats=3, starts_at=soon + timedelta(days=30, minutes=3))
    later = new_class(run, seats=3, starts_at=soon + timedelta(days=36, minutes=9))
    seat = paid_seat(run, q, booked["id"])
    run("UPDATE registrations SET attendee_email = 'riley.brooks@example.test' WHERE id = :r", r=seat["id"])
    sign_in("riley.brooks@example.test")
    page = html.unescape(text_of(client.get(f"/my/bookings/{seat['public_id']}/change")))
    assert later["public_id"] in page and "days after your class" in page


def test_bring_a_friend_and_the_confirmation_show_no_seat_count(client):
    for path in ("app/templates/public/book_friend.html", "app/templates/public/book_done.html"):
        assert "seats_left }} seat" not in open(path).read()
    assert csrf_from  # imported for the shared helpers


def test_an_add_on_follows_enrollwares_course_types_blended_or_in_class(client, sign_in, run, q, app):
    """0030: a course of an add-on can be limited to blended or in-class classes (healthcare CEUs: in-class
    First Aid/CPR/AED and BLS only, as on Enrollware's course types)."""
    from app import booking_setup
    fa = q("SELECT id FROM course_families WHERE code = 'FA_CPR_AED'")[0]["id"]
    bls = q("SELECT id FROM course_families WHERE code = 'BLS'")[0]["id"]
    sign_in("admin@example.test")
    token = csrf_from(client, "/admin/addons/new")
    res = client.post("/admin/addons/new", data={
        "csrf_token": token, "name": "Test CEU access", "code": "test-ceu-1229", "price": "35", "per": "seat",
        "show_on_booking_page": "yes", "ships": "no", "courses": [str(fa), str(bls)],
        f"mode_{fa}": "classroom", f"mode_{bls}": ""})
    assert res.status_code == 302, text_of(res)
    aid = q("SELECT id FROM addons WHERE code = 'test-ceu-1229'")[0]["id"]
    try:
        rows = q("SELECT course_family_id, delivery_mode FROM addon_courses WHERE addon_id = :a", a=aid)
        assert {r["course_family_id"]: r["delivery_mode"] for r in rows} == {fa: "classroom", bls: None}

        def offered(fam, mode):
            with app.app_context():
                return aid in [a["id"] for a in booking_setup.addons_for({"course_family_id": fam, "delivery_mode": mode})["seat"]]
        assert offered(fa, "classroom") and not offered(fa, "blended")
        assert offered(bls, "blended") and offered(bls, "classroom")
        assert "First Aid / CPR / AED (in class only)" in text_of(client.get("/admin/addons"))
        page = text_of(client.get(f"/admin/addons/{aid}"))
        assert "In class only" in page
        # The database refuses a format that isn't one.
        import pytest
        from sqlalchemy.exc import IntegrityError
        with pytest.raises(IntegrityError):
            run("UPDATE addon_courses SET delivery_mode = 'online' WHERE addon_id = :a", a=aid)
    finally:
        run("DELETE FROM addons WHERE id = :a", a=aid)


def test_bring_a_friend_is_offered_with_first_aid_and_bls_but_not_instructor_training(app, q):
    """As on Enrollware's course types: Bring A Friend is on the First Aid/CPR/AED and BLS courses, not the Instructor
    course (801), so a $60 friend price never applies to a $299 Instructor Training seat."""
    from app import booking_setup
    fam = {r["code"]: r["id"] for r in q("SELECT id, code FROM course_families")}
    with app.app_context():
        assert booking_setup.bring_a_friend_for({"course_family_id": fam["FA_CPR_AED"]})["enabled"]
        assert booking_setup.bring_a_friend_for({"course_family_id": fam["BLS"]})["enabled"]
        assert not booking_setup.bring_a_friend_for({"course_family_id": fam["IT"]})["enabled"]
        assert not booking_setup.bring_a_friend_for(None)["enabled"]


def test_coming_back_from_paying_for_add_ons_lands_on_the_booking(client, sign_in, run, q):
    """12/29 (Christopher's screenshot): back from Stripe after buying add-ons, /book/done said 'Page not found',
    because an add-on order has no seat of its own. It now goes back to the booking with what was added."""
    sid = q("""SELECT s.id FROM sessions s JOIN session_products sp ON sp.session_id = s.id
                JOIN products p ON p.id = sp.product_id AND p.short_name = 'Adult only'
               WHERE s.status = 'scheduled' AND s.starts_at > now()
                 AND (SELECT count(*) FROM registrations r WHERE r.session_id = s.id
                       AND r.status IN ('confirmed', 'pending', 'awaiting_payment')) < s.capacity - 1
               ORDER BY s.starts_at DESC LIMIT 1""")[0]["id"]
    seat = paid_seat(run, q, sid, "Adult only")
    run("INSERT INTO addons (code, name, price_cents) VALUES ('test-done-1229', 'Pocket mask', 1500)")
    addon = q("SELECT id, name FROM addons WHERE code = 'test-done-1229'")[0]
    run("""INSERT INTO orders (channel, buyer_first_name, buyer_last_name, buyer_email, livemode, subtotal_cents,
                               total_cents, status, paid_at, amount_paid_cents, parent_order_id)
           VALUES ('web', 'Desk', 'Test', :e, false, 1500, 1500, 'paid', now(), 1500, :parent)""",
        e=seat["attendee_email"], parent=seat["order_id"])
    order = q("SELECT id, public_id FROM orders WHERE parent_order_id = :p ORDER BY id DESC LIMIT 1",
              p=seat["order_id"])[0]
    run("""INSERT INTO order_addons (order_id, addon_id, registration_id, name, unit_price_cents, status, amount_paid_cents)
           VALUES (:o, :a, :r, :n, 1500, 'paid', 1500)""", o=order["id"], a=addon["id"], r=seat["id"], n=addon["name"])
    assert client.get(f"/book/done?order={order['public_id']}").status_code == 302      # signed out: sign in first
    sign_in("admin@example.test")
    res = client.get(f"/book/done?order={order['public_id']}")
    assert res.status_code == 302 and res.headers["Location"].endswith(f"/my/bookings/{seat['public_id']}")
    with client.session_transaction() as s:
        assert any(f"Added to your booking: {addon['name']}" in m for _, m in s.get("_flashes", []))
    assert client.get("/book/done?order=00000000-0000-0000-0000-000000000000").status_code == 404
