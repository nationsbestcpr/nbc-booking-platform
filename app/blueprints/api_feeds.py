"""Bulk read-only feeds (`/api/v1/feeds/...`): classes, registrations and payments, page by page.

They let a reporting tool keep its own copy of the booking engine's data, the way the NBC Ops Hub kept a copy of
Enrollware's exports (the Ops Hub sandbox loads them in place of the Enrollware collector). Read only: nothing here
changes anything. Each feed is limited to the cities the staff member covers, like every other call.

Bids (`/feeds/bids`) replace Enrollware's instructor bidding on the Ops Hub's Bidding & Assignments desk.

Paging: `limit` (up to 1000) and `after` (the `next` value of the previous page). Every feed takes `from` and `to`
(class dates, YYYY-MM-DD); registrations and payments also take `since` (ISO time: only rows changed since then).
"""

from __future__ import annotations

from datetime import date, timedelta

from flask import request

from .. import auth, bidding, db
from .api import _day, bp, needs, ok, refuse


def _window() -> tuple[str, str] | None:
    a = request.args
    dfrom = _day(a.get("from")) or (date.today() - timedelta(days=60)).isoformat()
    dto = _day(a.get("to")) or (date.today() + timedelta(days=400)).isoformat()
    return (dfrom, dto) if dfrom <= dto else None


def _page() -> tuple[int, int]:
    return min(max(request.args.get("limit", 500, type=int), 1), 1000), max(request.args.get("after", 0, type=int), 0)


def _since() -> str | None:
    raw = request.args.get("since", "")
    return raw if raw and len(raw) <= 40 and raw[:4].isdigit() else None


@bp.get("/feeds/classes")
@needs("class.view")
def feed_classes():
    """Every class in the window (cancelled ones too), with its courses (listings), prices and seats sold per course,
    its place as Airtable names it, and its instructors."""
    window = _window()
    if not window:
        return refuse(400, "from is after to.")
    lim, after = _page()
    rows = db.fetch_all("""
        SELECT s.id AS seq, s.public_id, s.starts_at, s.ends_at, s.time_zone, s.local_date, s.status, s.is_published,
               s.cancel_reason, s.delivery_mode, s.updated_at,
               s.roster_verified_at, s.class_over_at, s.finalized_at, s.class_notes,   -- 0034: class day, finalized
 cf.code AS course_family, cf.name AS course_family_name,
               s.red_cross_class_numbers,
               si.name AS site_name, si.city AS site_city, m.name AS city_name, m.state_code,
               lis.location_name AS airtable_location_name,
               av.seat_limit, av.sold_seats, av.held_seats, av.external_seats, av.waitlist_count,
               coalesce(li.full_name, s.airtable_lead_instructor) AS lead_instructor,
               (SELECT json_agg(json_build_object(
                         'name', coalesce(ai.full_name, ai.first_name || ' ' || ai.last_name),
                         'role', CASE a.role WHEN 'co' THEN 'helper' ELSE a.role END,
                         'confirmed_at', a.confirmed_at,
                         -- an open "I can't teach it" from the portal (the reason), for the hub's Confirmations desk
                         'cant_teach', (SELECT coalesce(nullif(ir.reason, ''), 'no reason given') FROM instructor_requests ir
                                         WHERE ir.assignment_id = a.id AND ir.kind = 'cant_teach' AND ir.status = 'open'
                                         ORDER BY ir.id DESC LIMIT 1)) ORDER BY a.role DESC)
                  FROM assignments a JOIN instructors ai ON ai.id = a.instructor_id
                 WHERE a.session_id = s.id AND a.status IN ('assigned', 'completed')) AS instructors,
               (SELECT json_agg(json_build_object(
                         'code', p.code, 'short_name', p.short_name, 'name', p.name, 'delivery_mode', p.delivery_mode,
                         'price_cents', sp.price_cents,
                         'sold', (SELECT count(*) FROM registrations r WHERE r.session_id = s.id
                                    AND r.product_id = p.id AND is_seat_consuming(r.status)))
                         ORDER BY p.sort_order, p.id)
                  FROM session_products sp JOIN products p ON p.id = sp.product_id
                 WHERE sp.session_id = s.id) AS products
          FROM sessions s
          JOIN metros m ON m.id = s.metro_id
          JOIN sites si ON si.id = s.site_id
          JOIN course_families cf ON cf.id = s.course_family_id
          JOIN session_availability av ON av.session_id = s.id
          LEFT JOIN location_instructor_settings lis ON lis.site_id = s.site_id
          LEFT JOIN session_instructor_details sid ON sid.session_id = s.id
          LEFT JOIN instructors li ON li.id = sid.lead_instructor_id
         WHERE user_has_permission(:uid, 'class.view', s.metro_id)
           AND s.local_date BETWEEN CAST(:f AS date) AND CAST(:t AS date)
           AND s.source_deleted_at IS NULL AND s.id > :after
         ORDER BY s.id LIMIT :lim
    """, uid=auth.current_user().id, f=window[0], t=window[1], after=after, lim=lim)
    nxt = rows[-1]["seq"] if len(rows) == lim else None
    for r in rows:
        r.pop("seq")
    return ok(rows, count=len(rows), next=nxt)


