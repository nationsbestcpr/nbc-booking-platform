"""What the Ops Hub still read from or wrote to Enrollware, kept in the booking app instead (migration 0014, 12/2).

  Red Cross class numbers   the CLS of each class: the hub sends them from the Red Cross class list every night
                            (or staff type one); the classes feed returns them.
  Kits that ship            an add-on marked "ships" asks for an address at booking; staff mark it shipped with the
                            carrier and tracking number (Enrollware's Delivery / Date Shipped / Tracking #).
  The saved card            at checkout the buyer's card is saved with Stripe (Stripe shows the customer the terms);
                            staff can charge it for a class change's price difference instead of sending a link
                            (Enrollware's "charge saved card" and "charge, then transfer").
  Card disputes             Stripe's charge.dispute.* events, matched to the payment and booking (Fullsteam's
                            chargeback emails to info@ under Enrollware).
  Extra pay                 special pay for an instructor beside the class's pay record (Enrollware's Hours field).

On the test site and local copies only, until the live site switches it on (app/features.py).
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import date

from sqlalchemy import text
from sqlalchemy.engine import Connection

from . import audit, auth, db
from .features import replacing_enrollware


class ReplacingError(ValueError):
    """Why it can't be done, worded for the person doing it."""


# --- Red Cross class numbers ---------------------------------------------------------------------------------

CLS = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._/-]{0,39}$")


def clean_numbers(raw) -> list[str]:
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or len(raw) > 10:
        raise ReplacingError("Send numbers as a list of up to 10 Red Cross class numbers.")
    out: list[str] = []
    for n in raw:
        n = re.sub(r"\s+", " ", str(n or "")).strip()
        if not n:
            continue
        if not CLS.match(n):
            raise ReplacingError(f"“{n[:40]}” doesn't look like a Red Cross class number.")
        if n not in out:
            out.append(n)
    return out


def set_red_cross_numbers(conn: Connection, session_id: int, numbers: list[str], user_id: int) -> bool:
    """Record a class's Red Cross numbers. Returns whether anything changed."""
    before = conn.execute(text("SELECT red_cross_class_numbers FROM sessions WHERE id = :s FOR NO KEY UPDATE"),
                          {"s": session_id}).scalar_one()
    if list(before or []) == numbers:
        return False
    conn.execute(text("""UPDATE sessions SET red_cross_class_numbers = CAST(:n AS text[]), red_cross_numbers_set_at = now(),
                                red_cross_numbers_set_by_user_id = :u
                          WHERE id = :s"""), {"n": numbers, "u": user_id, "s": session_id})
    audit.record(conn, "class.red_cross_numbers", "session", session_id, before={"numbers": list(before or [])},
                 after={"numbers": numbers})
    return True


# --- Kits that ship -----------------------------------------------------------------------------------------

STATE = re.compile(r"^[A-Z]{2}$")
ZIP = re.compile(r"^[0-9]{5}(-[0-9]{4})?$")


def read_address(form) -> dict:
    """The shipping address from a form or JSON body (ship_name, ship_line1, ship_line2, ship_city, ship_state,
    ship_zip). Raises ReplacingError with what's wrong."""
    a = {k: re.sub(r"\s+", " ", str(form.get(f"ship_{k}") or "")).strip()
         for k in ("name", "line1", "line2", "city", "state", "zip")}
    a["state"] = a["state"].upper()
    if not (a["name"] and a["line1"] and a["city"]):
        raise ReplacingError("Enter who the kit goes to, the street address and the city.")
    if not STATE.match(a["state"]):
        raise ReplacingError("Enter the state as two letters, like VA.")
    if not ZIP.match(a["zip"]):
        raise ReplacingError("Enter a 5-digit ZIP code.")
    return {k: v[:120] for k, v in a.items()}


def add_shipments(conn: Connection, order_id: int, address: dict) -> int:
    """At booking: a shipment for each shipped add-on in the order. Returns how many."""
    return conn.execute(text("""
        INSERT INTO addon_shipments (order_addon_id, ship_to_name, address_line1, address_line2, city, state_code,
                                     postal_code)
        SELECT oa.id, :name, :line1, nullif(:line2, ''), :city, :state, :zip
          FROM order_addons oa JOIN addons a ON a.id = oa.addon_id
         WHERE oa.order_id = :o AND a.ships
        ON CONFLICT (order_addon_id) DO NOTHING
    """), {**address, "o": order_id}).rowcount


