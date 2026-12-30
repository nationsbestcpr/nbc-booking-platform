"""Virtual classes (migration 0033, build checklist item 7, Bre's 12/29 email).

A virtual class is held on Zoom. In the engine it sits on the built-in "Virtual (Zoom)" location, so instructor
assignment, pay, close-out, rosters and certificates work as for any class; students never see an address.

  Courses   one session sells up to three courses from the same seats: Adult & Pediatric, Adult, First Aid Only.
  Kit       each seat buys the kit for its course (shipped, with a prepaid return label) or says they already
            have one (registrations.virtual_kit). A kit can be bought only for a class at least virtual_kit_days
            away, so it arrives in time.
  Shipping  a bought kit is an order add-on with a shipment (addon_shipments): the Ops Hub's shipping desk reads
            them (GET /api/v1/shipments) and adds tracking (POST /shipments/<id>/shipped); the student's booking
            shows the tracking.
  Joining   the class's Zoom link (session_private_details.join_url, set from the hub or the class page); else NBC's
            shared Zoom room (virtual_join_url, 12/31: Enrollware's online confirmation sends every student the
            same room, and the instructor starts it from NBC's Zoom account); else the virtual_join_default text.
            In the confirmation and on the booking.
"""

from __future__ import annotations

from datetime import datetime, timezone

from . import db

# Which kit goes with which virtual course (by the product's short name).
KIT_CODES = {
    "A&P": "virtual-adult-pediatric-kit",
    "Adult": "virtual-adult-only-kit",
    "First Aid": "virtual-first-aid-only-kit",
}


def is_virtual(session: dict | None) -> bool:
    return bool(session) and session.get("delivery_mode") == "virtual"


def kit_days() -> int:
    v = db.fetch_value("SELECT value FROM app_settings WHERE key = 'virtual_kit_days'")
    try:
        return int(v) if v is not None else 7
    except (TypeError, ValueError):
        return 7


def kits_for(offers: list[dict]) -> dict[int, dict]:
    """{product id: kit add-on row} for the courses a virtual class offers (a course without a kit is left out)."""
    codes = {o["id"]: KIT_CODES.get(o.get("short_name") or "") for o in offers}
    rows = {r["code"]: r for r in db.fetch_all(
        "SELECT id, code, name, description, price_cents, ships FROM addons WHERE code = ANY(:c)",
        c=[c for c in codes.values() if c])}
    return {pid: rows[code] for pid, code in codes.items() if code and code in rows}


def can_ship_kit(starts_at: datetime) -> bool:
    """Is the class far enough away for a kit to arrive?"""
    return (starts_at - datetime.now(timezone.utc)).days >= kit_days()


def tracking_url(carrier: str | None, number: str | None) -> str | None:
    """A link to follow a package, for the carriers NBC ships with."""
    if not number:
        return None
    c = (carrier or "").lower()
    if "usps" in c or c == "":
        return f"https://tools.usps.com/go/TrackConfirmAction?tLabels={number}"
    if "ups" in c:
        return f"https://www.ups.com/track?tracknum={number}"
    if "fedex" in c:
        return f"https://www.fedex.com/fedextrack/?trknbr={number}"
    return None


def kit_shipments(registration_id: int) -> list[dict]:
    """The kits shipped for one seat, with status and tracking (what the hub's shipping desk recorded)."""
    rows = db.fetch_all("""
        SELECT oa.name AS item, sh.status, sh.carrier, sh.tracking_number, sh.shipped_on, sh.city, sh.state_code
          FROM addon_shipments sh JOIN order_addons oa ON oa.id = sh.order_addon_id
         WHERE oa.registration_id = :r AND sh.status <> 'cancelled' ORDER BY sh.id
    """, r=registration_id)
    for r in rows:
        r["tracking_url"] = tracking_url(r["carrier"], r["tracking_number"])
    return rows


def classes_for_addon(course_short: str, limit: int = 20) -> list[dict]:
    """Virtual classes an add-on can book a seat in (BLS + Virtual First Aid): this course offered, on sale, a seat
    free, and at least virtual_kit_days away so a kit can arrive. [{public_id, starts_at, time_zone, seats_left}]"""
    return db.fetch_all("""
        SELECT s.public_id, s.starts_at, s.ends_at, s.time_zone, a.seats_left
          FROM sessions s
          JOIN metros m ON m.id = s.metro_id
          JOIN session_availability a ON a.session_id = s.id
         WHERE s.delivery_mode = 'virtual' AND s.status = 'scheduled' AND s.is_published
           AND m.booking_system = 'engine' AND a.seats_left > 0
           AND s.starts_at >= now() + make_interval(days => :d)
           AND EXISTS (SELECT 1 FROM session_products sp JOIN products p ON p.id = sp.product_id
                        WHERE sp.session_id = s.id AND sp.is_offered AND p.short_name = :c)
         ORDER BY s.starts_at LIMIT :n
    """, d=kit_days(), c=course_short, n=limit)


