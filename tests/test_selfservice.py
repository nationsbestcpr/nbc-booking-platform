"""What students do with their own bookings (12/16 decisions), on the test site without Stripe:

  * move a seat themselves to a class of the same course and price nearby over the next two weeks, once per seat,
    never inside 24 hours; a class NBC cancelled can always be moved, for free;
  * turn a seat into a credit code worth what it paid, emailed to them (and a friend), usable by anyone at checkout;
  * the certificate link the Ops Hub records, and the delay notice when it's late;
  * the waiting list's "enrolled" email carries the booking's details (it is that person's confirmation);
  * the class search other websites can show in a frame, with no seats-left count.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app import db, refunds, selfservice
from tests.conftest import csrf_from
from tests.test_desk import jobs, leave_the_demo_as_found, new_class, paid_seat, post, product, q, run, text_of  # noqa: F401
from tests.test_api import api, make_key  # noqa: F401  (fixture)
from tests.test_waitlist import student


@pytest.fixture(autouse=True)
def out_of_the_way(app):
    """These tests need classes in the next few days. Afterwards (closed by leave_the_demo_as_found) they're moved far
    into the future, past every other test's classes, so on a reused test database they don't come before the demo
    classes in the console's lists (soonest first) that other tests read."""
    with app.app_context(), db.engine().connect() as conn:
        started = conn.execute(text("SELECT now()")).scalar()
    yield
    with app.app_context(), db.transaction() as conn:
        conn.execute(text("""UPDATE sessions SET starts_at = starts_at + interval '60 years',
                                    ends_at = ends_at + interval '60 years'
                              WHERE created_at >= :t AND starts_at < now() + interval '60 days'"""), {"t": started})


@pytest.fixture(autouse=True)
def student_credits_on(app):
    """0039 pauses students' credits (Phase 2); these tests cover the feature itself, so it's on for them."""
    from sqlalchemy import text as _t
    from app import db as _db
    with app.app_context(), _db.transaction() as conn:
        conn.execute(_t("UPDATE app_settings SET value = 'true' WHERE key = 'self_service_credit_enabled'"))
    yield
    with app.app_context(), _db.transaction() as conn:
        conn.execute(_t("UPDATE app_settings SET value = 'false' WHERE key = 'self_service_credit_enabled'"))



def soon(days: float) -> datetime:
    return datetime.now(timezone.utc) + timedelta(days=days)


def my_seat(client, run, q, session_id: int) -> dict:
    """A new student account (signed in) with a paid seat it booked for itself."""
    email = student(client)
    seat = paid_seat(run, q, session_id)
    run("UPDATE orders SET buyer_email = :e, buyer_user_id = (SELECT id FROM user_accounts WHERE email = :e) "
        "WHERE id = :o", e=email, o=seat["order_id"])
    run("UPDATE registrations SET attendee_email = :e WHERE id = :r", e=email, r=seat["id"])
    return {**seat, "email": email}


# --- Moving a seat ------------------------------------------------------------------------------------------------

def test_a_student_moves_their_seat_to_a_class_nearby_once(client, run, q):
    a, b = new_class(run, seats=3, starts_at=soon(4)), new_class(run, seats=3, starts_at=soon(6))
    far = new_class(run, seats=3, starts_at=soon(30))                     # past the two weeks: not offered
    seat = my_seat(client, run, q, a["id"])
    page = text_of(client.get(f"/my/bookings/{seat['public_id']}/change"))
    assert b["public_id"] in page and far["public_id"] not in page and "Move my seat" in page

    res = post(client, f"/my/bookings/{seat['public_id']}/change", f"/my/bookings/{seat['public_id']}/move",
               {"to": b["public_id"]})
    assert res.status_code == 302, text_of(res)
    moved = q("SELECT session_id, status FROM registrations WHERE id = :r", r=seat["id"])[0]
    assert moved == {"session_id": b["id"], "status": "confirmed"}
    t = q("SELECT via, reason, fee_cents, performed_by_user_id FROM registration_transfers WHERE registration_id = :r",
          r=seat["id"])
    assert len(t) == 1 and t[0]["via"] == "customer_link" and t[0]["reason"] == "customer_request" \
        and t[0]["fee_cents"] == 0 and t[0]["performed_by_user_id"]
    assert jobs(q, "move_registration", seat["id"])                # GHL: new date and place, "class changed" email
    assert q("SELECT 1 FROM audit_log WHERE action = 'booking.self_transfer' AND entity_id = :r", r=seat["id"])

    again = text_of(client.get(f"/my/bookings/{seat['public_id']}/change"))
    assert "already moved this seat yourself" in again