SHIPMENT_COLS = """sh.id, sh.status, sh.ship_to_name, sh.address_line1, sh.address_line2, sh.city, sh.state_code,
                   sh.postal_code, sh.carrier, sh.tracking_number, sh.shipped_on, sh.note, sh.created_at, sh.updated_at,
                   oa.name AS item, oa.status AS item_status, o.public_id AS order_id, o.buyer_first_name,
                   o.buyer_last_name, o.buyer_email, o.buyer_phone_e164 AS buyer_phone,
                   r.public_id AS booking_id, r.attendee_first_name, r.attendee_last_name, r.attendee_email,
                   s.public_id AS class_id, s.local_date AS class_date, cf.name AS course_name, m.name AS city_name,
                   sb.display_name AS shipped_by"""
SHIPMENT_JOINS = """FROM addon_shipments sh
          JOIN order_addons oa ON oa.id = sh.order_addon_id
          JOIN orders o ON o.id = oa.order_id
          LEFT JOIN registrations r ON r.id = coalesce(oa.registration_id,
                                                       (SELECT min(x.id) FROM registrations x WHERE x.order_id = o.id))
          LEFT JOIN sessions s ON s.id = r.session_id
          LEFT JOIN course_families cf ON cf.id = s.course_family_id
          LEFT JOIN metros m ON m.id = s.metro_id
          LEFT JOIN user_accounts sb ON sb.id = sh.shipped_by_user_id"""


def shipments(uid: int, status: str, lim: int, after: int) -> list[dict]:
    """Paid shipped add-ons (to_ship first), for the hub's Kits & Supplies desk."""
    statuses = {"to_ship": ["to_ship"], "shipped": ["shipped", "delivered"],
                "all": ["to_ship", "shipped", "delivered", "cancelled"]}[status]
    return db.fetch_all(f"""
        SELECT sh.id AS seq, {SHIPMENT_COLS} {SHIPMENT_JOINS}
         WHERE sh.status = ANY(:st) AND (oa.status = 'paid' OR :st_all)
           AND (s.metro_id IS NULL OR user_has_permission(:uid, 'student.view', s.metro_id))
           AND sh.id > :after
         ORDER BY sh.id LIMIT :lim
    """, st=statuses, st_all=status == "all", uid=uid, after=after, lim=lim)


def _shipment(conn: Connection, shipment_id: int) -> dict:
    row = conn.execute(text("""SELECT sh.*, s.metro_id FROM addon_shipments sh
                                 JOIN order_addons oa ON oa.id = sh.order_addon_id
                                 LEFT JOIN registrations r ON r.order_id = oa.order_id
                                 LEFT JOIN sessions s ON s.id = r.session_id
                                WHERE sh.id = :i ORDER BY r.id LIMIT 1"""), {"i": shipment_id}).mappings().first()
    if row is None:
        raise ReplacingError("There's no such shipment.")
    user = auth.current_user()
    if row["metro_id"] is not None and not user.can("shipping.manage", row["metro_id"]):
        raise PermissionError("Your role can't manage shipping in this city.")
    return dict(row)


def mark_shipped(shipment_id: int, carrier: str, tracking: str, shipped_on: str | None) -> dict:
    carrier, tracking = (carrier or "").strip()[:40], (tracking or "").strip()[:80]
    try:
        day = date.fromisoformat(shipped_on) if shipped_on else date.today()
    except ValueError as exc:
        raise ReplacingError("shipped_on is a date like 2026-12-02.") from exc
    if not tracking:
        raise ReplacingError("Enter the tracking number.")
    with db.transaction() as conn:
        sh = _shipment(conn, shipment_id)
        if sh["status"] == "cancelled":
            raise ReplacingError("This shipment was cancelled.")
        conn.execute(text("""UPDATE addon_shipments SET status = 'shipped', carrier = nullif(:c, ''), tracking_number = :t,
                                    shipped_on = :d, shipped_by_user_id = :u WHERE id = :i"""),
                     {"c": carrier, "t": tracking, "d": day, "u": auth.current_user().id, "i": shipment_id})
        audit.record(conn, "shipping.shipped", "addon_shipment", shipment_id,
                     before={"status": sh["status"]}, after={"carrier": carrier, "tracking": tracking, "on": str(day)})
    return {"id": shipment_id, "status": "shipped", "carrier": carrier or None, "tracking_number": tracking,
            "shipped_on": day}