def enroll_addon_classes(conn, order_id: int) -> list[int]:
    """Once an order is paid: a seat in the virtual class picked with each add-on that books one (its own small
    order, $0, parented to this one; the add-on carried the price). A class that filled up meanwhile raises a team
    alert instead of failing the payment. Returns the registrations made."""
    from sqlalchemy import text
    made = []
    rows = conn.execute(text("""
        SELECT oa.id, oa.session_id, a.books_virtual_course AS course, r.attendee_first_name, r.attendee_last_name,
               r.attendee_email, r.attendee_phone_e164, r.attendee_birth_date, o.buyer_user_id, o.livemode,
               o.buyer_first_name, o.buyer_last_name, o.buyer_email, s.metro_id
          FROM order_addons oa JOIN addons a ON a.id = oa.addon_id
          JOIN registrations r ON r.id = oa.registration_id
          JOIN orders o ON o.id = oa.order_id
          JOIN sessions s ON s.id = oa.session_id
         WHERE oa.order_id = :o AND oa.session_id IS NOT NULL AND oa.registration_made_id IS NULL
         FOR NO KEY UPDATE OF oa
    """), {"o": order_id}).mappings().all()
    for x in rows:
        product = conn.execute(text("""
            SELECT p.id FROM session_products sp JOIN products p ON p.id = sp.product_id
             WHERE sp.session_id = :s AND sp.is_offered AND p.short_name = :c LIMIT 1
        """), {"s": x["session_id"], "c": x["course"]}).scalar()
        sp = conn.begin_nested()
        try:
            child = conn.execute(text("""
                INSERT INTO orders (channel, status, buyer_first_name, buyer_last_name, buyer_email, subtotal_cents,
                                    total_cents, livemode, paid_at, buyer_user_id, parent_order_id)
                VALUES ('web', 'paid', :fn, :ln, :em, 0, 0, :live, now(), :bu, :parent) RETURNING id
            """), {"fn": x["buyer_first_name"], "ln": x["buyer_last_name"], "em": x["buyer_email"],
                   "live": x["livemode"], "bu": x["buyer_user_id"], "parent": order_id}).scalar_one()
            hold = conn.execute(text("""
                INSERT INTO seat_holds (session_id, order_id, kind, quantity, expires_at)
                VALUES (:s, :o, 'checkout', 1, now() + interval '15 minutes') RETURNING id
            """), {"s": x["session_id"], "o": child}).scalar_one()
            reg = conn.execute(text("""
                INSERT INTO registrations (order_id, seat_hold_id, session_id, product_id, attendee_first_name,
                                           attendee_last_name, attendee_email, attendee_phone_e164, unit_price_cents,
                                           amount_paid_cents, status, confirmed_at, attendee_birth_date, virtual_kit)
                VALUES (:o, :h, :s, :p, :fn, :ln, :em, :ph, 0, 0, 'confirmed', now(), :dob, 'own')
                RETURNING id
            """), {"o": child, "h": hold, "s": x["session_id"], "p": product, "fn": x["attendee_first_name"],
                   "ln": x["attendee_last_name"], "em": x["attendee_email"], "ph": x["attendee_phone_e164"],
                   "dob": x["attendee_birth_date"]}).scalar_one()
            conn.execute(text("UPDATE seat_holds SET status = 'converted', released_at = now() WHERE id = :h"),
                         {"h": hold})
            conn.execute(text("UPDATE order_addons SET registration_made_id = :r WHERE id = :a"),
                         {"r": reg, "a": x["id"]})
            sp.commit()
            made.append(reg)
        except Exception as exc:                                    # noqa: BLE001 - the payment stands; staff follow up
            sp.rollback()
            from . import alerts
            alerts.raise_alert(conn, "paid_without_seat", f"addon-class-{x['id']}",
                               f"Virtual First Aid seat not made for {x['attendee_first_name']} "
                               f"{x['attendee_last_name']}", detail=f"The class they picked refused the seat "
                               f"({str(getattr(exc, 'orig', exc)).splitlines()[0][:200]}). Book them into another "
                               f"virtual First Aid class. Email: {x['attendee_email']}.", metro_id=x["metro_id"])
    return made


class VirtualError(ValueError):
    pass


def set_join(conn, session_id: int, url: str, notes: str) -> dict:
    """The class's Zoom link and notes (the instructor on their class page, or the Ops Hub). Logged by the caller."""
    import re
    from sqlalchemy import text
    url, notes = (url or "").strip(), (notes or "").strip()[:500]
    if url and not re.fullmatch(r"https://[^\s]+", url):
        raise VirtualError("Paste the whole Zoom link, starting with https://.")
    before = conn.execute(text("SELECT join_url, join_notes FROM session_private_details WHERE session_id = :s"),
                          {"s": session_id}).mappings().first()
    conn.execute(text("""
        INSERT INTO session_private_details (session_id, join_url, join_notes) VALUES (:s, :u, :n)
        ON CONFLICT (session_id) DO UPDATE SET join_url = EXCLUDED.join_url, join_notes = EXCLUDED.join_notes,
               updated_at = now()
    """), {"s": session_id, "u": url or None, "n": notes or None})
    return {"before": dict(before) if before else None, "after": {"join_url": url or None, "join_notes": notes or None}}


def join_info(session_id: int) -> dict:
    """How to join: {url, notes, own, room}. The class's own Zoom link; else NBC's shared Zoom room; else the default
    instructions. own is the class's own link (None when it uses the room), room the shared room (or "")."""
    row = db.fetch_one("SELECT join_url, join_notes FROM session_private_details WHERE session_id = :s",
                       s=session_id) or {}
    settings = {r["key"]: r["v"] for r in db.fetch_all(
        "SELECT key, value #>> '{}' AS v FROM app_settings WHERE key IN ('virtual_join_default', 'virtual_join_url')")}
    room = (settings.get("virtual_join_url") or "").strip()
    own = row.get("join_url")
    url = own or room or None
    notes = row.get("join_notes") or ("" if url else settings.get("virtual_join_default") or "")
    return {"url": url, "notes": notes, "own": own, "room": room}