@bp.get("/feeds/registrations")
@needs("student.view")
def feed_registrations():
    """Every seat in classes in the window (any status), with its student, its order's money, add-ons and notes."""
    window = _window()
    if not window:
        return refuse(400, "from is after to.")
    lim, after = _page()
    rows = db.fetch_all("""
        SELECT r.id AS seq, r.public_id, s.public_id AS class_id, s.local_date AS class_date, p.code AS product_code,
               p.short_name AS product_short_name, r.status, r.cancel_reason_code, r.cancel_reason,
               r.attendee_first_name AS first_name, r.attendee_last_name AS last_name, r.attendee_email AS email,
               r.attendee_phone_e164 AS phone, r.unit_price_cents, r.discount_cents, r.amount_paid_cents,
               r.amount_refunded_cents, r.is_bring_a_friend, r.checked_in_at, r.completed_at, r.cancelled_at,
               coalesce(r.confirmed_at, r.created_at) AS registered_at, r.updated_at,
               r.virtual_kit,                      -- 0033: a virtual class: 'bought' (see addons.shipping) or 'own'

               o.public_id AS order_id, o.channel, o.status AS order_status, o.total_cents AS order_total_cents,
               o.amount_paid_cents AS order_paid_cents, o.amount_refunded_cents AS order_refunded_cents,
               CASE WHEN o.status = 'awaiting_payment' THEN greatest(o.total_cents - o.amount_paid_cents, 0) ELSE 0 END
                 AS balance_due_cents,
               o.promotion_code, o.buyer_first_name, o.buyer_last_name, o.buyer_email, o.buyer_company,
               (SELECT json_agg(json_build_object('name', oa.name, 'cents', oa.unit_price_cents * oa.quantity - oa.discount_cents,
                                                  'shipping', CASE WHEN sh.id IS NOT NULL THEN json_build_object(
                                                    'shipment_id', sh.id, 'status', sh.status, 'ship_to_name', sh.ship_to_name,
                                                    'address_line1', sh.address_line1, 'address_line2', sh.address_line2,
                                                    'city', sh.city, 'state', sh.state_code, 'zip', sh.postal_code,
                                                    'carrier', sh.carrier, 'tracking_number', sh.tracking_number,
                                                    'shipped_on', sh.shipped_on) END))
                  FROM order_addons oa LEFT JOIN addon_shipments sh ON sh.order_addon_id = oa.id WHERE oa.order_id = o.id AND (oa.registration_id IS NULL OR oa.registration_id = r.id)
                   AND oa.status IN ('paid', 'pending')) AS addons,
               (SELECT string_agg(n.body, ' | ' ORDER BY n.id) FROM notes n WHERE n.registration_id = r.id) AS notes
          FROM registrations r
          JOIN orders o ON o.id = r.order_id
          JOIN sessions s ON s.id = r.session_id
          JOIN products p ON p.id = r.product_id
         WHERE user_has_permission(:uid, 'student.view', s.metro_id)
           AND s.local_date BETWEEN CAST(:f AS date) AND CAST(:t AS date)
           AND r.status NOT IN ('pending', 'expired')
           AND (CAST(:since AS timestamptz) IS NULL OR r.updated_at >= CAST(:since AS timestamptz)
                OR o.updated_at >= CAST(:since AS timestamptz))
           AND r.id > :after
         ORDER BY r.id LIMIT :lim
    """, uid=auth.current_user().id, f=window[0], t=window[1], since=_since(), after=after, lim=lim)
    nxt = rows[-1]["seq"] if len(rows) == lim else None
    for r in rows:
        r.pop("seq")
    return ok(rows, count=len(rows), next=nxt)