def change_address(shipment_id: int, address: dict) -> dict:
    with db.transaction() as conn:
        sh = _shipment(conn, shipment_id)
        if sh["status"] != "to_ship":
            raise ReplacingError("This kit has already gone; the address can't change now.")
        conn.execute(text("""UPDATE addon_shipments SET ship_to_name = :name, address_line1 = :line1,
                                    address_line2 = nullif(:line2, ''), city = :city, state_code = :state,
                                    postal_code = :zip WHERE id = :i"""), {**address, "i": shipment_id})
        audit.record(conn, "shipping.address", "addon_shipment", shipment_id,
                     before={k: sh[k] for k in ("address_line1", "city", "state_code", "postal_code")}, after=address)
    return {"id": shipment_id, "status": "to_ship"}


# --- The saved card ------------------------------------------------------------------------------------------

def remember_card(order_id: int, cs: dict) -> bool:
    """After a checkout is paid: keep Stripe's customer and the saved card's id, brand and last 4 on the order.
    Best effort (a failure here never undoes the booking). Returns whether a card was recorded."""
    if not replacing_enrollware() or not cs.get("customer") or not cs.get("payment_intent"):
        return False
    from .integrations import stripe_api
    from .integrations.http import IntegrationError
    try:
        pi = stripe_api._call("GET", f"payment_intents/{cs['payment_intent']}?expand[]=payment_method")
    except IntegrationError:
        return False
    pm = pi.get("payment_method") or {}
    if isinstance(pm, str) or not pm.get("id") or pi.get("setup_future_usage") != "off_session":
        return False
    card = pm.get("card") or {}
    with db.transaction() as conn:
        conn.execute(text("""UPDATE orders SET stripe_customer_id = coalesce(stripe_customer_id, :c),
                                    saved_payment_method_id = :pm, saved_card_brand = :b, saved_card_last4 = :l4,
                                    card_saved_at = now() WHERE id = :o"""),
                     {"c": cs["customer"], "pm": pm["id"], "b": card.get("brand"), "l4": card.get("last4"),
                      "o": order_id})
    return True


def open_charges(r: dict) -> list[dict]:
    """What a booking still has to pay that a saved card could cover: its own order (awaiting payment) and price
    differences from class changes."""
    rows = db.fetch_all("""
        SELECT o.id, o.public_id, o.status, o.total_cents - o.amount_paid_cents AS due_cents, 'booking' AS what
          FROM orders o WHERE o.id = :o AND o.status = 'awaiting_payment' AND o.total_cents > o.amount_paid_cents
        UNION ALL
        SELECT o.id, o.public_id, o.status, o.total_cents - o.amount_paid_cents, 'price_difference'
          FROM registration_transfers t JOIN orders o ON o.id = t.settlement_order_id
         WHERE t.registration_id = :r AND o.status = 'awaiting_payment' AND o.total_cents > o.amount_paid_cents
    """, o=r["order_id"], r=r["id"])
    return rows


def saved_card(order_id: int) -> dict | None:
    return db.fetch_one("""SELECT stripe_customer_id, saved_payment_method_id, saved_card_brand, saved_card_last4,
                                  card_saved_at, livemode
                             FROM orders WHERE id = :o AND saved_payment_method_id IS NOT NULL""", o=order_id)