def test_no_move_within_24_hours_and_instructor_training_goes_to_the_team(client, run, q):
    run("UPDATE app_settings SET value = '0' WHERE key = 'checkout_online_close_hours'")   # 0037: booked earlier
    a, b = new_class(run, seats=3, starts_at=soon(0.5)), new_class(run, seats=3, starts_at=soon(5))
    seat = my_seat(client, run, q, a["id"])
    assert "within 24 hours" in text_of(client.get(f"/my/bookings/{seat['public_id']}/change"))
    res = post(client, f"/my/bookings/{seat['public_id']}/change", f"/my/bookings/{seat['public_id']}/move",
               {"to": b["public_id"]})
    assert res.status_code == 400
    assert q("SELECT session_id FROM registrations WHERE id = :r", r=seat["id"])[0]["session_id"] == a["id"]
    run("UPDATE app_settings SET value = '5' WHERE key = 'checkout_online_close_hours'")


def test_a_class_nbc_cancelled_can_always_be_moved_and_doesnt_count(client, run, q):
    a, b, c = (new_class(run, seats=3, starts_at=soon(d)) for d in (3, 5, 7))
    seat = my_seat(client, run, q, a["id"])
    run("UPDATE sessions SET status = 'cancelled', cancelled_at = now() WHERE id = :s", s=a["id"])
    run("UPDATE registrations SET status = 'displaced' WHERE id = :r", r=seat["id"])
    assert "Pick a new class" in text_of(client.get(f"/my/bookings/{seat['public_id']}"))
    res = post(client, f"/my/bookings/{seat['public_id']}/change", f"/my/bookings/{seat['public_id']}/move",
               {"to": b["public_id"]})
    assert res.status_code == 302, text_of(res)
    assert q("SELECT reason FROM registration_transfers WHERE registration_id = :r", r=seat["id"])[0]["reason"] \
        == "class_cancelled"
    # The free move after a cancellation leaves the student's own move.
    res = post(client, f"/my/bookings/{seat['public_id']}/change", f"/my/bookings/{seat['public_id']}/move",
               {"to": c["public_id"]})
    assert res.status_code == 302, text_of(res)


def test_only_same_price_classes_with_a_seat_are_offered(client, run, q):
    a = new_class(run, seats=3, starts_at=soon(3))
    pricier, full = new_class(run, seats=3, starts_at=soon(4)), new_class(run, seats=1, starts_at=soon(5))
    run("UPDATE session_products SET price_cents = price_cents + 1000 WHERE session_id = :s", s=pricier["id"])
    paid_seat(run, q, full["id"])
    seat = my_seat(client, run, q, a["id"])
    page = text_of(client.get(f"/my/bookings/{seat['public_id']}/change"))
    assert pricier["public_id"] not in page and full["public_id"] not in page


# --- Credit codes -------------------------------------------------------------------------------------------------

