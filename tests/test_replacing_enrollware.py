"""What the Ops Hub used to do in Enrollware, in the booking app (migration 0014): Red Cross class numbers, kits that
ship, the saved card, card disputes from Stripe and extra pay for instructors. Test site only for now.

Uses the fake Airtable / Stripe / GHL from test_integrations (nothing leaves the machine).
"""

from __future__ import annotations

import random
import string
import uuid

import pytest
from sqlalchemy import text

from app import db
from tests.test_api import api, make_key  # noqa: F401  (fixture)
from tests.test_booking_round_two import booking_form, no_stripe  # noqa: F401  (fixtures)
from tests.test_dashboards import text_of, unique_email
from tests.test_integrations import (  # noqa: F401  (fixtures)
    fake, leave_ledgers_as_found, on_sale, q, run_sync, signed_in_as, stripe_post)

pytestmark = pytest.mark.usefixtures("leave_ledgers_as_found")


def run(app, sql: str, **params):
    with app.app_context(), db.transaction() as conn:
        res = conn.execute(text(sql), params)
        return res.mappings().all() if res.returns_rows else None


def kit(app, *, per: str = "booking") -> int:
    tag = "".join(random.choices(string.ascii_lowercase, k=6))
    return run(app, """INSERT INTO addons (code, name, description, price_cents, per, show_on_booking_page, ships)
                       VALUES (:c, :n, 'Posted before class', 2500, :per, true, true) RETURNING id""",
               c=f"kit-{tag}", n=f"Practice kit {tag}", per=per)[0]["id"]


@pytest.fixture()
def no_kits(app):
    yield
    run(app, "UPDATE addons SET show_on_booking_page = false WHERE ships")


# --- The switch ------------------------------------------------------------------------------------------------

def test_on_the_live_site_none_of_it_is_on(app, client, sign_in, api, q):
    key = make_key(client, sign_in)
    app.config["REPLACING_ENROLLWARE"] = False
    for method, path in (("GET", "/shipments"), ("GET", "/disputes"), ("GET", "/feeds/pay"),
                         ("POST", "/pay-adjustments")):
        res = api(method, path, key, who="admin@example.test", json={})
        assert res.status_code == 404 and "test site only" in res.json["error"]["message"], (path, res.json)
    # Red Cross class numbers are on everywhere since 0026 (Build checklist e11): a bad body is a 400, not a 404.
    assert api("POST", "/red-cross-numbers", key, who="admin@example.test", json={}).status_code == 400
    app.config["REPLACING_ENROLLWARE"] = True
    assert api("GET", "/shipments", key, who="admin@example.test").status_code == 200


def test_the_switch_follows_the_site(app):
    from app.features import replacing_enrollware
    with app.app_context():
        app.config.pop("REPLACING_ENROLLWARE", None)
        assert replacing_enrollware()                                  # tests run as a local copy
        app.config["APP_ENV"] = "production"
        assert not replacing_enrollware()                              # never on the live site by itself
        app.config["APP_ENV"] = "local"


# --- Red Cross class numbers ---------------------------------------------------------------------------------

def test_the_hub_records_red_cross_class_numbers(app, client, sign_in, api, q):
    s = q("SELECT public_id FROM sessions WHERE id = 1")[0]
    cid = str(s["public_id"])
    key = make_key(client, sign_in)
    res = api("PUT", f"/classes/{cid}/red-cross-numbers", key, who="ops@example.test",
              json={"numbers": [" CLS 12345678 ", "CLS 12345678"]})
    assert res.status_code == 200 and res.json["data"]["numbers"] == ["CLS 12345678"], res.json
    assert api("PUT", f"/classes/{cid}/red-cross-numbers", key, who="ops@example.test",
               json={"numbers": ["<script>"]}).status_code == 400
    assert api("PUT", f"/classes/{cid}/red-cross-numbers", key, who="cs@example.test",
               json={"numbers": ["CLS 1"]}).status_code == 403
    res = api("POST", "/red-cross-numbers", key, who="ops@example.test",
              json={"classes": [{"class_id": cid, "numbers": ["CLS 87654321"]},
                                {"class_id": str(uuid.uuid4()), "numbers": ["CLS 1"]}]})
    assert res.json["data"]["changed"] == 1 and len(res.json["data"]["unknown"]) == 1
    feed = api("GET", "/feeds/classes?from=2020-01-01&to=2030-12-31&limit=1000", key, who="ops@example.test").json["data"]
    assert next(c for c in feed if c["public_id"] == cid)["red_cross_class_numbers"] == ["CLS 87654321"]
    assert q("SELECT action FROM audit_log WHERE action = 'class.red_cross_numbers' ORDER BY id DESC LIMIT 1")


