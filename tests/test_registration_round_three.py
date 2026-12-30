"""12/29 meeting (Bre, Jennifer): individual or business bookings, Bring a Friend for up to two friends at $75,
required phone, date of birth and terms, credits paused, the 5-hour online cutoff, Enrollware's questions."""
from __future__ import annotations

import pytest

import re

from tests.conftest import csrf_from
from tests.test_booking_round_two import booking_form, no_stripe, order_from, setting  # noqa: F401  (fixtures)
from tests.test_dashboards import text_of, unique_email
from tests.test_integrations import (  # noqa: F401  (fixtures)
    fake, leave_ledgers_as_found, on_sale, on_sale_product, q, run_sync, signed_in_as)


def test_individual_is_one_seat_and_business_asks_for_its_details(fake, on_sale, client, q, no_stripe):
    signed_in_as(client, unique_email("ind"))
    page = text_of(client.get(f"/book/{on_sale['public_id']}?seats=4"))
    assert "Individual" in page and "Business" in page
    assert 'name="seats" value="1"' in page and "Seat 2" not in page                 # an individual: one seat
    assert "Promo code" in page and "press Apply to see your new total" in page
    assert "charge the difference" not in page
    assert "held for 15 minutes" in open("app/templates/public/book.html").read()   # 12/29 review: keep the hold note
    assert "photo ID" not in page
    assert "The attendee's. Instructors see" not in page
    biz = text_of(client.get(f"/book/{on_sale['public_id']}?as=business&seats=1"))
    assert "Your business" in biz and "Seat 2" in biz and "Bring a friend" not in biz   # at least two seats
    res = booking_form(client, on_sale, seats=2, others=[("Ann", unique_email("ann"))],
                       extra={"business_name": ""})
    assert res.status_code == 400 and "business's name" in text_of(res)
    res = booking_form(client, on_sale, seats=2, others=[("Ann", unique_email("ann"))],
                       extra={"business_name": "Acme Daycare", "business_website": "https://acme.example",
                              "business_employees": "11-50"})
    assert res.status_code == 303
    order = order_from(q, res.headers["Location"])
    assert order["booking_type"] == "business" and order["business_name"] == "Acme Daycare"
    assert order["business_employees"] == "11-50" and order["terms_version_id"]


def test_phone_birth_date_and_terms_are_required(fake, on_sale, client, no_stripe):
    signed_in_as(client, unique_email("req"))
    for missing, says in (("buyer_phone", "mobile phone"), ("agree_terms", "agree to the terms"),
                          ("mail_zip", "mailing address")):
        res = booking_form(client, on_sale, extra={missing: ""})
        assert res.status_code == 400 and says in text_of(res), missing
    res = client.get("/book/terms/class")
    assert res.status_code == 200 and "terms" in text_of(res).lower()


def test_two_friends_at_the_friend_price_with_their_phones_and_no_birth_dates(fake, on_sale, client, q, setting,
                                                                               no_stripe):
    setting("bring_a_friend_price_cents", 7500)
    signed_in_as(client, unique_email("me"))
    page = text_of(client.get(f"/book/{on_sale['public_id']}"))
    assert "Bring a friend" not in page                                          # not on the seat screen
    res = booking_form(client, on_sale)
    assert res.status_code == 303
    order = order_from(q, res.headers["Location"])
    done = text_of(client.get(res.headers["Location"]))
    assert "up to 2 friends" in done and "$75" in done and "Directions" in done and "photo ID" not in done
    path = f"/book/{on_sale['public_id']}/friend?order={order['public_id']}"
    pals = [unique_email("pal1"), unique_email("pal2")]
    data = {"csrf_token": csrf_from(client, path), "order": str(order["public_id"]), "friends": "2",
            "product_id": order_product(q, order)}
    for k, email in enumerate(pals):
        data.update({f"a{k}_first": f"Pal{k}", f"a{k}_last": "Friend", f"a{k}_email": email})
    # 12/30 meeting: every friend needs a phone number, and a bad one is refused.
    data.update({"a0_phone": "12", "a1_phone": "(757) 555-0142"})
    res = client.post(f"/book/{on_sale['public_id']}/friend", data=data)
    assert res.status_code == 400 and "check the phone number" in text_of(res)
    data.update({"a0_phone": "(757) 555-0141", "a1_phone": ""})
    res = client.post(f"/book/{on_sale['public_id']}/friend", data=data)
    assert res.status_code == 400 and "phone number" in text_of(res)
    data.update({"a0_phone": "(757) 555-0141", "a1_phone": "(757) 555-0142"})
    res = client.post(f"/book/{on_sale['public_id']}/friend", data=data)
    assert res.status_code == 303, text_of(res)
    friends = q("""SELECT r.* FROM registrations r JOIN orders o ON o.id = r.order_id
                    WHERE o.parent_order_id = :o AND r.is_bring_a_friend ORDER BY r.id""", o=order["id"])
    assert [f["attendee_email"] for f in friends] == pals
    assert [(f["unit_price_cents"] - f["discount_cents"], f["attendee_birth_date"]) for f in friends] == [(7500, None)] * 2
    assert friends[0]["attendee_phone_e164"] == "+17575550141"
    done = text_of(client.get(f"/book/done?order={order['public_id']}"))
    assert "Add a friend" not in done                                            # two friends already


