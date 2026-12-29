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