# --- Kits that ship --------------------------------------------------------------------------------------------

ADDRESS = {"ship_name": "Dana Buyer", "ship_line1": "100 Main St", "ship_city": "Norfolk", "ship_state": "va",
           "ship_zip": "23510"}


def test_a_kit_asks_where_to_send_it_and_the_hub_marks_it_shipped(fake, on_sale, client, q, app, no_stripe, sign_in,
                                                                   api, no_kits):
    aid = kit(app)
    signed_in_as(client, unique_email("kit"))
    # 12/29: every registration gives one mailing address (for the cards); a kit ships there.
    page = text_of(client.get(f"/book/{on_sale['public_id']}"))
    assert "Mailing address" in page and "Where to send the kit" not in page
    res = booking_form(client, on_sale, extra={f"addon{aid}_b": "yes", "mail_line1": ""})
    assert res.status_code == 400 and "mailing address" in text_of(res).lower()
    res = booking_form(client, on_sale, extra={f"addon{aid}_b": "yes", "mail_city": "Norfolk", "mail_zip": "23510"})
    assert res.status_code in (302, 303), text_of(res)
    sh = q("""SELECT sh.*, oa.status AS item_status FROM addon_shipments sh JOIN order_addons oa ON oa.id = sh.order_addon_id
               WHERE oa.addon_id = :a""", a=aid)[0]
    assert (sh["state_code"], sh["postal_code"], sh["status"], sh["item_status"]) == ("VA", "23510", "to_ship", "paid")
    # Without the kit, no address is asked.
    signed_in_as(client, unique_email("nokit"))
    assert booking_form(client, on_sale).status_code in (302, 303)

    key = make_key(client, sign_in)
    rows = api("GET", "/shipments", key, who="cs@example.test").json["data"]
    row = next(r for r in rows if r["id"] == sh["id"])
    assert row["item"].startswith("Practice kit") and row["city"] == "Norfolk" and row["class_id"] == str(on_sale["public_id"])
    assert api("POST", f"/shipments/{sh['id']}/shipped", key, who="cs@example.test", json={}).status_code == 400
    res = api("POST", f"/shipments/{sh['id']}/address", key, who="cs@example.test",
              json={**ADDRESS, "ship_line1": "200 Oak Ave"})
    assert res.status_code == 200
    res = api("POST", f"/shipments/{sh['id']}/shipped", key, who="cs@example.test",
              json={"carrier": "USPS", "tracking_number": "9400 1000 0000 0000 0000 00"})
    assert res.status_code == 200 and res.json["data"]["status"] == "shipped"
    assert api("POST", f"/shipments/{sh['id']}/address", key, who="cs@example.test", json=ADDRESS).status_code == 400
    assert not any(r["id"] == sh["id"] for r in api("GET", "/shipments", key, who="cs@example.test").json["data"])
    assert any(r["id"] == sh["id"] for r in api("GET", "/shipments?status=shipped", key, who="cs@example.test").json["data"])
    regs = api("GET", f"/feeds/registrations?from=2020-01-01&to=2030-12-31&limit=1000", key, who="cs@example.test").json["data"]
    shipping = [a["shipping"] for r in regs for a in (r["addons"] or []) if a.get("shipping")
                and a["shipping"]["shipment_id"] == sh["id"]]
    assert shipping and shipping[0]["tracking_number"].startswith("9400") and shipping[0]["address_line1"] == "200 Oak Ave"
    assert api("POST", f"/shipments/{sh['id']}/shipped", key, who="viewer@example.test",
               json={"tracking_number": "x"}).status_code == 403


def test_on_the_live_site_the_booking_page_asks_no_address(fake, on_sale, client, q, app, no_stripe, no_kits):
    aid = kit(app)
    app.config["REPLACING_ENROLLWARE"] = False
    signed_in_as(client, unique_email("live"))
    assert "Where to send the kit" not in text_of(client.get(f"/book/{on_sale['public_id']}"))
    assert booking_form(client, on_sale, extra={f"addon{aid}_b": "yes"}).status_code in (302, 303)
    assert not q("""SELECT 1 FROM addon_shipments sh JOIN order_addons oa ON oa.id = sh.order_addon_id
                     WHERE oa.addon_id = :a""", a=aid)