def charge_saved_card(r: dict, target_order_id: int | None) -> dict:
    """Charge the booking's saved card for what it still owes (a price difference, or its own unpaid order)."""
    from .integrations import checkout, stripe_api
    from .integrations.http import IntegrationError
    due = open_charges(r)
    target = next((d for d in due if target_order_id in (None, d["id"])), None)
    if target is None:
        raise ReplacingError("Nothing is waiting to be paid on this booking.")
    card = saved_card(r["order_id"])
    from .integrations.outbox import is_practice_address
    buyer = db.fetch_value("SELECT buyer_email FROM orders WHERE id = :o", o=r["order_id"])
    testing = checkout.test_checkout() or is_practice_address(buyer)    # practice bookings never reach Stripe
    if card is None and not testing:
        raise ReplacingError("No card was saved for this booking. Send a payment link instead.")
    amount = target["due_cents"]
    intent_id = None
    if not testing:
        try:
            pi = stripe_api._call("POST", "payment_intents", [
                ("amount", str(amount)), ("currency", "usd"), ("customer", card["stripe_customer_id"]),
                ("payment_method", card["saved_payment_method_id"]), ("off_session", "true"), ("confirm", "true"),
                ("description", f"Nation's Best CPR: {target['what'].replace('_', ' ')}"),
                ("metadata[order]", str(target["public_id"])),
            ], idempotency_key=f"saved-card-{target['public_id']}-{amount}")
        except IntegrationError as exc:
            raise ReplacingError(f"The card was refused: {exc}. Send a payment link instead.") from exc
        if pi.get("status") != "succeeded":
            raise ReplacingError("The bank asked the customer to confirm this payment. Send a payment link instead.")
        intent_id = pi["id"]
    with db.transaction() as conn:
        status = conn.execute(text("SELECT status FROM orders WHERE id = :o FOR NO KEY UPDATE"),
                              {"o": target["id"]}).scalar_one()
        if status != "awaiting_payment":
            raise ReplacingError("This was paid a moment ago.")
        checkout._settle_order(conn, target["id"], amount, method="card", reference=None,
                               livemode=bool(card and card["livemode"]), payment_intent=intent_id,
                               recorded_by=auth.current_user().id)
        audit.record(conn, "payment.charge_saved_card", "order", target["id"],
                     after={"amount_cents": amount, "what": target["what"],
                            "card": f"{card['saved_card_brand']} {card['saved_card_last4']}" if card else "test"})
    return {"order_id": target["public_id"], "charged_cents": amount, "what": target["what"],
            "card": {"brand": card["saved_card_brand"], "last4": card["saved_card_last4"]} if card else None}


# --- Card disputes -------------------------------------------------------------------------------------------

def dispute_event(kind: str, obj: dict, livemode: bool) -> str:
    """Stripe's charge.dispute.* event: keep the dispute, match it to the payment, flag the payment."""
    if not replacing_enrollware() or not obj.get("id"):
        return "ignored"
    with db.transaction() as conn:
        pay = conn.execute(text("""SELECT id, order_id FROM payments
                                    WHERE (stripe_charge_id = :ch AND :ch <> '') OR (stripe_payment_intent_id = :pi AND :pi <> '')
                                    ORDER BY id LIMIT 1"""),
                           {"ch": obj.get("charge") or "", "pi": obj.get("payment_intent") or ""}).mappings().first()
        due = (obj.get("evidence_details") or {}).get("due_by")
        status = obj.get("status") or "needs_response"
        closed = status in ("won", "lost", "warning_closed")
        conn.execute(text("""
            INSERT INTO payment_disputes (stripe_dispute_id, payment_id, order_id, stripe_charge_id, amount_cents, reason,
                                          status, evidence_due_by, opened_at, closed_at, livemode, raw)
            VALUES (:id, :p, :o, :ch, :a, :reason, :st, to_timestamp(CAST(:due AS double precision)),
                    coalesce(to_timestamp(CAST(:created AS double precision)), now()),
                    CASE WHEN :closed THEN now() END, :live, CAST(:raw AS jsonb))
            ON CONFLICT (stripe_dispute_id) DO UPDATE
               SET status = EXCLUDED.status, reason = EXCLUDED.reason, amount_cents = EXCLUDED.amount_cents,
                   evidence_due_by = EXCLUDED.evidence_due_by, raw = EXCLUDED.raw,
                   payment_id = coalesce(payment_disputes.payment_id, EXCLUDED.payment_id),
                   order_id = coalesce(payment_disputes.order_id, EXCLUDED.order_id),
                   closed_at = CASE WHEN :closed THEN coalesce(payment_disputes.closed_at, now()) END
        """), {"id": obj["id"], "p": pay["id"] if pay else None, "o": pay["order_id"] if pay else None,
               "ch": obj.get("charge"), "a": int(obj.get("amount") or 0), "reason": obj.get("reason"), "st": status,
               "due": due, "created": obj.get("created"), "closed": closed, "live": livemode,
               "raw": json.dumps(obj)})
        if pay:
            conn.execute(text("""UPDATE payments SET status = CASE WHEN :won THEN 'succeeded' ELSE 'disputed' END,
                                        disputed_at = coalesce(disputed_at, now()) WHERE id = :p"""),
                         {"won": status == "won", "p": pay["id"]})
        else:
            from .integrations import runs
            runs.issue(conn, source="stripe", code="DISPUTE_UNMATCHED", severity="warning", external_ref=obj["id"],
                       message="Stripe reported a card dispute for a payment this app doesn't have.")
    return "processed"