def test_a_seat_becomes_a_credit_code_that_pays_for_another_booking(app, client, run, q):
    a, b = new_class(run, seats=3, starts_at=soon(4)), new_class(run, seats=3, starts_at=soon(8))
    seat = my_seat(client, run, q, a["id"])
    price = product(q, a["id"], "Adult only")["price_cents"]
    page = f"/my/bookings/{seat['public_id']}/change"
    res = post(client, page, f"/my/bookings/{seat['public_id']}/credit", {"gift_email": ""})
    assert res.status_code == 400 and "Tick the box" in text_of(res)
    res = post(client, page, f"/my/bookings/{seat['public_id']}/credit",
               {"confirm": "yes", "gift_email": "friend-" + uuid.uuid4().hex[:6] + "@example.test"})
    assert res.status_code == 302, text_of(res)
    r = q("SELECT status, cancel_reason_code FROM registrations WHERE id = :r", r=seat["id"])[0]
    assert r == {"status": "cancelled", "cancel_reason_code": "credit"}
    c = q("SELECT * FROM credit_codes WHERE source_registration_id = :r", r=seat["id"])[0]
    assert c["amount_cents"] == c["balance_cents"] == price and c["issued_to_email"] == seat["email"]
    assert selfservice.CODE_RE.match(c["code"]) and c["gift_email"]
    kinds = sorted(j["payload"]["kind"] for j in jobs(q, "credit_notice", c["id"]))
    assert kinds == ["gift", "issued"]
    assert jobs(q, "sync_registration", seat["id"])                 # GHL: the opportunity goes to Cancelled
    with app.app_context():
        assert refunds.refundable(db.connection(), seat["id"], lock=False)["left"] == 0   # no refund on top

    home = text_of(client.get("/my"))
    assert c["code"] in home and "Ready to use" in home

    # The code pays for a new seat in full: booked at once, nothing to pay, the code used up.
    pid = product(q, b["id"], "Adult only")["id"]
    form = f"/book/{b['public_id']}"
    res = client.post(form, data={"csrf_token": csrf_from(client, form), "product_id": str(pid), "seats": "1",
                                  "buyer_first_name": "Wren", "buyer_last_name": "Waiting", "buyer_attends": "yes",
                                  "buyer_phone": "(804) 555-0100", "mail_line1": "100 Main St", "mail_city": "Richmond", "mail_state": "VA", "mail_zip": "23219", "agree_terms": "yes", "agree_online": "yes",
                                  "a0_dob": "1990-04-02", "credit_code": c["code"].lower().replace("-", " ")})
    assert res.status_code == 303, text_of(res)
    order = q("""SELECT o.status, o.discount_cents, o.total_cents FROM orders o
                  JOIN credit_redemptions d ON d.order_id = o.id WHERE d.credit_code_id = :c""", c=c["id"])[0]
    assert order == {"status": "paid", "discount_cents": price, "total_cents": 0}
    after = q("SELECT balance_cents, status FROM credit_codes WHERE id = :c", c=c["id"])[0]
    assert after == {"balance_cents": 0, "status": "used"}

    # A used-up code is refused with a plain message.
    res = client.post(form, data={"csrf_token": csrf_from(client, form), "product_id": str(pid), "seats": "1",
                                  "buyer_first_name": "Wren", "buyer_last_name": "Waiting", "buyer_attends": "no",
                                  "a0_first": "Al", "a0_last": "Other", "a0_email": f"al-{uuid.uuid4().hex[:6]}@example.test",
                                  "a0_dob": "1990-01-01", "a0_phone": "(804) 555-0177",
                                  "buyer_phone": "(804) 555-0100", "mail_line1": "100 Main St", "mail_city": "Richmond", "mail_state": "VA", "mail_zip": "23219", "agree_terms": "yes", "agree_online": "yes",
                                  "credit_code": c["code"]})
    assert res.status_code == 400 and "used up" in text_of(res)


def test_only_the_payer_can_turn_a_seat_into_credit(client, sign_in, run, q):
    a = new_class(run, seats=3, starts_at=soon(4))
    email = student(client)
    seat = paid_seat(run, q, a["id"])                # paid by someone else, for this student
    run("UPDATE registrations SET attendee_email = :e WHERE id = :r", e=email, r=seat["id"])
    run("UPDATE user_accounts SET email_verified_at = now() WHERE email = :e", e=email)
    sign_in(email, "long-enough-1")
    page = text_of(client.get(f"/my/bookings/{seat['public_id']}/change"))
    assert "Only the person who paid for this seat" in page
    res = post(client, f"/my/bookings/{seat['public_id']}/change", f"/my/bookings/{seat['public_id']}/credit",
               {"confirm": "yes"})
    assert res.status_code == 403
    assert not q("SELECT 1 FROM credit_codes WHERE source_registration_id = :r", r=seat["id"])


def test_customer_service_turns_a_seat_into_credit_through_the_api(client, sign_in, api, run, q):
    a = new_class(run, seats=3, starts_at=soon(2))
    seat = paid_seat(run, q, a["id"])
    key = make_key(client, sign_in, permissions=["booking.credit"])
    who = "manager@example.test"
    preview = api("GET", f"/bookings/{seat['public_id']}/credit-preview", key, who).get_json()["data"]
    assert preview["allowed"] and preview["amount_cents"] > 0
    assert api("POST", f"/bookings/{seat['public_id']}/credit", key, "viewer@example.test").status_code == 403
    res = api("POST", f"/bookings/{seat['public_id']}/credit", key, who, json={"note": "Customer asked on the phone"})
    assert res.status_code == 201, res.get_json()
    code = res.get_json()["data"]["code"]
    found = api("GET", f"/credits?code={code}", key, who).get_json()["data"]
    assert found[0]["issued_to_email"] == seat["attendee_email"] and found[0]["via"] == "staff"


def test_unused_credits_get_a_reminder(app, run, q):
    a = new_class(run, seats=3, starts_at=soon(4))
    seat = paid_seat(run, q, a["id"])
    run("UPDATE registrations SET status = 'cancelled', cancelled_at = now(), cancel_reason_code = 'credit' "
        "WHERE id = :r", r=seat["id"])
    code = selfservice.new_code()
    run("""INSERT INTO credit_codes (code, amount_cents, balance_cents, source_registration_id, issued_to_first_name,
                                     issued_to_email, via, expires_at, livemode, created_at)
           VALUES (:c, 100, 100, :r, 'Desk', :e, 'student', now() + interval '300 days', false,
                   now() - interval '40 days')""", c=code, r=seat["id"], e=seat["attendee_email"])
    cid = q("SELECT id FROM credit_codes WHERE code = :c", c=code)[0]["id"]
    with app.app_context():
        selfservice.remind_credits()
    assert [j["payload"]["kind"] for j in jobs(q, "credit_notice", cid)] == ["reminder"]


