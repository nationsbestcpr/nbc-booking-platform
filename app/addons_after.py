"""Add-ons bought after booking (Build checklist e18): from the student's booking page, or added by customer service
from the Ops Hub's student search (POST /api/v1/bookings/<seat>/addons).

Each purchase is its own small order (channel 'web' for the student, 'admin' for staff, who are recorded as the
seller), parented to the seat's order. Per-seat add-ons (a LAM card, say) are tied to the seat, so to its class;
per-booking add-ons stand alone. The buyer pays on a Stripe page (staff can also send the link through GHL); on the
test site without Stripe it's recorded as paid at once. Add-ons are never refunded (app/refunds.py refunds a seat's
own price only).
"""

from __future__ import annotations

from sqlalchemy import text

from . import audit, auth, booking_setup, db


class AddonError(ValueError):
    """Why the add-on can't be bought, worded for the person."""


def _seat(registration_id: int) -> dict:
    r = db.fetch_one("""
        SELECT r.id, r.public_id, r.status, r.order_id, r.attendee_first_name, r.attendee_last_name, r.attendee_email,
               r.attendee_phone_e164, s.id AS session_id, s.course_family_id, s.delivery_mode, s.metro_id, s.starts_at, s.status AS class_status,
               o.buyer_first_name, o.buyer_last_name, o.buyer_email, o.buyer_phone_e164, o.livemode, o.buyer_user_id
          FROM registrations r JOIN sessions s ON s.id = r.session_id JOIN orders o ON o.id = r.order_id
         WHERE r.id = :r""", r=registration_id)
    if r is None:
        raise AddonError("That booking isn't there any more.")
    return r


def options(registration_id: int) -> list[dict]:
    """The add-ons this seat can still get: those offered for its course, less any already paid for it."""
    r = _seat(registration_id)
    if r["status"] not in ("confirmed", "awaiting_payment", "completed"):
        return []
    found = booking_setup.addons_for(r)
    have = {x["addon_id"] for x in db.fetch_all("""
        SELECT oa.addon_id FROM order_addons oa JOIN orders o ON o.id = oa.order_id
         WHERE oa.status = 'paid' AND (oa.registration_id = :r OR (oa.registration_id IS NULL AND o.id = :o))""",
                                                  r=r["id"], o=r["order_id"])}
    return [a | {"for_seat": a["per"] == "seat"} for a in found["seat"] + found["booking"] if a["id"] not in have]


def buy(registration_id: int, addon_ids: list[int], *, base_url: str, staff: bool) -> dict:
    """Make the order for these add-ons and open its payment page. Returns {order_id, total_cents, payment_url}
    (payment_url None when the test site recorded it as paid at once)."""
    user = auth.current_user()
    r = _seat(registration_id)
    allowed = {a["id"]: a for a in options(registration_id)}
    chosen = [allowed[i] for i in dict.fromkeys(addon_ids) if i in allowed]
    if not chosen:
        raise AddonError("Pick at least one extra that this class offers.")
    if r["class_status"] == "cancelled":
        raise AddonError("This class is cancelled. Pick a new date first.")
    total = sum(a["price_cents"] for a in chosen)
    if total <= 0:
        raise AddonError("Those extras are free: ask customer service to add them.")
    with db.transaction() as conn:
        order_id = conn.execute(text("""
            INSERT INTO orders (channel, status, buyer_first_name, buyer_last_name, buyer_email, buyer_phone_e164,
                                subtotal_cents, total_cents, livemode, created_by_user_id, parent_order_id,
                                buyer_user_id)
            VALUES (:ch, 'open', :fn, :ln, :em, :ph, :t, :t, :live, :by, :parent, :bu)
            RETURNING id
        """), {"ch": "admin" if staff else "web", "fn": r["buyer_first_name"], "ln": r["buyer_last_name"],
               "em": r["buyer_email"], "ph": r["buyer_phone_e164"], "t": total, "live": r["livemode"],
               "by": user.id if staff else None, "parent": r["order_id"],
               "bu": r["buyer_user_id"]}).scalar_one()
        for a in chosen:
            conn.execute(text("""
                INSERT INTO order_addons (order_id, addon_id, registration_id, name, unit_price_cents, quantity)
                VALUES (:o, :a, :r, :n, :p, 1)
            """), {"o": order_id, "a": a["id"], "r": r["id"] if a["for_seat"] else None, "n": a["name"],
                   "p": a["price_cents"]})
        audit.record(conn, "booking.addons_after", "registration", r["id"],
                     after={"order_id": order_id, "addons": [a["code"] for a in chosen], "total_cents": total,
                            "by_staff": staff})
    from .integrations import checkout
    url = checkout.open_addon_page(order_id, base_url)
    return {"order_id": order_id, "total_cents": total, "payment_url": url,
            "order_public_id": db.fetch_value("SELECT public_id FROM orders WHERE id = :o", o=order_id)}


def send_link(order_id: int, url: str) -> None:
    """Customer service sends the add-on payment link through GHL (texted and emailed)."""
    import uuid
    from .integrations.outbox import enqueue
    amount = db.fetch_value("SELECT total_cents FROM orders WHERE id = :o", o=order_id)
    with db.transaction() as conn:
        enqueue(conn, "ghl", "send_payment_link", key=f"ghl-payment-link-{order_id}-{uuid.uuid4().hex[:8]}",
                entity_type="order", entity_id=order_id, payload={"order_id": order_id, "url": url, "amount_cents": amount})