def disputes(uid: int, status: str, lim: int, after: int) -> list[dict]:
    return db.fetch_all("""
        SELECT d.id AS seq, d.id, d.stripe_dispute_id, d.status, d.reason, d.amount_cents, d.evidence_due_by, d.opened_at,
               d.closed_at, d.stripe_charge_id, pm.stripe_payment_intent_id, pm.amount_cents AS payment_cents,
               pm.received_at AS paid_at, o.public_id AS order_id, o.buyer_first_name, o.buyer_last_name,
               o.buyer_email, o.buyer_phone_e164 AS buyer_phone,
               (SELECT json_agg(json_build_object('booking_id', r.public_id, 'class_id', s.public_id,
                                                  'class_date', s.local_date, 'course', cf.name,
                                                  'first_name', r.attendee_first_name, 'last_name', r.attendee_last_name,
                                                  'status', r.status, 'checked_in_at', r.checked_in_at,
                                                  'completed_at', r.completed_at) ORDER BY r.id)
                  FROM registrations r JOIN sessions s ON s.id = r.session_id
                  JOIN course_families cf ON cf.id = s.course_family_id WHERE r.order_id = o.id) AS bookings
          FROM payment_disputes d
          LEFT JOIN payments pm ON pm.id = d.payment_id
          LEFT JOIN orders o ON o.id = d.order_id
          LEFT JOIN LATERAL (SELECT s.metro_id FROM registrations r JOIN sessions s ON s.id = r.session_id
                              WHERE r.order_id = o.id ORDER BY r.id LIMIT 1) m ON true
         WHERE (m.metro_id IS NULL OR user_has_permission(:uid, 'payment.view', m.metro_id))
           AND (:status = 'all' OR (d.closed_at IS NULL) = (:status = 'open'))
           AND d.id > :after
         ORDER BY d.id LIMIT :lim
    """, uid=uid, status=status, after=after, lim=lim)