@bp.get("/feeds/payments")
@needs("payment.view")
def feed_payments():
    """Money in and out: payments (card, invoice, manual) and refunds, each with its order's class and buyer.
    `from` / `to` here are the dates the money moved."""
    a = request.args
    dfrom = _day(a.get("from")) or (date.today() - timedelta(days=60)).isoformat()
    dto = _day(a.get("to")) or (date.today() + timedelta(days=1)).isoformat()
    lim, after = _page()
    rows = db.fetch_all("""
        SELECT * FROM (
          SELECT 'p' || pm.id AS key, pm.id AS seq, 'payment' AS kind, pm.method, pm.status, pm.amount_cents,
                 coalesce(pm.received_at, pm.created_at) AS at, pm.stripe_payment_intent_id AS reference,
                 o.public_id AS order_id, o.buyer_first_name, o.buyer_last_name, o.buyer_email, s.public_id AS class_id,
                 s.local_date AS class_date, s.metro_id
            FROM payments pm JOIN orders o ON o.id = pm.order_id
            LEFT JOIN LATERAL (SELECT session_id FROM registrations WHERE order_id = o.id ORDER BY id LIMIT 1) r1 ON true
            LEFT JOIN sessions s ON s.id = r1.session_id
           WHERE pm.status IN ('succeeded', 'disputed')
          UNION ALL
          SELECT 'r' || rf.id, rf.id + 1000000000, 'refund', 'card', rf.status, -rf.amount_cents,
                 coalesce(rf.processed_at, rf.created_at), rf.stripe_refund_id,
                 o.public_id, o.buyer_first_name, o.buyer_last_name, o.buyer_email, s.public_id, s.local_date, s.metro_id
            FROM refunds rf JOIN orders o ON o.id = rf.order_id
            LEFT JOIN registrations r ON r.id = rf.registration_id
            LEFT JOIN LATERAL (SELECT session_id FROM registrations WHERE order_id = o.id ORDER BY id LIMIT 1) r1 ON true
            LEFT JOIN sessions s ON s.id = coalesce(r.session_id, r1.session_id)
           WHERE rf.status = 'succeeded'
        ) x
         WHERE (x.metro_id IS NULL OR user_has_permission(:uid, 'payment.view', x.metro_id))
           AND x.at::date BETWEEN CAST(:f AS date) AND CAST(:t AS date) AND x.seq > :after
         ORDER BY x.seq LIMIT :lim
    """, uid=auth.current_user().id, f=dfrom, t=dto, after=after, lim=lim)
    nxt = rows[-1]["seq"] if len(rows) == lim else None
    for r in rows:
        r.pop("seq")
        r.pop("metro_id")
    return ok(rows, count=len(rows), next=nxt)


BID_STATUSES = {"live": ["open", "chosen"], "all": ["open", "chosen", "awarded", "cancelled"],
                "open": ["open"], "chosen": ["chosen"], "awarded": ["awarded"], "cancelled": ["cancelled"]}


@bp.get("/feeds/bids")
@needs("teaching.coverage_view")
def feed_bids():
    """Classes open for instructor requests (or chosen, awarded, closed: `status` live | all | open | chosen |
    awarded | cancelled; default live), each with its class and every request: the instructor, when they asked, its
    status, and the facts NBC sees beside it (tier, reliability, HUB member, taught or pre-approved here, classes in
    the next 30 days, certification expiry). Paged by offer (`limit`, `after`)."""
    statuses = BID_STATUSES.get(request.args.get("status", "live"))
    if statuses is None:
        return refuse(400, "status is live, all, open, chosen, awarded or cancelled.")
    lim, after = _page()
    rows = bidding.feed(auth.current_user().id, lim, after, statuses)
    nxt = rows[-1]["seq"] if len(rows) == lim else None
    for r in rows:
        r.pop("seq")
    return ok(rows, count=len(rows), next=nxt)
