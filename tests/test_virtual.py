"""Virtual classes (migration 0033, build checklist item 7, Bre's 12/29 email): one online session sells three
courses, each seat buys its kit (shipped) or has one, the hub's shipping desk adds tracking, and the booking shows
how to join and where the kit is."""

from __future__ import annotations

import random
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.exc import DBAPIError

from tests.conftest import csrf_from
from tests.test_api import api, make_key  # noqa: F401  (fixture)
from tests.test_desk import leave_the_demo_as_found, q, run, text_of  # noqa: F401

COURSES = (("A&P", "Adult & Pediatric First Aid/CPR/AED – Virtual"), ("Adult", "Adult First Aid/CPR/AED – Virtual"),
           ("First Aid", "First Aid Only – Virtual"))


def virtual_class(run, *, days: int = 20) -> dict:
    """An online class with the three virtual courses, `days` from now, on sale."""
    run("UPDATE metros SET booking_system = 'engine', cutover_at = coalesce(cutover_at, now()) WHERE is_virtual")
    for short, name in COURSES:
        run("""INSERT INTO products (course_family_id, code, name, short_name, delivery_mode, ghl_course_code,
                                     base_price_cents)
               SELECT id, :c, :n, :s, 'virtual', :g, 5000 FROM course_families WHERE code = 'FA_CPR_AED'
               ON CONFLICT (code) DO NOTHING""",
            c="TEST_V_" + short.replace("&", "").replace(" ", "_").upper(), n=name, s=short,
            g=short.replace("&", "").replace(" ", "").upper() + "-VIRTUAL")
    start = (datetime.now(timezone.utc) + timedelta(days=days)).replace(hour=23, minute=random.randint(0, 59),
                                                                        second=0, microsecond=0)
    row = run("""
        INSERT INTO sessions (metro_id, site_id, room_id, course_family_id, delivery_mode, starts_at, ends_at,
                              time_zone, slug, status, is_published, one_instructor_max, room_max_student_count, capacity)
        SELECT si.metro_id, si.id, r.id, (SELECT id FROM course_families WHERE code = 'FA_CPR_AED'), 'virtual',
               :st, :st + interval '2 hours', si.time_zone, :slug, 'scheduled', true, 6, 6, 6
          FROM sites si JOIN rooms r ON r.site_id = si.id AND r.name = 'Zoom' WHERE si.is_virtual
        RETURNING id, public_id
    """, st=start, slug=f"test-online-{uuid.uuid4().hex[:8]}")[0]
    run("""INSERT INTO session_products (session_id, product_id, course_family_id, delivery_mode, price_cents)
           SELECT :s, id, course_family_id, 'virtual', 5000 FROM products WHERE code LIKE 'TEST\\_V\\_%'""", s=row["id"])
    return {"id": row["id"], "public_id": str(row["public_id"])}


def product_id(q, short: str) -> int:
    return q("SELECT id FROM products WHERE code LIKE 'TEST\\_V\\_%' AND short_name = :s", s=short)[0]["id"]


def book(client, c: dict, product: int, kit: str, **extra):
    page = f"/book/{c['public_id']}"
    data = {"csrf_token": csrf_from(client, page), "seats": "1", "product_id": str(product),
            "buyer_first_name": "Riley", "buyer_last_name": "Brooks", "buyer_attends": "yes", "a0_kit": kit,
            "buyer_phone": "(804) 555-0100", "mail_line1": "100 Main St", "mail_city": "Richmond", "mail_state": "VA", "mail_zip": "23219", "agree_terms": "yes", "agree_online": "yes", "a0_dob": "1990-04-02",
            **extra}
    return client.post(page, data=data)


ADDRESS = {"ship_name": "Riley Brooks", "ship_line1": "12 Elm St", "ship_city": "Richmond", "ship_state": "VA",
           "ship_zip": "23220"}