def dispute_evidence(uid: int, dispute_id: int) -> dict | None:
    """Everything for one dispute's evidence in one answer (Build checklist e25): the dispute, the order and its
    payments and refunds (the receipt), the terms the buyer agreed to (version, when, from which IP and browser),
    and for each seat the class, attendance, completion, certificate and roster signature (when, the name signed,
    the device's IP). Celine's extra items get added here as her list arrives. None when not found or not allowed."""
    d = db.fetch_one("""
        SELECT d.id, d.stripe_dispute_id, d.status, d.reason, d.amount_cents, d.evidence_due_by, d.opened_at,
               d.closed_at, d.stripe_charge_id, d.livemode, d.order_id AS order_pk
          FROM payment_disputes d WHERE d.id = :d""", d=dispute_id)
    if d is None or d["order_pk"] is None:
        return None
    metro = db.fetch_value("""SELECT s.metro_id FROM registrations r JOIN sessions s ON s.id = r.session_id
                               WHERE r.order_id = :o ORDER BY r.id LIMIT 1""", o=d["order_pk"])
    if metro is not None and not db.fetch_value("SELECT user_has_permission(:u, 'payment.view', :m)", u=uid, m=metro):
        return None
    order = db.fetch_one("""
        SELECT o.public_id, o.channel, o.status, o.buyer_first_name, o.buyer_last_name, o.buyer_email,
               o.buyer_phone_e164, o.subtotal_cents, o.discount_cents, o.tax_cents, o.total_cents,
               o.amount_paid_cents, o.amount_refunded_cents, o.created_at, o.paid_at, o.client_ip::text AS client_ip,
               o.client_user_agent, o.promotion_code,
               pv.kind AS terms_kind, pv.version AS terms_version, pv.title AS terms_title
          FROM orders o LEFT JOIN policy_versions pv ON pv.id = o.terms_version_id
         WHERE o.id = :o""", o=d["order_pk"])
    payments = db.fetch_all("""SELECT method, status, amount_cents, received_at, stripe_payment_intent_id,
                                      stripe_charge_id FROM payments WHERE order_id = :o ORDER BY id""", o=d["order_pk"])
    refunds = db.fetch_all("""SELECT amount_cents, reason, status, created_at, processed_at FROM refunds
                               WHERE order_id = :o ORDER BY id""", o=d["order_pk"])
    seats = db.fetch_all("""
        SELECT r.public_id AS booking_id, r.attendee_first_name AS first_name, r.attendee_last_name AS last_name,
               r.attendee_email AS email, r.status, r.unit_price_cents, r.amount_paid_cents, r.checked_in_at,
               r.completed_at, r.certificate_url, r.certificate_recorded_at,
               s.public_id AS class_id, s.starts_at, s.ends_at, s.time_zone, s.status AS class_status,
               cf.name AS course, si.name AS location, si.address_line1, si.city, si.state_code, si.postal_code,
               (SELECT concat_ws(' ', i.first_name, i.last_name) FROM assignments a JOIN instructors i
                  ON i.id = a.instructor_id WHERE a.session_id = s.id AND a.role = 'lead'
                 ORDER BY (a.status = 'assigned') DESC, a.id DESC LIMIT 1) AS instructor,
               rs.signed_at, rs.signed_name, rs.ip::text AS signed_from_ip,
               (SELECT json_agg(json_build_object('from_class', fs.public_id, 'to_class', ts.public_id,
                                                  'when', t.created_at, 'reason', t.reason) ORDER BY t.id)
                  FROM registration_transfers t JOIN sessions fs ON fs.id = t.from_session_id
                  JOIN sessions ts ON ts.id = t.to_session_id WHERE t.registration_id = r.id) AS moves
          FROM registrations r JOIN sessions s ON s.id = r.session_id
          JOIN course_families cf ON cf.id = s.course_family_id JOIN sites si ON si.id = s.site_id
          LEFT JOIN roster_signatures rs ON rs.registration_id = r.id
         WHERE r.order_id = :o ORDER BY r.id""", o=d["order_pk"])
    d.pop("order_pk")
    return {"dispute": d, "order": order, "payments": payments, "refunds": refunds, "seats": seats}


# --- Extra pay for instructors -------------------------------------------------------------------------------

PAY_KINDS = ("extra_pay", "travel", "helper", "correction", "other")


def add_pay(instructor_public_id: str, class_public_id: str | None, kind: str, amount_cents: int, reason: str) -> dict:
    user = auth.current_user()
    if kind not in PAY_KINDS:
        raise ReplacingError(f"kind is one of {', '.join(PAY_KINDS)}.")
    if not isinstance(amount_cents, int) or amount_cents == 0 or abs(amount_cents) > 1_000_00:
        raise ReplacingError("amount_cents is a whole number of cents, not 0, up to $1,000.")
    if not (reason or "").strip():
        raise ReplacingError("Say what the pay is for (reason).")
    with db.transaction() as conn:
        inst = conn.execute(text("""SELECT id, home_metro_id FROM instructors
                                     WHERE public_id = CAST(:p AS uuid)"""), {"p": instructor_public_id}).mappings().first() \
            if _uuid(instructor_public_id) else None
        if inst is None:
            raise ReplacingError("There's no such instructor.")
        sess = None
        if class_public_id:
            sess = conn.execute(text("SELECT id, metro_id FROM sessions WHERE public_id = CAST(:p AS uuid)"),
                                {"p": class_public_id}).mappings().first() if _uuid(class_public_id) else None
            if sess is None:
                raise ReplacingError("There's no such class.")
        metro = sess["metro_id"] if sess else inst["home_metro_id"]
        if not user.can("pay.adjust", metro):
            raise PermissionError("Your role can't add pay in this city.")
        record = conn.execute(text("""SELECT id FROM pay_records WHERE instructor_id = :i AND session_id = :s
                                       ORDER BY id LIMIT 1"""), {"i": inst["id"], "s": sess["id"]}).scalar() if sess else None
        aid = conn.execute(text("""
            INSERT INTO pay_adjustments (instructor_id, session_id, pay_record_id, kind, amount_cents, reason,
                                         created_by_user_id)
            VALUES (:i, :s, :pr, :k, :a, :r, :u) RETURNING id
        """), {"i": inst["id"], "s": sess["id"] if sess else None, "pr": record, "k": kind, "a": amount_cents,
               "r": reason.strip()[:500], "u": user.id}).scalar_one()
        audit.record(conn, "pay.adjust", "pay_adjustment", aid,
                     after={"instructor": instructor_public_id, "class": class_public_id, "kind": kind,
                            "amount_cents": amount_cents, "reason": reason.strip()[:500]})
    return {"id": aid, "status": "to_pay", "pay_record_linked": record is not None}


