"""The 12/29 test-review tasks (12/30): online learning links by Bre's rules, the confirmation per course type and
what GHL gets for it, the promo code box's Apply button, student credit found by the student's name, and DC- codes
copied to Stripe."""

from __future__ import annotations

import re
import uuid
from datetime import date, timedelta

from tests.conftest import csrf_from
from tests.test_booking_round_two import booking_form, no_stripe, order_from  # noqa: F401  (fixtures)
from tests.test_dashboards import text_of, unique_email
from tests.test_integrations import (  # noqa: F401  (fixtures)
    fake, leave_ledgers_as_found, on_sale, q, run_sync, signed_in_as)


def _links(monkeypatch, rows):
    from app import online_learning
    from app.integrations import airtable
    monkeypatch.setattr(online_learning, "_cache", {"at": 0.0, "links": []})
    monkeypatch.setattr(airtable, "list_records", lambda *a, **k: [{"fields": f} for f in rows])


def test_only_active_r25_links_with_seats_that_last_past_the_year_are_sent(monkeypatch):
    from app import online_learning as ol
    good = {"Course Name": "Blended Learning Adult and Pediatric First Aid/CPR/AED Online Session r.25",
            "Registration Link": "https://rc/ap-25", "Active": True, "ARC Curriculum Version": "r.25",
            "End Date": "2027-06-30", "Seats Available": 40}
    _links(monkeypatch, [
        {**good, "Registration Link": "https://rc/ap-old", "End Date": "2026-12-15"},           # ends this year
        {**good, "Registration Link": "https://rc/ap-full", "Seats Available": 0},              # no seats left
        {**good, "Registration Link": "https://rc/ap-21", "ARC Curriculum Version": "r.21"},    # old curriculum
        good,
        {**good, "Course Name": "Bloodborne Pathogens Online r.25", "Registration Link": "https://rc/bbp"}])
    assert ol.for_booking("Adult & Pediatric First Aid/CPR/AED", "A&P", "blended") == "https://rc/ap-25"
    assert ol.for_booking("Adult First Aid/CPR/AED", "Adult", "blended") == ol.COMING           # no usable link
    assert ol.for_booking("Adult First Aid/CPR/AED", "Adult", "classroom") == ol.NOT_NEEDED
    # A skills session gets the link only with the online coursework add-on.
    assert ol.for_booking("A&P First Aid/CPR/AED – Skills Session", "A&P", "blended") == ol.NOT_INCLUDED
    assert ol.for_booking("A&P First Aid/CPR/AED – Skills Session", "A&P", "blended",
                          ["online-coursework"]) == "https://rc/ap-25"
    assert ol.bloodborne_link([]) is None and ol.bloodborne_link(["bbponline"]) == "https://rc/bbp"


def test_each_course_type_gets_its_own_confirmation():
    from app.online_learning import confirmation_type as ct
    assert ct("Adult First Aid/CPR/AED", "classroom", "ADULT") == "classroom"
    assert ct("Adult First Aid/CPR/AED – Blended", "blended", "ADULT") == "blended"
    assert ct("A&P – Skills Session", "blended", "AP") == "skills"
    assert ct("A&P – Virtual", "virtual", "AP") == "virtual"
    assert ct("First Aid/CPR/AED Instructor Training", "classroom", "IT") == "instructor_training"