def test_a_student_books_a_virtual_class_with_a_kit_and_sees_the_tracking(client, sign_in, run, q, api):
    c = virtual_class(run)
    sign_in("riley.brooks@example.test")
    page = text_of(client.get(f"/book/{c['public_id']}"))
    assert "Virtual, on Zoom" in page and "Virtual Training Equipment Kit" in page and "Purchase a virtual training kit" in page
    assert "(required to complete the course)" in page and "hands-on skill practice" in page
    assert "First Aid Only – Virtual" in page and "Online (Zoom)" not in page          # no address, no room
    # The kit ships to the mailing address every booking gives (0041).
    res = book(client, c, product_id(q, "A&P"), "bought", mail_line1="")
    assert res.status_code == 400 and "mailing address" in text_of(res)
    res = book(client, c, product_id(q, "A&P"), "bought")
    assert res.status_code == 303, text_of(res)[:400]
    seat = q("""SELECT r.id, r.public_id, r.virtual_kit, r.status FROM registrations r
                 WHERE r.session_id = :s AND r.attendee_email = 'riley.brooks@example.test'""", s=c["id"])[0]
    assert seat["virtual_kit"] == "bought" and seat["status"] == "confirmed"
    kit = q("""SELECT oa.name, oa.unit_price_cents, sh.id AS shipment_id, sh.status, sh.city
                 FROM order_addons oa JOIN addon_shipments sh ON sh.order_addon_id = oa.id
                WHERE oa.registration_id = :r""", r=seat["id"])[0]
    assert kit["unit_price_cents"] == 8000 and "Adult & Pediatric" in kit["name"] and kit["status"] == "to_ship"
    done = text_of(client.get(res.headers["Location"]))
    assert "Virtual, on Zoom" in done and "Zoom link" in done                            # how to join, by default
    # The hub's shipping desk sees it and adds the tracking.
    k = make_key(client, sign_in)
    listed = api("GET", "/shipments?status=to_ship", k, who="admin@example.test")
    assert any(s["id"] == kit["shipment_id"] for s in listed.json["data"]), listed.json
    shipped = api("POST", f"/shipments/{kit['shipment_id']}/shipped", k, who="admin@example.test",
                  json={"carrier": "USPS", "tracking_number": "9400111899223344556677"})
    assert shipped.status_code == 200, shipped.json
    sign_in("riley.brooks@example.test")
    mine = text_of(client.get(f"/my/bookings/{seat['public_id']}"))
    assert "Virtual, on Zoom" in mine and "9400111899223344556677" in mine and "tools.usps.com" in mine
    assert "Directions" not in mine
    # A class's own Zoom link replaces the default text.
    run("""INSERT INTO session_private_details (session_id, join_url) VALUES (:s, 'https://zoom.us/j/123456')
           ON CONFLICT (session_id) DO UPDATE SET join_url = EXCLUDED.join_url""", s=c["id"])
    assert "https://zoom.us/j/123456" in text_of(client.get(f"/my/bookings/{seat['public_id']}"))


def test_i_already_have_a_kit_and_a_class_too_soon_to_ship(client, sign_in, run, q):
    soon = virtual_class(run, days=3)
    sign_in("riley.brooks@example.test")
    page = text_of(client.get(f"/book/{soon['public_id']}"))
    assert "less than 7 days away" in page and "shipping takes" not in page
    res = book(client, soon, product_id(q, "Adult"), "bought")
    assert res.status_code == 400 and "too soon" in text_of(res)
    res = book(client, soon, product_id(q, "Adult"), "")
    assert res.status_code == 400 and "purchase a virtual training kit" in text_of(res)
    res = book(client, soon, product_id(q, "First Aid"), "own")
    assert res.status_code == 400 and "every item" in text_of(res)                 # they confirm they have it all
    res = book(client, soon, product_id(q, "First Aid"), "own", a0_kit_have="yes")
    assert res.status_code == 303
    seat = q("""SELECT r.id, r.virtual_kit FROM registrations r
                 WHERE r.session_id = :s AND r.attendee_email = 'riley.brooks@example.test'""", s=soon["id"])[0]
    assert seat["virtual_kit"] == "own"
    assert not q("SELECT 1 FROM order_addons WHERE registration_id = :r", r=seat["id"])


def test_the_database_keeps_virtual_classes_on_the_online_location(run, q):
    c = virtual_class(run)
    with pytest.raises(DBAPIError) as exc:
        run("""UPDATE sessions SET site_id = (SELECT id FROM sites WHERE NOT is_virtual ORDER BY id LIMIT 1),
                                   room_id = (SELECT r.id FROM rooms r JOIN sites si ON si.id = r.site_id
                                               WHERE NOT si.is_virtual ORDER BY r.id LIMIT 1),
                                   metro_id = (SELECT metro_id FROM sites WHERE NOT is_virtual ORDER BY id LIMIT 1)
                WHERE id = :s""", s=c["id"])
    assert "online location" in str(exc.value)
    # Two online classes may overlap in time (each instructor has their own Zoom).
    other = virtual_class(run)
    run("UPDATE sessions SET starts_at = (SELECT starts_at FROM sessions WHERE id = :a), "
        "ends_at = (SELECT ends_at FROM sessions WHERE id = :a) WHERE id = :b", a=c["id"], b=other["id"])