def decide_pay(adjustment_id: int, status: str) -> dict:
    if status not in ("paid", "void"):
        raise ReplacingError("status is paid or void.")
    user = auth.current_user()
    with db.transaction() as conn:
        row = conn.execute(text("""SELECT a.id, a.status, coalesce(s.metro_id, i.home_metro_id) AS metro_id
                                     FROM pay_adjustments a JOIN instructors i ON i.id = a.instructor_id
                                     LEFT JOIN sessions s ON s.id = a.session_id
                                    WHERE a.id = :a FOR NO KEY UPDATE OF a"""), {"a": adjustment_id}).mappings().first()
        if row is None:
            raise ReplacingError("There's no such pay line.")
        if not user.can("pay.adjust", row["metro_id"]):
            raise PermissionError("Your role can't change pay in this city.")
        if row["status"] != "to_pay":
            raise ReplacingError("This pay line was already marked " + row["status"] + ".")
        conn.execute(text("""UPDATE pay_adjustments SET status = :st, decided_by_user_id = :u,
                                    paid_at = CASE WHEN :st = 'paid' THEN now() END WHERE id = :a"""),
                     {"st": status, "u": user.id, "a": adjustment_id})
        audit.record(conn, f"pay.adjust_{status}", "pay_adjustment", adjustment_id, before={"status": "to_pay"},
                     after={"status": status})
    return {"id": adjustment_id, "status": status}


def pay_feed(uid: int, dfrom: str, dto: str, lim: int, after: int) -> list[dict]:
    """Class pay records and extra pay lines for classes (or added) in the window, with the instructor and class."""
    return db.fetch_all("""
        SELECT * FROM (
          SELECT 'r' || pr.id AS key, pr.id AS seq, 'class_pay' AS kind, pr.status, pr.amount_cents, pr.role,
                 NULL::text AS reason, pr.created_at, i.public_id AS instructor_id,
                 coalesce(i.full_name, i.first_name || ' ' || i.last_name) AS instructor, s.public_id AS class_id,
                 s.local_date AS class_date, cf.name AS course_name, si.name AS site_name, s.metro_id,
                 NULL::bigint AS adjustment_id, NULL::timestamptz AS paid_at
            FROM pay_records pr JOIN instructors i ON i.id = pr.instructor_id
            JOIN sessions s ON s.id = pr.session_id JOIN course_families cf ON cf.id = s.course_family_id
            JOIN sites si ON si.id = s.site_id
           WHERE s.local_date BETWEEN CAST(:f AS date) AND CAST(:t AS date)
          UNION ALL
          SELECT 'a' || a.id, a.id + 1000000000, a.kind, a.status, a.amount_cents, NULL, a.reason, a.created_at,
                 i.public_id, coalesce(i.full_name, i.first_name || ' ' || i.last_name), s.public_id, s.local_date,
                 cf.name, si.name, coalesce(s.metro_id, i.home_metro_id), a.id, a.paid_at
            FROM pay_adjustments a JOIN instructors i ON i.id = a.instructor_id
            LEFT JOIN sessions s ON s.id = a.session_id LEFT JOIN course_families cf ON cf.id = s.course_family_id
            LEFT JOIN sites si ON si.id = s.site_id
           WHERE coalesce(s.local_date, a.created_at::date) BETWEEN CAST(:f AS date) AND CAST(:t AS date)
        ) x
         WHERE (x.metro_id IS NULL OR user_has_permission(:uid, 'pay.view_all', x.metro_id)) AND x.seq > :after
         ORDER BY x.seq LIMIT :lim
    """, uid=uid, f=dfrom, t=dto, after=after, lim=lim)


def _uuid(v: str | None) -> bool:
    try:
        uuid.UUID(str(v))
        return True
    except ValueError:
        return False