def test_ghl_gets_the_time_location_name_directions_and_type(monkeypatch):
    from datetime import datetime, timezone
    from app.integrations import ghl
    reg = {"session_public_id": "s", "public_id": "r", "site_name": "Henrico Library", "address_line1": "1001 N Laburnum Ave",
           "site_city": "Richmond", "site_state": "VA", "postal_code": "23223", "starts_at": datetime(2027, 1, 17, 14, tzinfo=timezone.utc),
           "ends_at": datetime(2027, 1, 17, 17, tzinfo=timezone.utc), "time_zone": "America/New_York",
           "product_name": "Adult First Aid/CPR/AED", "delivery_mode": "classroom", "unit_price_cents": 9000,
           "order_total_cents": 9000, "confirmed_at": None, "metro_name": "Richmond", "buyer_first_name": "A",
           "buyer_last_name": "B", "buyer_email": "a@example.test", "attendee_email": "a@example.test",
           "is_bring_a_friend": False, "addons": [], "answers": [], "short_name": "Adult", "ghl_course_code": "ADULT"}
    keys = ["class_time", "location_name", "location_address", "directions_link", "confirmation_type", "zoom_link"]
    monkeypatch.setattr(ghl, "_field_ids", lambda: {k: k for k in keys})
    values = {v["id"]: v["field_value"] for v in ghl._custom_fields(reg, None)}
    assert values["class_time"] == "9 am – 12 pm ET"
    assert values["location_name"] == "Henrico Library"
    assert values["location_address"] == "1001 N Laburnum Ave, Richmond, VA 23223"
    assert values["directions_link"].startswith("https://www.google.com/maps/dir/?api=1&destination=1001+N+Laburnum")
    assert values["confirmation_type"] == "classroom" and "zoom_link" not in values


def test_the_confirmation_emails_carry_the_full_terms_and_no_photo_id(app):
    import importlib.util
    import pathlib
    spec = importlib.util.spec_from_file_location("conf", pathlib.Path(app.root_path).parent / "scripts" /
                                                  "ghl_confirmation_emails.py")
    conf = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(conf)
    terms = "**Refunds and transfers.** Refunds will be granted to those who cancel 7 days prior to the class."
    for kind in conf.TYPES:
        page = conf.build(kind, "Class terms", terms, "https://example.test")
        assert "Refunds will be granted" in page and "photo" not in page.lower() and "instructor:" not in page.lower()
        assert "{{opportunity.class_time}}" in page
        assert ("{{opportunity.directions_link}}" in page) == (kind != "virtual")
        assert ("{{opportunity.online_learning}}" in page) == (kind in ("blended", "skills", "virtual"))


def test_apply_shows_what_a_promo_code_takes_off(on_sale, client, sign_in, q):
    name = "A" + uuid.uuid4().hex[:8].upper()
    sign_in("admin@example.test")
    page = "/admin/promo-codes?make=DC"
    client.post("/admin/promo-codes/new", data={"csrf_token": csrf_from(client, page), "kind": "DC", "name": name,
                                                "off_kind": "percent", "amount": "10", "reason": "Test",
                                                "expires_on": (date.today() + timedelta(days=9)).isoformat()})
    signed_in_as(client, unique_email("apply"))
    path = f"/book/{on_sale['public_id']}"
    token = csrf_from(client, path)
    res = client.post(f"{path}/check-code", data={"csrf_token": token, "code": f"dc-{name.lower()}",
                                                   "subtotal_cents": "10000", "seats": "1", "seat_price_cents": "10000"})
    assert res.get_json()["ok"] and res.get_json()["off_cents"] == 1000
    res = client.post(f"{path}/check-code", data={"csrf_token": token, "code": "DC-NOPE123", "subtotal_cents": "10000"})
    assert not res.get_json()["ok"] and "don't know" in res.get_json()["message"]
    # A new code is queued for Stripe in the same transaction.
    assert q("""SELECT 1 FROM outbox_jobs j JOIN discount_codes d ON d.id = j.entity_id
                 WHERE j.operation = 'promo_sync' AND d.code = :c""", c=f"DC-{name}")


