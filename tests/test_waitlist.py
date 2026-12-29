"""The customer waiting list (hub 9c; saved card from the 12/17 build checklist), on the test site without Stripe:

  * only co-instructor locations have a list; joining needs a student account, names everyone in the group and
    saves a card (a test card here: nothing is charged);
  * a seat freed 24+ hours before class is charged to the card and given at once; never inside 24 hours;
  * a refused card keeps the place until another card is saved; the seat goes to the next person;
  * students leave the list themselves;
  * the same-course rule (one email, one seat in a course per 18 months) is checked when joining and again
    when a seat opens;
  * places without a card (added by staff, imported) still get the 2-hour pay link.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app import db, waitlist
from tests.conftest import csrf_from
from tests.test_desk import jobs, leave_the_demo_as_found, new_class, paid_seat, post, product, q, run, text_of  # noqa: F401


def co_class(run, *, seats: int = 2, room: int = 4, starts_at: datetime | None = None) -> dict:
    """A class of `seats` in a room for `room`: a co-instructor location, so up to min(room - seats, seats) wait."""
    s = new_class(run, seats=seats, starts_at=starts_at)
    run("UPDATE sessions SET room_max_student_count = :r WHERE id = :s", r=room, s=s["id"])
    return s


@pytest.fixture()
def full_class(run, q):
    """A full class of 2 at a co-instructor location (2 may wait), and its seats."""
    s = co_class(run)
    s["seats"] = [paid_seat(run, q, s["id"]), paid_seat(run, q, s["id"])]
    s["pid"] = product(q, s["id"], "Adult only")["id"]
    return s


def student(client, first: str = "Wren") -> str:
    """A new student account, signed in."""
    email = f"wait-{uuid.uuid4().hex[:8]}@example.test"
    with client.session_transaction() as sess:
        sess.clear()
    client.post("/create-account", data={"csrf_token": csrf_from(client, "/create-account"), "first_name": first,
                                         "last_name": "Waiting", "email": email, "password": "long-enough-1",
                                         "intent": "student"})
    return email


def join(client, s, pid, *, others=(), agree=True, phone="(804) 555-0177"):
    data = {"wl_first": "Wren", "wl_last": "Waiting", "wl_phone": phone, "wl_product": str(pid),
            "wl_party": str(1 + len(others)), "wl_sms": "yes"}
    if agree:
        data["wl_agree"] = "yes"
    for i, (first, last, email) in enumerate(others, start=2):
        data.update({f"wl{i}_first": first, f"wl{i}_last": last, f"wl{i}_email": email})
    return post(client, f"/book/{s['public_id']}", f"/waitlist/join/{s['public_id']}", data)


def joined(client, s, pid, **kw) -> dict:
    """A new student joins; their place (with its test card saved)."""
    email = student(client)
    res = join(client, s, pid, **kw)
    assert res.status_code == 303, text_of(res)
    return {"email": email, "location": res.headers["Location"]}


def entry_of(q, email: str) -> dict:
    return q("SELECT * FROM waitlist_entries WHERE email = :e ORDER BY id DESC LIMIT 1", e=email)[0]


def starts_of(q, s: dict) -> datetime:
    return q("SELECT starts_at FROM sessions WHERE id = :s", s=s["id"])[0]["starts_at"]


def free_a_seat(run, seat: dict) -> None:
    run("UPDATE registrations SET status = 'cancelled', cancelled_at = now(), cancel_reason_code = 'admin' "
        "WHERE id = :r", r=seat["id"])


def tick(app) -> dict:
    with app.app_context():
        return waitlist.tick()


# --- Joining ---------------------------------------------------------------------------------

def test_join_needs_a_student_account_names_everyone_and_saves_a_card(client, run, q, full_class):
    s = full_class
    with client.session_transaction() as sess:
        sess.clear()
    page = text_of(client.get(f"/book/{s['public_id']}"))
    assert "Join the waiting list" in page and "Sign in to join" in page
    res = client.post(f"/waitlist/join/{s['public_id']}", data={"csrf_token": csrf_from(client, "/sign-in")})
    assert res.status_code == 302 and "/sign-in" in res.headers["Location"]

    email = student(client)
    page = text_of(client.get(f"/book/{s['public_id']}"))
    assert "Join and save a card" in page and "Nothing is charged now" in page and "24 hours" in page
    res = join(client, s, s["pid"], agree=False)
    assert res.status_code == 400 and "charge your card if a seat opens" in text_of(res)
    res = join(client, s, s["pid"])
    assert res.status_code == 303 and "/waitlist/place/" in res.headers["Location"]
    place = text_of(client.get(res.headers["Location"]))
    assert "on the List" in place and "Your card is saved" in place and "Leave the waiting list" in place
    e = entry_of(q, email)
    assert (e["status"], e["party_size"], e["phone_e164"], e["saved_card_brand"]) == \
        ("waiting", 1, "+18045550177", "test card")
    assert e["buyer_user_id"] and e["card_saved_at"]
    assert q("SELECT email FROM waitlist_entry_people WHERE waitlist_entry_id = :w", w=e["id"]) == [{"email": email}]
    assert q("SELECT granted, kind FROM consent_records WHERE waitlist_entry_id = :w", w=e["id"])[0] == \
        {"granted": True, "kind": "sms"}
    assert jobs(q, "sync_waitlist_entry", e["id"])
    res = join(client, s, s["pid"])
    assert res.status_code == 400 and "already on the waiting list" in text_of(res)
    student(client)
    res = join(client, s, s["pid"], others=[("Ash", "Group", f"ash-{uuid.uuid4().hex[:6]}@example.test")])
    assert res.status_code == 400 and "room for 1 more person" in text_of(res)


def test_a_group_names_everyone_with_their_own_email(client, run, q):
    s = co_class(run, seats=2, room=6)                 # 2 may wait... min(6 - 2, 2)
    seats = [paid_seat(run, q, s["id"]) for _ in range(2)]
    pid = product(q, s["id"], "Adult only")["id"]
    student(client)
    res = join(client, s, pid, others=[("Ash", "", "")])
    assert res.status_code == 400 and "Person 2: enter their first name" in text_of(res)
    email = student(client)
    res = join(client, s, pid, others=[("Ash", "Group", email)])
    assert res.status_code == 400 and "needs their own email address" in text_of(res)
    friend = f"ash-{uuid.uuid4().hex[:6]}@example.test"
    res = join(client, s, pid, others=[("Ash", "Group", friend)])
    assert res.status_code == 303
    e = entry_of(q, email)
    assert e["party_size"] == 2
    assert [r["email"] for r in q("SELECT email FROM waitlist_entry_people WHERE waitlist_entry_id = :w "
                                  "ORDER BY position", w=e["id"])] == [email, friend]
    assert seats


def test_a_one_instructor_class_has_no_waiting_list(client, run, q):
    s = new_class(run, seats=2)                        # room = class size: one instructor only
    for _ in range(2):
        paid_seat(run, q, s["id"])
    assert q("SELECT location_type, waitlist_limit FROM sessions WHERE id = :s", s=s["id"])[0] == \
        {"location_type": "one_instructor", "waitlist_limit": 0}
    student(client)
    page = text_of(client.get(f"/book/{s['public_id']}"))
    assert "this location has no waiting list" in page and "Join the waiting list" not in page
    res = join(client, s, product(q, s["id"], "Adult only")["id"])
    assert res.status_code == 400 and "no waiting list" in text_of(res)


def test_open_seats_cant_be_waited_for(client, run, q):
    s = co_class(run)
    student(client)
    res = join(client, s, product(q, s["id"], "Adult only")["id"])
    assert res.status_code == 400 and "book one now instead" in text_of(res)


def test_the_same_course_rule_is_checked_for_everyone_when_joining(client, run, q, full_class):
    s = full_class
    other = new_class(run, seats=4, starts_at=starts_of(q, s) + timedelta(days=40, minutes=7))
    booked = paid_seat(run, q, other["id"])            # this email already has First Aid in that class
    student(client)
    res = join(client, s, s["pid"], others=[("Ash", "Booked", booked["attendee_email"])])
    page = text_of(res)
    assert res.status_code == 400 and f"{booked['attendee_email']} already has" in page and "18 months" in page
    assert not q("SELECT 1 FROM waitlist_entry_people WHERE email = :e", e=booked["attendee_email"])


# --- A seat opens ----------------------------------------------------------------------------

def test_a_freed_seat_is_charged_to_the_saved_card_and_given_at_once(app, client, sign_in, run, q, full_class):
    s = full_class
    w = joined(client, s, s["pid"])
    e = entry_of(q, w["email"])
    run("UPDATE waitlist_entries SET ghl_opportunity_id = :o WHERE id = :e", o=f"opp-{e['id']}", e=e["id"])
    sign_in("admin@example.test")
    booking = f"/console/bookings/{s['seats'][0]['public_id']}"
    post(client, f"{booking}/cancel", f"{booking}/cancel", {"reason": "customer_request", "refund": "0",
                                                            "confirm": "yes"})
    offer = q("SELECT * FROM waitlist_offers WHERE waitlist_entry_id = :e", e=e["id"])[0]
    assert (offer["status"], offer["kind"]) == ("queued", "auto_charge")
    assert q("SELECT seats_left FROM session_availability WHERE session_id = :s", s=s["id"])[0]["seats_left"] == 0
    assert tick(app).get("sent", 0) >= 1          # this one (practice data's lists may have seats too)
    reg = q("SELECT status, ghl_opportunity_id, waitlist_entry_id, order_id FROM registrations "
            "WHERE attendee_email = :e", e=w["email"])[0]
    assert (reg["status"], reg["ghl_opportunity_id"], reg["waitlist_entry_id"]) == ("confirmed", f"opp-{e['id']}", e["id"])
    order = q("SELECT status, channel, total_cents, amount_paid_cents, buyer_user_id FROM orders WHERE id = :o",
              o=reg["order_id"])[0]
    assert order["status"] == "paid" and order["channel"] == "waitlist_offer" and order["buyer_user_id"]
    assert order["total_cents"] == order["amount_paid_cents"] == product(q, s["id"], "Adult only")["price_cents"]
    assert entry_of(q, w["email"])["status"] == "converted"
    assert q("SELECT status FROM waitlist_offers WHERE id = :o", o=offer["id"])[0]["status"] == "accepted"
    assert [j["payload"]["kind"] for j in jobs(q, "waitlist_notice", e["id"])] == ["enrolled"]
    assert "we charged your card and booked your seat" in text_of(client.get(w["location"].split("?")[0]))


def test_a_group_gets_seats_only_when_the_whole_group_fits(app, client, run, q):
    s = co_class(run, seats=3, room=6)
    seats = [paid_seat(run, q, s["id"]) for _ in range(3)]
    pid = product(q, s["id"], "Adult only")["id"]
    friend = f"ash-{uuid.uuid4().hex[:6]}@example.test"
    w = joined(client, s, pid, others=[("Ash", "Group", friend)])
    free_a_seat(run, seats[0])
    tick(app)
    assert entry_of(q, w["email"])["status"] == "waiting"                     # 1 seat free, 2 people
    free_a_seat(run, seats[1])
    tick(app)
    assert entry_of(q, w["email"])["status"] == "converted"
    regs = q("SELECT attendee_email, status FROM registrations WHERE session_id = :s AND waitlist_entry_id IS NOT NULL "
             "ORDER BY id", s=s["id"])
    assert regs == [{"attendee_email": w["email"], "status": "confirmed"}, {"attendee_email": friend, "status": "confirmed"}]


def test_with_stripe_the_saved_card_is_charged_once_off_session(app, client, run, q, full_class, monkeypatch):
    from app.integrations import stripe_api
    s = full_class
    w = joined(client, s, s["pid"])
    e = entry_of(q, w["email"])
    run("UPDATE waitlist_entries SET stripe_customer_id = 'cus_T', saved_payment_method_id = 'pm_T', "
        "saved_card_brand = 'visa', saved_card_last4 = '4242' WHERE id = :e", e=e["id"])
    calls = []
    monkeypatch.setattr(waitlist, "_testing_card", lambda email: False)
    monkeypatch.setattr(stripe_api, "is_live_key", lambda key=None: False)

    def charge(**kw):
        calls.append(kw)
        return {"id": "pi_waitlist_1", "status": "succeeded"}
    monkeypatch.setattr(stripe_api, "charge_saved_card", charge)
    free_a_seat(run, s["seats"][0])
    tick(app)
    price = product(q, s["id"], "Adult only")["price_cents"]
    assert len(calls) == 1 and calls[0]["customer"] == "cus_T" and calls[0]["payment_method"] == "pm_T"
    assert calls[0]["amount_cents"] == price
    assert q("SELECT amount_cents, status FROM payments WHERE stripe_payment_intent_id = 'pi_waitlist_1'") == \
        [{"amount_cents": price, "status": "succeeded"}]
    assert entry_of(q, w["email"])["status"] == "converted"
    tick(app)
    assert len(calls) == 1                                                       # never charged twice


def test_a_refused_card_keeps_the_place_and_the_seat_goes_to_the_next_person(app, client, run, q, full_class,
                                                                            monkeypatch):
    s = full_class
    first = joined(client, s, s["pid"])
    second = joined(client, s, s["pid"])
    e1, e2 = entry_of(q, first["email"]), entry_of(q, second["email"])
    real = waitlist._charge
    monkeypatch.setattr(waitlist, "_charge", lambda o, total: (False, None, "Your card was declined.")
                        if o["email"] == first["email"] else real(o, total))
    free_a_seat(run, s["seats"][0])
    tick(app)
    e1 = entry_of(q, first["email"])
    assert (e1["status"], e1["card_problem"]) == ("card_declined", "Your card was declined.")
    assert q("SELECT status FROM waitlist_offers WHERE waitlist_entry_id = :e", e=e1["id"])[0]["status"] == "declined"
    notice = jobs(q, "waitlist_notice", e1["id"])[0]["payload"]
    assert notice["kind"] == "card_declined" and notice["url"].endswith(f"/waitlist/place/{e1['public_id']}")
    tick(app)
    assert entry_of(q, second["email"])["status"] == "converted"               # the next person got the seat
    assert not q("SELECT 1 FROM registrations WHERE attendee_email = :e AND status = 'confirmed'", e=first["email"])
    # They save another card and keep their place in line.
    page = f"/waitlist/place/{e1['public_id']}"
    assert "Was Refused" in text_of(client.get(page)) and "Save another card" in text_of(client.get(page))
    res = post(client, page, f"{page}/card", {})
    assert res.status_code == 303
    again = entry_of(q, first["email"])
    assert again["status"] == "waiting" and again["joined_at"] == e1["joined_at"] and not again["card_problem"]
    assert e2


def test_nobody_is_charged_inside_24_hours_and_the_list_closes(app, client, run, q):
    starts = datetime.now(timezone.utc) + timedelta(days=5)
    s = co_class(run, starts_at=starts)
    seats = [paid_seat(run, q, s["id"]) for _ in range(2)]
    pid = product(q, s["id"], "Adult only")["id"]
    w = joined(client, s, pid)
    entry = entry_of(q, w["email"])
    run("UPDATE sessions SET starts_at = now() + interval '20 hours', ends_at = now() + interval '24 hours' "
        "WHERE id = :s", s=s["id"])
    free_a_seat(run, seats[0])
    tick(app)
    assert not q("SELECT 1 FROM waitlist_offers WHERE waitlist_entry_id = :e", e=entry["id"])
    assert entry_of(q, w["email"])["status"] == "closed_no_seat"
    assert jobs(q, "waitlist_notice", entry["id"])[0]["payload"]["kind"] == "no_seat"
    assert not q("SELECT 1 FROM registrations WHERE attendee_email = :e", e=w["email"])


def test_the_list_closes_24_hours_before_class_at_the_latest(app):
    with app.app_context():
        with db.engine().connect() as conn:
            cfg = waitlist._settings(conn)
    tz = "America/New_York"
    early = datetime(2027, 3, 3, 12, 0, tzinfo=timezone.utc)          # Wednesday 7 AM class
    assert waitlist.cutoff(early, tz, "co_instructor", cfg) == early - timedelta(hours=24)   # 8 AM Tue is too late
    sat = datetime(2027, 3, 6, 14, 0, tzinfo=timezone.utc)             # Saturday 9 AM class
    assert waitlist.cutoff(sat, tz, "co_instructor", cfg) == datetime(2027, 3, 5, 13, 0, tzinfo=timezone.utc)
    for day in (7, 8):                                                  # Sunday and Monday classes
        start = datetime(2027, 3, day, 14, 0, tzinfo=timezone.utc)
        assert waitlist.cutoff(start, tz, "co_instructor", cfg) == datetime(2027, 3, 6, 13, 0, tzinfo=timezone.utc)
    night = datetime(2027, 3, 3, 23, 30, tzinfo=timezone.utc)          # pay links still wait for 8 AM
    assert waitlist.send_time(night, tz, cfg) == datetime(2027, 3, 4, 13, 0, tzinfo=timezone.utc)


def test_someone_who_got_the_course_meanwhile_is_skipped(app, client, run, q, full_class):
    s = full_class
    first = joined(client, s, s["pid"])
    second = joined(client, s, s["pid"])
    other = new_class(run, seats=4, starts_at=starts_of(q, s) - timedelta(days=60, minutes=9))
    run("""INSERT INTO registrations (order_id, session_id, product_id, attendee_first_name, attendee_last_name,
                                      attendee_email, unit_price_cents, status, confirmed_at)
           SELECT r.order_id, :s, r.product_id, 'Wren', 'Waiting', :e, r.unit_price_cents, 'confirmed', now()
             FROM registrations r WHERE r.id = :r""", s=other["id"], e=first["email"], r=s["seats"][0]["id"])
    free_a_seat(run, s["seats"][1])
    tick(app)
    tick(app)
    e1 = entry_of(q, first["email"])
    assert e1["status"] == "skipped" and "18 months" in e1["card_problem"]
    assert q("SELECT code FROM integration_issues WHERE entity_type = 'waitlist_entry' AND entity_id = :e",
             e=e1["id"]) == [{"code": "WAITLIST_SAME_COURSE"}]
    assert entry_of(q, second["email"])["status"] == "converted"


# --- Leaving, lapsing, staff ----------------------------------------------------------------

def test_students_leave_the_list_themselves(app, client, run, q, full_class):
    s = full_class
    w = joined(client, s, s["pid"])
    e = entry_of(q, w["email"])
    page = f"/waitlist/place/{e['public_id']}"
    res = post(client, page, f"{page}/leave", {})
    assert res.status_code == 302
    after = text_of(client.get(page))
    assert "Left the List" in after and "Nothing was charged" in after
    assert entry_of(q, w["email"])["status"] == "left"
    assert [j["payload"]["kind"] for j in jobs(q, "waitlist_notice", e["id"])] == ["left"]
    res = post(client, page, f"{page}/leave", {})
    assert "isn't on the waiting list any more" in text_of(client.get(page))
    assert join(client, s, s["pid"]).status_code == 303                          # they may join again
    assert q("SELECT count(*) AS n FROM waitlist_entries WHERE email = :e", e=w["email"])[0]["n"] == 2


def test_a_place_whose_card_is_never_saved_lapses(app, run, q, full_class):
    from app.integrations import checkout
    s = full_class
    with app.test_request_context():
        e = waitlist.join(s["public_id"], people=[checkout.Person("Lee", "Late", f"late-{uuid.uuid4().hex[:6]}@example.test")],
                          phone="+18045550100", product_id=s["pid"], sms_consent=False)
    assert q("SELECT status FROM waitlist_entries WHERE id = :e", e=e["id"])[0]["status"] == "card_pending"
    run("UPDATE waitlist_entries SET status_changed_at = now() - interval '2 hours' WHERE id = :e", e=e["id"])
    assert tick(app).get("lapsed") == 1
    assert q("SELECT status FROM waitlist_entries WHERE id = :e", e=e["id"])[0]["status"] == "card_abandoned"


def test_stripe_saving_the_card_starts_the_place_waiting(app, run, q, full_class, monkeypatch):
    from app.integrations import checkout, stripe_api
    s = full_class
    with app.test_request_context():
        e = waitlist.join(s["public_id"], people=[checkout.Person("Sam", "Stripe", f"sam-{uuid.uuid4().hex[:6]}@example.test")],
                          phone="+18045550100", product_id=s["pid"], sms_consent=True)
    monkeypatch.setattr(stripe_api, "setup_intent", lambda sid: {"id": sid, "customer": "cus_S", "payment_method": {
        "id": "pm_S", "card": {"brand": "visa", "last4": "1881"}}})
    event = {"type": "checkout.session.completed", "data": {"object": {
        "id": "cs_setup_1", "mode": "setup", "setup_intent": "seti_1", "customer": "cus_S", "livemode": False,
        "payment_status": "no_payment_required", "metadata": {"waitlist_entry": e["public_id"]}}}}
    with app.app_context():
        assert checkout.handle_event(event) == "processed"
    row = q("SELECT status, stripe_customer_id, saved_payment_method_id, saved_card_brand, saved_card_last4 "
            "FROM waitlist_entries WHERE id = :e", e=e["id"])[0]
    assert row == {"status": "waiting", "stripe_customer_id": "cus_S", "saved_payment_method_id": "pm_S",
                   "saved_card_brand": "visa", "saved_card_last4": "1881"}
    assert jobs(q, "sync_waitlist_entry", e["id"])


def test_a_place_without_a_card_still_gets_the_pay_link(app, client, sign_in, run, q, full_class):
    """Staff-added or imported places have no card: the old 2-hour pay link, then "Offer expired" and re-offer."""
    s = full_class
    ids = [run("""INSERT INTO waitlist_entries (session_id, preferred_product_id, first_name, last_name, email,
                                                phone_e164, party_size, joined_at)
                  VALUES (:s, :p, 'Pat', :l, :e, '+18045550199', 1, now() - make_interval(mins => :m)) RETURNING id""",
               s=s["id"], p=s["pid"], l=last, e=f"pat-{uuid.uuid4().hex[:6]}@example.test", m=m)[0]["id"]
           for last, m in (("Link", 20), ("Later", 10))]
    free_a_seat(run, s["seats"][0])
    with app.app_context():
        waitlist.offer_free_seats()
    run("UPDATE waitlist_offers SET send_after = now() WHERE status = 'queued'")
    tick(app)
    o1 = q("SELECT id, status, kind, public_id FROM waitlist_offers WHERE waitlist_entry_id = :e", e=ids[0])[0]
    assert (o1["status"], o1["kind"]) == ("sent", "pay_link")
    notice = jobs(q, "waitlist_notice", ids[0])[0]["payload"]
    assert notice["kind"] == "offer" and notice["url"].endswith(f"/waitlist/offer/{o1['public_id']}")
    run("UPDATE waitlist_offers SET expires_at = now() - interval '1 minute' WHERE id = :o", o=o1["id"])
    run("UPDATE seat_holds SET expires_at = now() - interval '1 minute' "
        "WHERE id = (SELECT seat_hold_id FROM waitlist_offers WHERE id = :o)", o=o1["id"])
    tick(app)
    run("UPDATE waitlist_offers SET send_after = now() WHERE status = 'queued'")
    tick(app)
    assert q("SELECT status FROM waitlist_entries WHERE id = :e", e=ids[0])[0]["status"] == "offer_expired"
    assert q("SELECT status FROM waitlist_offers WHERE waitlist_entry_id = :e", e=ids[1])[0]["status"] == "sent"
    sign_in("admin@example.test")
    page = f"/console/classes/{s['public_id']}"
    assert "Pat Link" in text_of(client.get(page))
    post(client, page, f"/console/waitlist/{ids[1]}/remove", {"why": "Booked another date"})
    assert q("SELECT status FROM waitlist_entries WHERE id = :e", e=ids[1])[0]["status"] == "removed"
    lists = text_of(client.get("/admin/waitlists"))
    assert "No card: gets a pay link" in lists or "Offer expired" in lists


def test_a_place_moves_to_another_date_without_typing_anything_again(app, client, run, q, full_class):
    """12/29 (Bre): "See other dates" works like a transfer - same details and card, off the old list."""
    s = full_class
    w = joined(client, s, s["pid"])
    e = entry_of(q, w["email"])
    near = starts_of(q, s)
    other_full = co_class(run, starts_at=near + timedelta(days=2, minutes=7))
    paid_seat(run, q, other_full["id"]), paid_seat(run, q, other_full["id"])
    open_class = new_class(run, seats=3, starts_at=near + timedelta(days=4, minutes=11))
    page = f"/waitlist/place/{e['public_id']}"
    assert f"{page}/other-dates" in text_of(client.get(page))
    listing = text_of(client.get(f"{page}/other-dates"))
    assert "Full: join its waiting list" in listing and "Seats available: book now" in listing
    # A full date: the place moves to that class's list with the same card; the old place leaves its list
    res = post(client, f"{page}/other-dates", f"{page}/other-dates", {"to": other_full["public_id"]})
    assert res.status_code == 302
    moved = q("SELECT * FROM waitlist_entries WHERE email = :e AND session_id = :s", e=w["email"], s=other_full["id"])[0]
    assert moved["status"] == "waiting" and moved["saved_card_last4"] == e["saved_card_last4"]
    assert moved["card_saved_at"] is not None and moved["phone_e164"] == e["phone_e164"]
    assert q("SELECT status FROM waitlist_entries WHERE id = :e", e=e["id"])[0]["status"] == "left"
    assert q("SELECT count(*) AS n FROM waitlist_entry_people WHERE waitlist_entry_id = :e", e=moved["id"])[0]["n"] == 1
    # A date with seats: the saved card is charged and the seat booked straight away
    page2 = f"/waitlist/place/{moved['public_id']}"
    res = post(client, f"{page2}/other-dates", f"{page2}/other-dates", {"to": open_class["public_id"]})
    assert res.status_code == 302
    reg = q("SELECT status, session_id, waitlist_entry_id FROM registrations WHERE attendee_email = :e", e=w["email"])[0]
    assert (reg["status"], reg["session_id"], reg["waitlist_entry_id"]) == ("confirmed", open_class["id"], moved["id"])
    assert q("SELECT status FROM waitlist_entries WHERE id = :e", e=moved["id"])[0]["status"] == "converted"
    assert "booked the new date" in text_of(client.get(page2))


def test_other_dates_leaves_out_dates_the_same_course_rule_refuses_and_the_place_stays(app, client, run, q, full_class):
    """12/29 (Christopher's test): a student who already had this course got dates offered, the move failed and the
    page said the place was kept while the place had been skipped. Now those dates aren't offered, the page says
    why, and the place stays on its list."""
    s = full_class
    w = joined(client, s, s["pid"])
    e = entry_of(q, w["email"])
    near = starts_of(q, s)
    open_class = new_class(run, seats=3, starts_at=near + timedelta(days=4, minutes=13))
    # The student already holds this course (a seat of theirs in it, within 18 months).
    run("UPDATE registrations SET attendee_email = :e WHERE id = :r", e=w["email"], r=s["seats"][0]["id"])
    page = f"/waitlist/place/{e['public_id']}"
    listing = text_of(client.get(f"{page}/other-dates"))
    assert "already has" in listing and "once every 18 months" in listing
    assert open_class["public_id"] not in listing          # within 18 months of the course they hold: not offered
    res = post(client, f"{page}/other-dates", f"{page}/other-dates", {"to": open_class["public_id"]})
    assert res.status_code in (200, 400)
    assert q("SELECT status FROM waitlist_entries WHERE id = :e", e=e["id"])[0]["status"] == "waiting"
    assert not q("SELECT 1 FROM registrations WHERE attendee_email = :e AND session_id = :s", e=w["email"],
                 s=open_class["id"])
    assert not q("SELECT 1 FROM team_alerts WHERE dedupe_key = :k", k=f"waitlist_skipped:{e['id']}")