def order_product(q, order) -> str:
    return str(q("SELECT product_id FROM registrations WHERE order_id = :o LIMIT 1", o=order["id"])[0]["product_id"])


def book_friend(client, q, on_sale, email, phone="(757) 555-0150"):
    res = booking_form(client, on_sale)
    assert res.status_code == 303
    order = order_from(q, res.headers["Location"])
    path = f"/book/{on_sale['public_id']}/friend?order={order['public_id']}"
    return client.post(f"/book/{on_sale['public_id']}/friend", data={
        "csrf_token": csrf_from(client, path), "order": str(order["public_id"]), "friends": "1",
        "product_id": order_product(q, order), "a0_first": "Pal", "a0_last": "Friend", "a0_email": email,
        "a0_phone": phone})


def test_a_friend_gives_their_birth_month_and_year_when_choosing_their_password(app, fake, on_sale, client, q,
                                                                                setting, no_stripe):
    """0043: the friend's account asks for birth month and year in the "Choose your password" window."""
    from app import account_setup
    signed_in_as(client, unique_email("host"))
    pal = unique_email("pal")
    res = book_friend(client, q, on_sale, pal)
    assert res.status_code == 303, text_of(res)
    uid = q("SELECT id FROM user_accounts WHERE email = :e", e=pal)[0]["id"]
    with app.app_context():
        assert account_setup.needs_birth(uid)
        with pytest.raises(account_setup.PasswordError):
            account_setup.read_birth({"birth_month": "13", "birth_year": "1995"})
        account_setup.save_birth(uid, 1995, 7)
        assert not account_setup.needs_birth(uid)
    assert q("SELECT birth_year, birth_month FROM user_accounts WHERE id = :u", u=uid)[0] == {"birth_year": 1995,
                                                                                         "birth_month": 7}


def test_credits_are_paused_for_students(app, fake, on_sale, client, q, no_stripe):
    from app import selfservice
    me = unique_email("cred")
    signed_in_as(client, me)
    res = booking_form(client, on_sale)
    assert res.status_code == 303
    rid = q("SELECT id FROM registrations WHERE attendee_email = :e", e=me)[0]["id"]
    with app.app_context():
        assert selfservice.credit_options(rid)["why"] == "This option is not currently available."
        assert selfservice.credit_options(rid, staff=True)["why"] != "This option is not currently available."


def test_online_booking_closes_five_hours_before_class(q):
    row = q("""SELECT online_sales_close(timestamptz '2030-03-01 18:00Z', 'America/New_York') AS c""")[0]
    assert row["c"].isoformat().startswith("2030-03-01T13:00")


def test_enrollware_questions_come_over_once(app, client, sign_in, q):
    sign_in("admin@example.test")
    page = text_of(client.get("/admin/booking-questions"))
    if "Add Enrollware's questions" in page:
        res = client.post("/admin/booking-questions/enrollware",
                          data={"csrf_token": csrf_from(client, "/admin/booking-questions")})
        assert res.status_code == 302
    rows = q("SELECT label, kind, is_required, is_active, choices FROM booking_questions WHERE label IN "
             "('Occupation', 'How did you hear about us?', 'Employer or school name')")
    assert len(rows) == 3 and all(r["is_required"] and r["is_active"] for r in rows)
    assert "Daycare/Nanny" in next(r for r in rows if r["label"] == "Occupation")["choices"]
    assert "Add Enrollware's questions" not in text_of(client.get("/admin/booking-questions"))
    assert re.search(r"Occupation", text_of(client.get("/admin/booking-questions")))
    from sqlalchemy import text
    from app import db, enrollware_questions
    with app.app_context(), db.transaction() as conn:      # leave the shared test database as it was
        conn.execute(text("DELETE FROM booking_questions WHERE label = ANY(:l)"),
                     {"l": [x[0] for x in enrollware_questions.QUESTIONS]})


def test_the_online_learning_link_fits_the_course(monkeypatch):
    from app import online_learning
    monkeypatch.setattr(online_learning, "_cache", {"at": 1e18, "links": [
        {"name": "Blended Learning Adult and Pediatric First Aid/CPR/AED Online Session r.25", "url": "https://rc/ap"},
        {"name": "Blended Learning Adult First Aid/CPR/AED Online Session r.25", "url": "https://rc/adult"},
        {"name": "Blended Learning Basic Life Support Online Session r.25", "url": "https://rc/bls"}]})
    monkeypatch.setattr(online_learning.time, "monotonic", lambda: 1e18)
    assert online_learning.for_booking("Adult & Pediatric First Aid/CPR/AED", "A&P", "blended") == "https://rc/ap"
    assert online_learning.for_booking("Adult First Aid/CPR/AED", "Adult", "blended") == "https://rc/adult"
    assert online_learning.for_booking("Basic Life Support (BLS)", "BLS", "virtual") == "https://rc/bls"
    assert online_learning.for_booking("Adult First Aid/CPR/AED", "Adult", "classroom") == online_learning.NOT_NEEDED