# --- Certificates -------------------------------------------------------------------------------------------------

def test_the_certificate_link_shows_and_a_late_one_gets_a_delay_notice(client, sign_in, api, run, q):
    key = make_key(client, sign_in, permissions=["certificate.record"])
    a = new_class(run, seats=3, starts_at=soon(4))
    seat = my_seat(client, run, q, a["id"])
    run("""UPDATE sessions SET starts_at = now() - interval '2 days', ends_at = now() - interval '47 hours'
            WHERE id = :s""", s=a["id"])
    run("UPDATE registrations SET status = 'completed', completed_at = now() - interval '47 hours' WHERE id = :r",
        r=seat["id"])
    page = text_of(client.get(f"/my/bookings/{seat['public_id']}"))
    assert "taking longer than usual" in page

    who = "manager@example.test"
    bad = api("PUT", f"/bookings/{seat['public_id']}/certificate", key, who, json={"url": "http://not-secure"})
    assert bad.status_code == 400
    res = api("PUT", f"/bookings/{seat['public_id']}/certificate", key, who,
              json={"url": "https://www.redcross.org/take-a-class/digital-certificate/example"})
    assert res.status_code == 200 and res.get_json()["data"]["changed"]
    page = text_of(client.get(f"/my/bookings/{seat['public_id']}"))
    assert "Open my certificate" in page and "taking longer" not in page
    bulk = api("POST", "/certificates", key, who, json={"certificates": [
        {"booking_id": seat["public_id"], "url": "https://www.redcross.org/take-a-class/digital-certificate/example"},
        {"booking_id": str(uuid.uuid4()), "url": "https://x.example/1"}]}).get_json()["data"]
    assert bulk["changed"] == 0 and len(bulk["unknown"]) == 1


# --- Waiting list: the "enrolled" email is the confirmation --------------------------------------------------------

def test_the_enrolled_email_carries_the_class_details(app, run, q, monkeypatch):
    from app.integrations import ghl
    a = new_class(run, seats=3, starts_at=soon(9))
    seat = paid_seat(run, q, a["id"])
    sent: dict = {}
    monkeypatch.setattr(ghl, "_field_ids", lambda: {"contact_class_details": "f1", "contact_booking_link": "f2"})
    monkeypatch.setattr(ghl, "set_contact_fields", lambda cid, values: sent.update(values))
    with app.app_context():
        reg = ghl._registration(seat["id"])
        ghl._booking_details("contact-1", [reg], paid_cents=reg["amount_paid_cents"])
    assert reg["product_name"] in sent["contact_class_details"]
    assert "For: Desk Test" in sent["contact_class_details"] and "Paid: $" in sent["contact_class_details"]
    assert sent["contact_booking_link"].endswith(f"/my/bookings/{seat['public_id']}")


# --- The class search on other websites ----------------------------------------------------------------------------

def test_the_class_search_can_be_framed_and_shows_no_seat_counts(client):
    res = client.get("/classes/embed")
    page = text_of(res)
    assert res.status_code == 200 and "frame-ancestors" in res.headers["Content-Security-Policy"]
    assert "seats left" not in page and 'target="_blank"' in page and "nbc-class-search-height" in page
    assert "<header" not in page                      # no site header or footer inside the frame


def test_a_partial_credit_becomes_a_one_time_stripe_coupon(app, monkeypatch):
    from app.integrations import stripe_api
    calls = []
    monkeypatch.setattr(stripe_api, "_call", lambda method, path, data=None, **kw:
                        calls.append((path, dict(data))) or {"id": "coupon_1" if path == "coupons" else "cs_1"})
    with app.app_context():
        stripe_api.create_checkout_session(order_public_id="o-1", hold_public_id="h-1", customer_email="a@b.test",
                                           line_items=[{"name": "Class", "unit_amount_cents": 10800, "quantity": 1}],
                                           expires_at=1, success_url="s", cancel_url="c", credit_cents=4000,
                                           credit_label="Credit NBC-AAAA-BBBB")
    (p1, coupon), (p2, page) = calls
    assert p1 == "coupons" and coupon["amount_off"] == "4000" and coupon["max_redemptions"] == "1"
    assert p2 == "checkout/sessions" and page["discounts[0][coupon]"] == "coupon_1"
    assert page["allow_promotion_codes"] == "false"          # Stripe can't take a code on top of the coupon