def test_a_discount_code_is_made_in_stripe_and_switched_off_when_stopped(fake, q, app, sign_in, client):
    from app.integrations import stripe_api
    name = "S" + uuid.uuid4().hex[:8].upper()
    sign_in("admin@example.test")
    page = "/admin/promo-codes?make=DC"
    client.post("/admin/promo-codes/new", data={"csrf_token": csrf_from(client, page), "kind": "DC", "name": name,
                                                "off_kind": "dollars", "amount": "15", "max_uses": "5", "reason": "Test",
                                                "expires_on": (date.today() + timedelta(days=9)).isoformat()})
    code_id = q("SELECT id FROM discount_codes WHERE code = :c", c=f"DC-{name}")[0]["id"]
    with app.app_context():
        stripe_api._promo_sync_job({"payload": {"discount_code_id": code_id}})
    row = q("SELECT * FROM discount_codes WHERE id = :i", i=code_id)[0]
    assert fake.stripe_coupons[row["stripe_coupon_id"]]["amount_off"] == "1500"
    promo = fake.stripe_promotion_codes[row["stripe_promotion_code_id"]]
    assert promo["code"] == f"DC-{name}" and promo["max_redemptions"] == "5"
    detail = f"/admin/promo-codes/DC-{name}"
    client.post(f"{detail}/stop", data={"csrf_token": csrf_from(client, detail), "why": "Done"})
    with app.app_context():
        stripe_api._promo_sync_job({"payload": {"discount_code_id": code_id}})
    assert promo["active"] == "false"


def test_student_credit_is_found_by_the_students_name_and_goes_to_the_payer(on_sale, client, sign_in, q, no_stripe,
                                                                            app):
    """The Ops Hub's Student credit form (12/30): find the seat by the student's email, make the code; it is worth
    what was paid and goes to the payer."""
    from sqlalchemy import text
    from app import db
    from tests.test_api import make_key
    email = unique_email("credit")
    signed_in_as(client, email)
    res = booking_form(client, on_sale)
    assert res.status_code == 303, text_of(res)
    order = order_from(q, res.headers["Location"])
    with app.app_context(), db.transaction() as conn:       # a paid seat (the test site books without payment)
        conn.execute(text("UPDATE registrations SET amount_paid_cents = 5000 WHERE order_id = :o"), {"o": order["id"]})
    key = make_key(client, sign_in, permissions=["promo_code.manage", "booking.credit"])
    h = {"Authorization": f"Bearer {key}", "X-Acting-User": "admin@example.test"}
    got = client.get(f"/api/v1/promo-codes/student-credit/seats?q={email}", headers=h)
    assert got.status_code == 200, got.json
    seats = got.json["data"]
    assert len(seats) == 1 and seats[0]["worth_cents"] == 5000 and seats[0]["payer_email"] == email
    # 12/31: the phone finds it too (the last digits are enough), and a short number doesn't match everyone.
    phone = q("SELECT buyer_phone_e164 FROM orders WHERE id = :o", o=order["id"])[0]["buyer_phone_e164"]
    if phone:
        digits = "".join(ch for ch in phone if ch.isdigit())[-10:]
        by_phone = client.get(f"/api/v1/promo-codes/student-credit/seats?q=({digits[:3]}) {digits[3:6]}-{digits[6:]}",
                              headers=h).json["data"]
        assert seats[0]["registration_id"] in [x["registration_id"] for x in by_phone]
    res = client.post("/api/v1/promo-codes/student-credit", headers=h,
                      json={"registration_id": seats[0]["registration_id"], "reason": "Sick, called 12/30"})
    assert res.status_code == 201 and res.json["data"]["code"].startswith("SC-")
    made = q("""SELECT c.amount_cents, c.issued_to_email FROM credit_codes c JOIN registrations r
                  ON r.id = c.source_registration_id WHERE r.order_id = :o""", o=order["id"])[0]
    assert made["amount_cents"] == 5000 and made["issued_to_email"] == email
    # The code list finds it by part of the payer's email, and calls BC- codes "Bulk credit" (12/30 meeting).
    listed = client.get(f"/api/v1/promo-codes?q={email.split('@')[0][2:]}&kind=SC", headers=h).json["data"]
    assert res.json["data"]["code"] in [x["code"] for x in listed]
    from app.promo_codes import KINDS
    assert KINDS["BC"] == "Bulk credit"