# --- The saved card --------------------------------------------------------------------------------------------

def test_checkout_saves_the_card_and_staff_charge_a_price_difference(fake, on_sale, client, q, app, sign_in, api,
                                                                    monkeypatch):
    from app.integrations import stripe_api
    from tests.test_integrations import book, completed_event, order_of
    signed_in_as(client, unique_email("card"))
    assert "Promo code" in text_of(client.get(f"/book/{on_sale['public_id']}"))      # 0039: no card note any more
    res = book(client, on_sale, seats=1)
    assert res.status_code in (302, 303)
    cs_id, sent = list(fake.stripe_sessions.items())[-1]
    assert sent.get("payment_intent_data[setup_future_usage]") == "off_session" and sent["customer_creation"] == "always"

    calls = []
    real = stripe_api._call

    def fake_call(method, path, data=None, *, idempotency_key=None):
        calls.append((method, path, dict(data or [])))
        if path.startswith("payment_intents/"):
            return {"id": path.split("/")[1].split("?")[0], "setup_future_usage": "off_session",
                    "payment_method": {"id": "pm_saved", "card": {"brand": "visa", "last4": "4242"}}}
        if path == "payment_intents":
            return {"id": "pi_" + uuid.uuid4().hex[:14], "status": "succeeded"}
        return real(method, path, data, idempotency_key=idempotency_key)
    monkeypatch.setattr(stripe_api, "_call", fake_call)
    event = completed_event(cs_id, q("SELECT total_cents FROM orders o JOIN checkout_sessions c ON c.order_id = o.id "
                                     "WHERE c.stripe_checkout_session_id = :c", c=cs_id)[0]["total_cents"])
    event["data"]["object"]["customer"] = "cus_test123"
    assert stripe_post(client, event).status_code == 200
    order = order_of(q, cs_id)
    assert (order["saved_payment_method_id"], order["saved_card_brand"], order["saved_card_last4"]) == \
        ("pm_saved", "visa", "4242")

    # A class change with a price difference: the difference is charged to the saved card, no link.
    reg = q("SELECT id, public_id FROM registrations WHERE order_id = :o", o=order["id"])[0]
    with app.app_context(), db.transaction() as conn:
        diff = conn.execute(text("""
            INSERT INTO orders (channel, status, buyer_first_name, buyer_last_name, buyer_email, invoice_due_on, livemode,
                                subtotal_cents, total_cents, created_by_user_id, parent_order_id)
            VALUES ('transfer_adjustment', 'awaiting_payment', 'Dana', 'Buyer', 'x@example.test', current_date + 7, false,
                    2000, 2000, (SELECT id FROM user_accounts WHERE email = 'cs@example.test'), :parent)
            RETURNING id
        """), {"parent": order["id"]}).scalar_one()
        conn.execute(text("""INSERT INTO registration_transfers (registration_id, from_session_id, from_product_id,
                                    to_session_id, to_product_id, reason, via, price_difference_cents,
                                    settlement_order_id, performed_by_user_id)
                             SELECT :r, r.session_id, r.product_id, r.session_id,
                                    (SELECT id FROM products WHERE id <> r.product_id ORDER BY id LIMIT 1),
                                    'customer_request', 'console', 2000, :d,
                                    (SELECT id FROM user_accounts WHERE email = 'cs@example.test')
                               FROM registrations r WHERE r.id = :r"""), {"r": reg["id"], "d": diff})
    key = make_key(client, sign_in)
    card = api("GET", f"/bookings/{reg['public_id']}/saved-card", key, who="cs@example.test").json["data"]
    assert card["card"]["last4"] == "4242" and card["can_pay"] == [{"order": diff, "what": "price_difference",
                                                                    "due_cents": 2000}]
    assert api("POST", f"/bookings/{reg['public_id']}/charge-saved-card", key, who="viewer@example.test",
               json={}).status_code == 403
    res = api("POST", f"/bookings/{reg['public_id']}/charge-saved-card", key, who="cs@example.test", json={})
    assert res.status_code == 201, res.json
    assert res.json["data"]["charged_cents"] == 2000
    charge = next(c for c in calls if c[1] == "payment_intents")
    assert charge[2]["off_session"] == "true" and charge[2]["payment_method"] == "pm_saved" and charge[2]["amount"] == "2000"
    assert q("SELECT status, amount_paid_cents FROM orders WHERE id = :d", d=diff)[0] == \
        {"status": "paid", "amount_paid_cents": 2000}
    assert api("POST", f"/bookings/{reg['public_id']}/charge-saved-card", key, who="cs@example.test",
               json={}).status_code == 400                                     # nothing left to pay