def test_a_bls_student_adds_virtual_first_aid_and_picks_the_class(client, sign_in, run, q):
    """Bre's point 5: BLS + Virtual First Aid: the student picks the virtual class (a week or more away) before
    finishing; once paid, they have a seat there too."""
    online = virtual_class(run, days=15)
    soon = virtual_class(run, days=2)
    run("""INSERT INTO addons (code, name, description, price_cents, per, show_on_booking_page, books_virtual_course)
           VALUES ('vfa', 'ARC First Aid Certification - online course plus virtual with live instructor', NULL, 6500,
                   'seat', true, 'First Aid')
           ON CONFLICT (code) DO UPDATE SET show_on_booking_page = true, books_virtual_course = 'First Aid'""")
    vfa = q("SELECT id FROM addons WHERE code = 'vfa'")[0]["id"]
    run("""INSERT INTO addon_courses (addon_id, course_family_id) SELECT :a, id FROM course_families WHERE code = 'BLS'
           ON CONFLICT DO NOTHING""", a=vfa)
    bls = q("""SELECT s.public_id, sp.product_id FROM sessions s JOIN session_products sp ON sp.session_id = s.id
                 JOIN course_families cf ON cf.id = s.course_family_id AND cf.code = 'BLS'
                WHERE s.status = 'scheduled' AND s.starts_at > now() AND s.is_published
                  AND (SELECT seats_left FROM session_availability WHERE session_id = s.id) > 1
                ORDER BY s.starts_at LIMIT 1""")[0]
    sign_in("alder1@example.test")             # already has First Aid within 18 months: told before paying
    page = f"/book/{bls['public_id']}"
    res = client.post(page, data={"csrf_token": csrf_from(client, page), "seats": "1",
                                  "product_id": str(bls["product_id"]), "buyer_first_name": "Alex",
                                  "buyer_last_name": "Alder", "buyer_attends": "yes", f"addon{vfa}_a0": "yes",
                                  "buyer_phone": "(804) 555-0100", "mail_line1": "100 Main St", "mail_city": "Richmond", "mail_state": "VA", "mail_zip": "23219", "agree_terms": "yes", "agree_online": "yes",
                                  "a0_dob": "1990-04-02",
                                  f"addon{vfa}_a0_class": online["public_id"]})
    assert res.status_code == 400 and "skip the virtual First Aid add-on" in text_of(res)
    sign_in("riley.brooks@example.test")
    html = client.get(page).get_data(as_text=True)
    assert "Your virtual First Aid class" in html and str(online["public_id"]) in html
    assert str(soon["public_id"]) not in html                         # too soon for a kit to arrive
    base = {"csrf_token": csrf_from(client, page), "seats": "1", "product_id": str(bls["product_id"]),
            "buyer_first_name": "Riley", "buyer_last_name": "Brooks", "buyer_attends": "yes", f"addon{vfa}_a0": "yes",
            "buyer_phone": "(804) 555-0100", "mail_line1": "100 Main St", "mail_city": "Richmond", "mail_state": "VA", "mail_zip": "23219", "agree_terms": "yes", "agree_online": "yes", "a0_dob": "1990-04-02"}
    res = client.post(page, data=base)
    assert res.status_code == 400 and "pick the date of the virtual class" in text_of(res)
    res = client.post(page, data={**base, f"addon{vfa}_a0_class": online["public_id"]})
    assert res.status_code == 303, text_of(res)[:300]
    made = q("""SELECT oa.registration_made_id, r.session_id, r.status, p.short_name, r.unit_price_cents
                  FROM order_addons oa JOIN registrations r ON r.id = oa.registration_made_id
                  JOIN products p ON p.id = r.product_id
                 WHERE oa.addon_id = :a AND oa.session_id = :s""", a=vfa, s=online["id"])
    assert made and made[0]["status"] == "confirmed" and made[0]["short_name"] == "First Aid"
    assert made[0]["unit_price_cents"] == 0                           # the add-on carried the price
    run("DELETE FROM addon_courses WHERE addon_id = :a", a=vfa)
    run("UPDATE addons SET show_on_booking_page = false WHERE id = :a", a=vfa)


def test_the_instructor_and_the_hub_set_the_zoom_link(client, sign_in, run, q, api):
    c = virtual_class(run, days=230)              # clear of the demo instructor's own classes
    run("""INSERT INTO assignments (session_id, instructor_id, role, source, rate_cents)
           SELECT :s, i.id, 'lead', 'airtable', 9000 FROM instructors i JOIN user_accounts u ON u.id = i.user_account_id
            WHERE u.email = 'priya.raman@example.test'""", s=c["id"])
    sign_in("priya.raman@example.test")
    page = f"/teach/classes/{c['public_id']}"
    html = text_of(client.get(page))
    assert "Virtual, on Zoom" in html and "Zoom link for your students" in html
    res = client.post(f"{page}/join", data={"csrf_token": csrf_from(client, page), "join_url": "zoom.us/j/1"})
    assert "starting with https://" in text_of(client.get(page))
    client.post(f"{page}/join", data={"csrf_token": csrf_from(client, page), "join_url": "https://zoom.us/j/777",
                                      "join_notes": "Passcode 4321"})
    assert q("SELECT join_url FROM session_private_details WHERE session_id = :s", s=c["id"])[0]["join_url"] == \
        "https://zoom.us/j/777"
    assert q("SELECT 1 FROM audit_log WHERE action = 'class.join_link' AND entity_id = :s", s=c["id"])
    k = make_key(client, sign_in)
    res = api("PUT", f"/classes/{c['public_id']}/join", k, who="admin@example.test",
              json={"join_url": "https://zoom.us/j/888", "join_notes": ""})
    assert res.status_code == 200 and res.json["data"]["url"] == "https://zoom.us/j/888", res.json
    assert res is not None