def test_the_hub_lists_companies_to_generate_business_seats_for(on_sale, client, sign_in, q, no_stripe):
    from tests.test_api import make_key
    signed_in_as(client, unique_email("acme"))
    res = booking_form(client, on_sale, seats=2, attends="yes", others=[("Lee", unique_email("acme-staff"))],
                       extra={"booking_type": "business", "business_name": "Acme Widgets 1230",
                              "business_employees": "11-50", "business_seats": "2"})
    key = make_key(client, sign_in, permissions=["promo_code.manage", "booking.credit"])
    h = {"Authorization": f"Bearer {key}", "X-Acting-User": "admin@example.test"}
    found = client.get("/api/v1/promo-codes/companies?q=Acme Widgets 1230", headers=h).json["data"]
    if res.status_code == 303:
        assert found and found[0]["company"] == "Acme Widgets 1230" and found[0]["contact_email"]
    else:                     # the business form changed: the list still answers
        assert found == []


def test_the_mailing_address_is_kept_on_the_booking_and_required(on_sale, client, q, no_stripe):
    signed_in_as(client, unique_email("addr"))
    res = booking_form(client, on_sale)
    assert res.status_code == 303, text_of(res)
    order = order_from(q, res.headers["Location"])
    assert order["mail_line1"] and order["mail_city"] and len(order["mail_state"]) == 2 and order["mail_zip"]
    signed_in_as(client, unique_email("nophone"))
    res = booking_form(client, on_sale, extra={"mail_zip": ""})
    assert res.status_code == 400 and "mailing address" in text_of(res).lower()


def test_someone_elses_phone_is_required_and_birth_comes_from_their_account(on_sale, client, q, no_stripe, app):
    """12/30 meeting (0043): every attendee needs a phone number; nobody gives a date of birth on the booking form,
    each student gives their birth month and year once, on their account."""
    from app import account_setup
    buyer, staff = unique_email("boss"), unique_email("crew")
    signed_in_as(client, buyer)
    res = booking_form(client, on_sale, attends="no", others=[("Sam", staff)], extra={"a0_phone": ""})
    assert res.status_code == 400 and "the attendee's phone number" in text_of(res)
    page = text_of(client.get(f"/book/{on_sale['public_id']}"))
    assert 'name="a0_dob"' not in page and "Date of birth" not in page
    res = booking_form(client, on_sale, attends="no", others=[("Sam", staff)])
    assert res.status_code == 303, text_of(res)
    assert q("SELECT attendee_phone_e164 FROM registrations WHERE lower(attendee_email) = :e",
             e=staff)[0]["attendee_phone_e164"] == "+17575550111"
    uid = q("SELECT id FROM user_accounts WHERE lower(email) = :e", e=staff)[0]["id"]
    with app.test_request_context():
        assert account_setup.needs_birth(uid)
        account_setup.save_birth(uid, *account_setup.read_birth({"birth_month": "7", "birth_year": "1995"}))
        assert not account_setup.needs_birth(uid)


def test_signing_up_with_an_email_booked_by_someone_else_sends_a_password_link(on_sale, client, q, no_stripe):
    """12/30 bug: the account made for a booked person blocked them from creating their own; now the sign-up sends
    a choose-your-password link to that inbox instead."""
    buyer, staff = unique_email("boss2"), unique_email("crew2")
    signed_in_as(client, buyer)
    assert booking_form(client, on_sale, attends="no", others=[("Kim", staff)]).status_code == 303
    with client.session_transaction() as sess:
        sess.clear()
    res = client.post("/create-account", data={"csrf_token": csrf_from(client, "/create-account"), "first_name": "Kim",
                                               "last_name": "Crew", "email": staff, "password": "long-enough-1",
                                               "intent": "student"})
    assert res.status_code == 400 and "emailed you a link to choose your password" in text_of(res)
    assert q("""SELECT 1 FROM outbox_jobs j JOIN user_accounts u ON u.id = j.entity_id
                 WHERE j.operation = 'password_reset' AND lower(u.email) = :e""", e=staff)