# --- Card disputes -------------------------------------------------------------------------------------------

def test_a_stripe_dispute_flags_the_payment_and_reaches_the_hub(fake, on_sale, client, q, app, sign_in, api):
    from tests.test_integrations import book, completed_event, order_of
    book(client, on_sale, seats=1)
    cs_id = list(fake.stripe_sessions)[-1]
    total = q("SELECT o.total_cents FROM orders o JOIN checkout_sessions c ON c.order_id = o.id "
              "WHERE c.stripe_checkout_session_id = :c", c=cs_id)[0]["total_cents"]
    event = completed_event(cs_id, total)
    pi = event["data"]["object"]["payment_intent"]
    stripe_post(client, event)
    order = order_of(q, cs_id)
    dp = "dp_" + uuid.uuid4().hex[:14]
    dispute = {"id": "evt_" + uuid.uuid4().hex[:16], "type": "charge.dispute.created", "livemode": False,
               "data": {"object": {"id": dp, "object": "dispute", "amount": total, "charge": "ch_x" + uuid.uuid4().hex[:8],
                                   "payment_intent": pi, "reason": "product_not_received", "status": "needs_response",
                                   "evidence_details": {"due_by": 1893456000}, "created": 1764633600}}}
    assert stripe_post(client, dispute).status_code == 200
    assert q("SELECT status FROM payments WHERE stripe_payment_intent_id = :p", p=pi)[0]["status"] == "disputed"
    key = make_key(client, sign_in)
    rows = api("GET", "/disputes", key, who="cs@example.test").json["data"]
    row = next(r for r in rows if r["stripe_dispute_id"] == dp)
    assert row["order_id"] == str(order["public_id"]) and row["reason"] == "product_not_received" and row["bookings"]
    closed = {**dispute, "id": "evt_" + uuid.uuid4().hex[:16], "type": "charge.dispute.closed"}
    closed["data"] = {"object": {**dispute["data"]["object"], "status": "won"}}
    stripe_post(client, closed)
    assert q("SELECT status FROM payments WHERE stripe_payment_intent_id = :p", p=pi)[0]["status"] == "succeeded"
    assert not any(r["stripe_dispute_id"] == dp for r in api("GET", "/disputes", key, who="cs@example.test").json["data"])
    assert any(r["stripe_dispute_id"] == dp
               for r in api("GET", "/disputes?status=closed", key, who="cs@example.test").json["data"])


# --- Extra pay ------------------------------------------------------------------------------------------------

def test_extra_pay_for_an_instructor_is_kept_and_marked_paid(app, client, sign_in, api, q):
    inst = q("""SELECT i.public_id FROM instructors i JOIN user_accounts u ON u.id = i.user_account_id
                 WHERE u.email = 'priya.raman@example.test'""")[0]["public_id"]
    cls = q("SELECT public_id FROM sessions WHERE id = 1")[0]["public_id"]
    key = make_key(client, sign_in)
    body = {"instructor_id": str(inst), "class_id": str(cls), "kind": "travel", "amount_cents": 4000,
            "reason": "Chicago extra pay"}
    assert api("POST", "/pay-adjustments", key, who="cs@example.test", json=body).status_code == 403
    assert api("POST", "/pay-adjustments", key, who="ops@example.test",
               json={**body, "kind": "bonus"}).status_code == 400
    res = api("POST", "/pay-adjustments", key, who="ops@example.test", json=body)
    assert res.status_code == 201, res.json
    aid = res.json["data"]["id"]
    feed = api("GET", "/feeds/pay?from=2020-01-01&to=2030-12-31&limit=1000", key, who="ops@example.test").json["data"]
    line = next(r for r in feed if r["adjustment_id"] == aid)
    assert line["kind"] == "travel" and line["amount_cents"] == 4000 and line["status"] == "to_pay"
    assert line["instructor"].startswith("Priya") and line["class_id"] == str(cls)
    assert api("POST", f"/pay-adjustments/{aid}/paid", key, who="ops@example.test").json["data"]["status"] == "paid"
    assert api("POST", f"/pay-adjustments/{aid}/void", key, who="ops@example.test").status_code == 400
    assert q("SELECT paid_at FROM pay_adjustments WHERE id = :a", a=aid)[0]["paid_at"]
