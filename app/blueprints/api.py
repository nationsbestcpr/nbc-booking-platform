"""The booking engine's API (/api/v1): how the NBC Ops Hub and other tools read and change bookings.

The booking app itself keeps only user management, the instructor portal and
the student portal. Everything the desk does (find a student, refunds and their
approval, moving and cancelling seats, phone and invoice bookings, attendance,
the waiting list) is here, for the Ops Hub's screens to call. The full list,
with examples, is docs/api.md.

Every call sends two headers:

    Authorization: Bearer nbc_<prefix>_<secret>     the tool's key (Superadmin → API keys)
    X-Acting-User: jane@nationsbestcpr.com          the staff member the call is for

The call runs as that staff member (their roles and cities), limited to the
key's permissions. The database still refuses what their roles don't allow
(large refunds, extra seats), and every change is in the action log under
their name, marked with the key it came through. Bodies are JSON; money is
integer cents; times are ISO 8601 with their offset.
"""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import wraps
from typing import Any, Callable

from flask import Blueprint, Response, abort, g, jsonify, request
from sqlalchemy import text
from werkzeug.exceptions import HTTPException

from .. import (alerts, apikeys, attendance, audit, auth, bidding, certified_helpers, class_changes, db, desk,
               desk_actions,
               enrollware_history, instructor_portal, instructor_writeback, refunds, selfservice, waitlist)
from . import console
from .. import history as trails

bp = Blueprint("api", __name__, url_prefix="/api/v1")

VERSION = "1.0"


# --- Plumbing ------------------------------------------------------------------------

def plain(value: Any) -> Any:
    """JSON-ready: ISO times, strings for ids, numbers for decimals."""
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [plain(v) for v in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (bytes, memoryview)):
        return None
    return value


def ok(data: Any = None, status: int = 200, **extra) -> Response:
    body = {"data": plain(data)} if data is not None else {}
    body.update(plain(extra))
    res = jsonify(body)
    res.status_code = status
    return res


def refuse(status: int, message: str) -> Response:
    res = jsonify({"error": {"status": status, "message": message}})
    res.status_code = status
    return res


@bp.errorhandler(HTTPException)
def _http_error(exc: HTTPException):
    messages = {401: "Send a valid API key: Authorization: Bearer nbc_…",
                403: "The key or the staff member named in X-Acting-User isn't allowed to do this.",
                404: "Not found, or in a city the staff member doesn't cover.",
                405: "That method isn't allowed here."}
    default = exc.description == type(exc).description
    return refuse(exc.code or 500, messages[exc.code] if default and exc.code in messages else exc.description)


@bp.before_request
def _authenticate():
    if request.endpoint == "api.index":
        return None
    raw = request.headers.get("Authorization", "")
    key = apikeys.verify(raw[7:].strip()) if raw.startswith("Bearer ") else None
    if key is None:
        return refuse(401, "Send a valid API key: Authorization: Bearer nbc_…")
    acting = request.headers.get("X-Acting-User", "")
    user = apikeys.acting_user(key, acting, request.headers.get("X-Acting-Name", ""))
    if user is None:
        return refuse(403, "The booking app has no Ops Hub service account to act for this person "
                           "(it is made by the 0031 migration).")
    g.current_user = user
    return None


def needs(*permissions: str) -> Callable:
    """The key and the person must allow at least one of these (the exact city is checked inside)."""
    def decorator(view: Callable) -> Callable:
        @wraps(view)
        def wrapped(*args, **kwargs):
            user = auth.current_user()
            if not any(p in user.permissions for p in permissions):
                missing = " or ".join(permissions)
                return refuse(403, f"Needs {missing}: the key must allow it and {user.email} must hold it.")
            return view(*args, **kwargs)
        wrapped.permissions = permissions         # read by the access list (docs/api.md, /api/v1)
        return wrapped
    return decorator


def body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def in_city(permission: str, metro_id: int) -> None:
    if not auth.current_user().can(permission, metro_id):
        abort(403)


def cents(value: Any) -> int | None:
    """Integer cents from a JSON body (an int, or a whole-number string)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and 0 <= value <= 10_000_000:
        return value
    if isinstance(value, str) and re.fullmatch(r"\d{1,8}", value.strip()):
        return int(value.strip())
    return None


def base_url() -> str:
    return console._base_url()


def seat_ref(registration_id: int) -> str:
    return str(db.fetch_value("SELECT public_id FROM registrations WHERE id = :r", r=registration_id))


def class_or_404(public_id: str) -> dict:
    return console._class_or_404(public_id)


def session_id_from(public_id: Any) -> int | None:
    if not isinstance(public_id, str) or not re.fullmatch(r"[0-9a-fA-F-]{36}", public_id):
        return None
    return db.fetch_value("SELECT id FROM sessions WHERE public_id = CAST(:p AS uuid)", p=public_id)


# --- About this key ------------------------------------------------------------------

@bp.get("")
def index():
    """No key needed: what this API is and where its access list is."""
    return ok({"name": "NBC booking engine API", "version": VERSION, "docs": "docs/api.md",
               "auth": ["Authorization: Bearer nbc_<prefix>_<secret>", "X-Acting-User: <the person's email>",
                        "X-Acting-Name: <their name> (optional)"]})


@bp.get("/me")
def me():
    """The key and the staff member this call acts for, with what they may do."""
    user = auth.current_user()
    return ok({"key": {"name": user.key.name, "prefix": user.key.prefix,
                       "permissions": sorted(user.key.permissions)},
               "acting_user": {"email": user.email, "name": user.display_name,
                               "roles": [{"code": r["code"], "name": r["name"], "city_id": r["scope_metro_id"]}
                                         for r in user.roles],
                               "permissions": sorted(user.permissions)},
               # 0031: the Ops Hub's service account acting for someone without a booking-app account
               "acting_for": user.on_behalf_of})


# --- Classes -------------------------------------------------------------------------

@bp.get("/classes")
@needs("class.view")
def classes():
    """Classes in the staff member's cities with live seats (filters: city, course, status, from, to, full)."""
    a = request.args
    rows = db.fetch_all("""
        SELECT s.public_id, s.starts_at, s.ends_at, s.time_zone, s.local_date, s.status, s.is_published,
               s.delivery_mode, s.location_type, cf.code AS course_code, cf.name AS course_name,
               si.name AS site_name, m.slug AS city, m.name AS city_name,
               av.sold_seats, av.held_seats, av.seat_limit, av.seats_left, av.waitlist_count,
               CASE WHEN li.id IS NOT NULL OR s.airtable_lead_instructor IS NOT NULL THEN
                 json_build_object('id', li.public_id, 'name', coalesce(li.full_name, s.airtable_lead_instructor))
               END AS lead_instructor,
               sid.instructor_assigned, sid.availability_status AS instructor_availability_status,
               sid.performance_tier AS instructor_performance_tier,
               (SELECT json_agg(json_build_object(
                         'id', ai.public_id, 'name', coalesce(ai.full_name, ai.first_name || ' ' || ai.last_name),
                         'role', CASE a.role WHEN 'co' THEN 'helper' ELSE a.role END,
                         'confirmed_at', a.confirmed_at,
                         'cant_teach', (SELECT json_build_object('request_id', r.id, 'reason', r.reason, 'sent_at', r.created_at)
                                          FROM instructor_requests r WHERE r.assignment_id = a.id
                                           AND r.kind = 'cant_teach' AND r.status = 'open' LIMIT 1))
                         ORDER BY a.role DESC)
                  FROM assignments a JOIN instructors ai ON ai.id = a.instructor_id
                 WHERE a.session_id = s.id AND a.status IN ('assigned', 'completed')) AS instructors,
               (SELECT count(*) FROM roster_signatures rs WHERE rs.session_id = s.id) AS signed
          FROM sessions s
          JOIN metros m ON m.id = s.metro_id
          JOIN sites si ON si.id = s.site_id
          JOIN course_families cf ON cf.id = s.course_family_id
          JOIN session_availability av ON av.session_id = s.id
          LEFT JOIN session_instructor_details sid ON sid.session_id = s.id
          LEFT JOIN instructors li ON li.id = sid.lead_instructor_id
         WHERE user_has_permission(:uid, 'class.view', s.metro_id)
           AND (:city = '' OR m.slug = :city)
           AND (:course = '' OR cf.code = :course)
           AND (:status = '' OR s.status = :status)
           AND (CAST(:dfrom AS date) IS NULL OR s.local_date >= CAST(:dfrom AS date))
           AND (CAST(:dto AS date) IS NULL OR s.local_date <= CAST(:dto AS date))
           AND (:full = '' OR (:full = 'yes') = (av.seats_left <= 0))
         ORDER BY s.starts_at, s.id
         LIMIT :lim OFFSET :off
    """, uid=auth.current_user().id, city=a.get("city", ""), course=a.get("course", ""),
        status=a.get("status", ""), dfrom=_day(a.get("from")) or (None if a.get("from") else date.today()),
        dto=_day(a.get("to")), full=a.get("full", "") if a.get("full") in ("yes", "no") else "",
        lim=min(max(a.get("limit", 100, type=int), 1), 500), off=max(a.get("offset", 0, type=int), 0))
    return ok(rows, count=len(rows))


def _day(raw: str | None) -> str | None:
    return raw if raw and re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw) else None


@bp.get("/classes/<public_id>")
@needs("class.view", "student.view")
def class_detail(public_id: str):
    """One class: its students with attendance, its waiting list, and what may be done to it."""
    user = auth.current_user()
    s = class_or_404(public_id)
    can = attendance.access(s)
    students = attendance.roster(s["id"])
    if not can["contacts"]:
        for st in students:
            st.pop("attendee_email", None)
            st.pop("attendee_phone_e164", None)
    signed = instructor_portal.signatures(s["id"])
    for st in students:
        sg = signed.get(st["id"])
        st["signed_at"] = sg["signed_at"] if sg else None
        st["signed_name"] = sg["signed_name"] if sg else None
        st.pop("id", None)
    waiting = db.fetch_all("""
        SELECT q.id, q.first_name, q.last_name, q.party_size, q.status, q.position, q.joined_at
          FROM waitlist_queue q WHERE q.session_id = :s ORDER BY q.position
    """, s=s["id"]) if user.can("waitlist.view", s["metro_id"]) else None
    out = {k: v for k, v in s.items() if k not in ("id", "metro_id", "course_family_id")}
    out["helper_instructor"] = class_changes.co_status(s["id"])
    out["instructor_history"] = db.fetch_all("""
        SELECT a.role, a.status, a.awarded_at, a.confirmed_at, a.released_at, a.released_by, a.release_reason,
               a.unassign_reported_at, i.public_id AS instructor_id, i.first_name, i.last_name,
               CASE WHEN a.released_at IS NOT NULL
                    THEN round(CAST(extract(epoch FROM (se.starts_at - a.released_at)) / 3600 AS numeric), 1) END
                 AS notice_hours
          FROM assignments a JOIN instructors i ON i.id = a.instructor_id JOIN sessions se ON se.id = a.session_id
         WHERE a.session_id = :s ORDER BY a.awarded_at""", s=s["id"])
    from ..integrations import checkout as _co
    bookable = _co.bookable_session(public_id)            # 12/29: the course options, for the hub's phone booking
    out["offers"] = [{k: o.get(k) for k in ("id", "name", "short_name", "price_cents")}
                     for o in (bookable or {}).get("offers", [])]
    out["on_sale"] = bool(bookable and bookable.get("on_sale"))
    return ok({**out, "students": students, "waiting_list": waiting,
               "can": {"mark_attendance": can["can_mark"], "finish": can["can_finish"], "export": can["can_export"],
                       "move_everyone": s["status"] == "cancelled" and user.can("booking.transfer_bulk",
                                                                                 s["metro_id"])}})


@bp.post("/classes/<public_id>/unassigned")
@needs("teaching.award", "teaching.helper_assign")
def class_unassigned(public_id: str):
    """The Ops Hub unassigned an instructor: {"instructor_id" (or an Airtable record id), "at" (ISO 8601, the Ops
    Hub's action time), "reason"}. Kept for the 24-hour pay rule; Airtable still decides who teaches."""
    b = body()
    try:
        at = datetime.fromisoformat(str(b.get("at", "")).replace("Z", "+00:00"))
    except ValueError:
        at = None
    if at is not None and at.tzinfo is None:
        at = None
    try:
        return ok(class_changes.record_unassign(public_id, str(b.get("instructor_id", "")).strip(), at,
                                                str(b.get("reason", ""))))
    except class_changes.ChangeError as exc:
        return refuse(400, str(exc))


@bp.post("/classes/<public_id>/replace")
@needs("class.change")
def class_replace(public_id: str):
    """Replace a class with another (new date, time or place): {"to_class", "what_changed" (date | time | location |
    several), "note"}. Each student gets an Accept link (GHL); until they accept they stay in this class."""
    b = body()
    try:
        return ok(class_changes.replace(public_id, str(b.get("to_class", "")), str(b.get("what_changed", "")),
                                        str(b.get("note", ""))), 201)
    except class_changes.ChangeError as exc:
        return refuse(400, str(exc))


@bp.put("/classes/<public_id>/join")
@needs("class.change")
def class_join(public_id: str):
    """A virtual class's joining details (0033): {"join_url": "https://zoom.us/j/...", "join_notes": "..."}. The booked
    students see them on their booking and in the confirmation; empty join_url goes back to the default text."""
    from .. import virtual
    s = class_or_404(public_id)
    if s["delivery_mode"] != "virtual":
        return refuse(400, "Only a virtual class has a Zoom link.")
    b = body()
    try:
        with db.transaction() as conn:
            change = virtual.set_join(conn, s["id"], str(b.get("join_url") or ""), str(b.get("join_notes") or ""))
            audit.record(conn, "class.join_link", "session", s["id"], before=change["before"], after=change["after"])
    except virtual.VirtualError as exc:
        return refuse(400, str(exc))
    return ok({"class_id": public_id, **virtual.join_info(s["id"])})


@bp.get("/classes/<public_id>/changes")
@needs("class.view")
def class_change_list(public_id: str):
    """The class's changes (as the old or the new class) with each student's answer: waiting, accepted, declined."""
    class_or_404(public_id)
    return ok(class_changes.changes_for(auth.current_user(), public_id))


@bp.get("/classes/<public_id>/history")
@needs("class.view")
def class_history(public_id: str):
    """The class's history trail, newest first: changes, instructors, students booked, moved and cancelled (12/29)."""
    s = class_or_404(public_id)
    return ok([{k: e[k] for k in ("when", "text", "who")} | {"at": e["at"].isoformat()}
               for e in trails.class_trail(s["id"], "staff")])


@bp.get("/courses")
@needs("class.view", "corporate.manage")
def course_list():
    """The courses, for pick lists (a company code's courses): [{code, name}] (12/29)."""
    return ok(db.fetch_all("SELECT code, name FROM course_families ORDER BY name"))


@bp.get("/classes/<public_id>/class-list.csv")
@needs("class.roster_export")
def class_list(public_id: str):
    """The class list for the Red Cross (CSV)."""
    s = class_or_404(public_id)
    try:
        csv = attendance.export_csv(s)
    except attendance.AttendanceError as exc:
        return refuse(403, str(exc))
    return Response(csv, mimetype="text/csv")


@bp.post("/classes/<public_id>/attendance")
@needs("booking.attendance")
def class_attendance(public_id: str):
    """Mark one seat checked in, Complete, No show or cleared."""
    s = class_or_404(public_id)
    b = body()
    try:
        done = attendance.mark(s, str(b.get("seat", "")), str(b.get("mark", "")))
    except attendance.AttendanceError as exc:
        return refuse(400, str(exc))
    return ok(done)


@bp.post("/classes/<public_id>/finish")
@needs("booking.attendance")
def class_finish(public_id: str):
    """Finish the class: grades are final and instructor pay records are made."""
    s = class_or_404(public_id)
    try:
        return ok(attendance.finish(s))
    except attendance.AttendanceError as exc:
        return refuse(400, str(exc))


@bp.post("/classes/<public_id>/move-all")
@needs("booking.transfer_bulk")
def class_move_all(public_id: str):
    """Move every student of a cancelled class to another class."""
    s = class_or_404(public_id)
    in_city("booking.transfer_bulk", s["metro_id"])
    b = body()
    to = session_id_from(b.get("to_class"))
    if not to:
        return refuse(400, "Send to_class: the id of the class to move everyone to.")
    try:
        return ok(desk.move_class(s["id"], to_session_id=to, note=str(b.get("note", ""))[:500]))
    except desk.DeskError as exc:
        return refuse(400, str(exc))


@bp.post("/classes/<public_id>/bookings")
@needs("booking.create_phone", "booking.create_invoice")
def class_book(public_id: str):
    """Book by phone (a payment link by text and email) or on an invoice. Card details never come here."""
    from ..integrations import checkout
    user = auth.current_user()
    s = checkout.bookable_session(public_id)
    if not s:
        abort(404)
    b = body()
    how = b.get("how")
    if how not in ("phone", "invoice"):
        return refuse(400, "Send how: \"phone\" (payment link) or \"invoice\".")
    in_city(f"booking.create_{how}", s["metro_id"])
    buyer_in = b.get("buyer") if isinstance(b.get("buyer"), dict) else {}
    phone = checkout.normalise_phone(buyer_in.get("phone"))
    buyer = checkout.Person(str(buyer_in.get("first_name", "")).strip(), str(buyer_in.get("last_name", "")).strip(),
                            str(buyer_in.get("email", "")).strip().lower(), phone or None)
    if not (buyer.first_name and buyer.last_name and checkout.EMAIL.match(buyer.email)):
        return refuse(400, "Send buyer.first_name, buyer.last_name and buyer.email.")
    if phone == "" or (how == "phone" and not phone):
        return refuse(400, "Send a valid mobile number in buyer.phone: the payment link goes by text and email."
                      if how == "phone" else "buyer.phone isn't a valid phone number.")
    attendees = []
    raw = b.get("attendees") if isinstance(b.get("attendees"), list) else []
    if not raw or len(raw) > 50:
        return refuse(400, "Send attendees: 1 to 50 people, each {first_name, last_name, email}, "
                           "or {\"buyer\": true} for the buyer.")
    for i, a in enumerate(raw):
        if isinstance(a, dict) and a.get("buyer") is True:
            attendees.append(checkout.Person(buyer.first_name, buyer.last_name, buyer.email, phone or None))
            continue
        a = a if isinstance(a, dict) else {}
        first, last = str(a.get("first_name", "")).strip(), str(a.get("last_name", "")).strip()
        email = str(a.get("email", "")).strip().lower()
        if not (first and last and checkout.EMAIL.match(email)):
            return refuse(400, f"Attendee {i + 1}: send first_name, last_name and their own email.")
        attendees.append(checkout.Person(first, last, email))
    product_id = b.get("product_id") if isinstance(b.get("product_id"), int) else 0
    try:
        if how == "phone":
            made = checkout.start_phone(staff_user_id=user.id, session_public_id=public_id, product_id=product_id,
                                        buyer=buyer, attendees=attendees, base_url=base_url())
        else:
            try:
                due_on = date.fromisoformat(str(b.get("due_on", "")))
            except ValueError:
                return refuse(400, "Send due_on: the date the invoice is due (YYYY-MM-DD).")
            if due_on < date.today():
                return refuse(400, "due_on can't be in the past.")
            company = str(b.get("company", "")).strip()
            if not company:
                return refuse(400, "Send company: who the invoice is for.")
            made = checkout.book_on_invoice(session_public_id=public_id, product_id=product_id, buyer=buyer,
                                            attendees=attendees, company=company[:200],
                                            po_number=str(b.get("po_number", "")).strip()[:60] or None,
                                            due_on=due_on, staff_user_id=user.id)
    except checkout.BookingError as exc:
        return refuse(400, str(exc))
    order_id = made["order_id"]
    with db.transaction() as conn:
        audit.record(conn, f"booking.create_{how}", "order", order_id, after={"seats": len(attendees)})
        setup = how == "phone" and b.get("setup_account") is True
        if setup:
            # 12/29: the hub's "Book for a caller" form: the caller gets an account (a temporary password if it's
            # new) and one email with the seat, the way in and the payment link.
            from .. import account_setup
            uid, _made = account_setup.ensure_account(conn, buyer.email, buyer.first_name, buyer.last_name)
            reg_id = conn.execute(text("""SELECT id FROM registrations WHERE order_id = :o
                                           ORDER BY (lower(attendee_email) = :e) DESC, id LIMIT 1"""),
                                  {"o": order_id, "e": buyer.email}).scalar()
            account_setup.queue_message(conn, "phone_booking", uid, key=f"order-{order_id}", registration_id=reg_id,
                                        payment_url=made["url"])
            audit.record(conn, "user.account_for_caller", "user_account", uid, after={"order_id": order_id,
                                                                                      "made_now": _made})
        elif how == "phone" and not made["testing"]:
            from ..integrations.outbox import enqueue
            total = conn.execute(text("SELECT total_cents FROM orders WHERE id = :o"), {"o": order_id}).scalar()
            enqueue(conn, "ghl", "send_payment_link", key=f"ghl-payment-link-{order_id}-first", entity_type="order",
                    entity_id=order_id, payload={"order_id": order_id, "url": made["url"], "amount_cents": total})
    order = db.fetch_one("SELECT public_id, status, total_cents FROM orders WHERE id = :o", o=order_id)
    seats = db.fetch_all("SELECT public_id, status, attendee_email FROM registrations WHERE order_id = :o "
                         "ORDER BY id", o=order_id)
    return ok({"order": order, "seats": seats, "payment_url": made.get("url") if how == "phone" else None,
               "testing": bool(made.get("testing"))}, 201)


# --- Students and bookings -------------------------------------------------------------

@bp.get("/students")
@needs("student.view")
def students():
    """Find a student: the classes (soonest first) with the seats matching the filters, 8 classes a page."""
    f = console._find_filters(request.args)
    found = console.roster(auth.current_user().id, f)
    show_money = auth.current_user().has_permission("payment.view")
    for c in found["classes"]:
        c.pop("id", None)
        for st in c["students"]:
            st.pop("session_id", None)
            if not show_money:
                st.pop("amount_paid_cents", None)
                st.pop("amount_refunded_cents", None)
    return ok(found["classes"], page=found["page"], pages=found["pages"], classes=found["total"],
              students=found["students"])


@bp.get("/bookings/<public_id>")
@needs("student.view")
def booking(public_id: str):
    """One seat with everything around it: order, payments, refunds, moves, notes, history and what may be done."""
    r = console._booking_or_404(public_id)
    p = console.picture(r)
    seat = {k: r[k] for k in (
        "public_id", "status", "attendee_first_name", "attendee_last_name", "attendee_email", "attendee_phone_e164",
        "order_public_id", "channel", "order_status", "buyer_first_name", "buyer_last_name", "buyer_email",
        "buyer_phone_e164", "session_public_id", "starts_at", "ends_at", "time_zone", "class_status",
        "course_name", "course_code", "site_name", "city_name", "product_name", "seats_left", "transfers_used",
        "certificate_url")}
    if p["show_money"]:
        seat.update({k: r[k] for k in ("amount_paid_cents", "amount_refunded_cents", "total_cents")})
    pay = p["pay"]
    return ok({"seat": seat, "seats_on_order": p["seats"], "payments": p["payments"], "refunds": p["refunds"],
               "transfers": p["transfers"], "notes": p["notes"], "history": p["history"],
               "trail": [{k: e[k] for k in ("when", "text", "who")} | {"at": e["at"].isoformat()}
                         for e in trails.booking_trail(r["id"], "staff")],
               "open_payment_link": pay["link"], "invoice": pay["invoice"],
               "price_differences": [{k: v for k, v in d.items() if k != "id"} | {"order": d["id"]}
                                     for d in pay["differences"]],
               "can": {a["key"]: a["allowed"] for a in p["actions"]} | {"note": p["can_note"],
                                                                       "record_payment": pay["can_record"],
                                                                       "send_payment_link": pay["can_send"]}})


@bp.post("/bookings/<public_id>/notes")
@needs("student.note")
def booking_note(public_id: str):
    """Add a note to a booking."""
    user = auth.current_user()
    r = console._booking_or_404(public_id)
    in_city("student.note", r["metro_id"])
    note = str(body().get("body", "")).strip()[:4000]
    if not note:
        return refuse(400, "Send body: the note.")
    with db.transaction() as conn:
        note_id = conn.execute(text("""
            INSERT INTO notes (registration_id, order_id, author_user_id, body) VALUES (:r, :o, :u, :b) RETURNING id
        """), {"r": r["id"], "o": r["order_id"], "u": user.id, "b": note}).scalar_one()
        audit.record(conn, "booking.note_add", "registration", r["id"], after={"note_id": note_id})
    return ok({"note": note_id}, 201)


def _desk_message(public_id: str, send: Callable[[int], None]) -> Response:
    r = console._booking_or_404(public_id)
    in_city("student.edit", r["metro_id"])
    try:
        send(r["id"])
    except desk_actions.ActionError as exc:
        return refuse(400, str(exc))
    return ok({"queued": True}, 202)


@bp.post("/bookings/<public_id>/resend-confirmation")
@needs("student.edit")
def booking_resend_confirmation(public_id: str):
    """Send the student their booking confirmation again (GHL emails it)."""
    return _desk_message(public_id, desk_actions.resend_confirmation)


@bp.post("/bookings/<public_id>/send-receipt")
@needs("student.edit")
def booking_send_receipt(public_id: str):
    """Send the student a link to their order's receipt (GHL emails it)."""
    return _desk_message(public_id, desk_actions.send_receipt)


@bp.post("/bookings/<public_id>/review-link")
@needs("student.edit")
def booking_review_link(public_id: str):
    """Send a student who completed the class the Google review link (GHL emails it)."""
    return _desk_message(public_id, desk_actions.send_review_link)


@bp.get("/bookings/<public_id>/survey-link")
@needs("student.view")
def booking_survey_link(public_id: str):
    """The class survey link with this student's details filled in, for the Ops Hub to open or send."""
    r = console._booking_or_404(public_id)
    in_city("student.view", r["metro_id"])
    url = desk_actions.survey_link(r["id"])
    if url is None:
        return refuse(404, "No class survey link is set yet (Superadmin → Business settings).")
    return ok({"url": url})


@bp.get("/payments-due")
@needs("payment.view")
def payments_due():
    """What's still to be paid, for the payment desk's reminders (Build checklist e14): phone bookings with an open
    payment link (the link, when it runs out, who made the sale), invoices awaiting payment (due date, PO, company)
    and class changes' price differences. `city` (id) narrows it. Staff can open a payment link and type the card
    in themselves while on the phone; Stripe saves the card for later charges where it's switched on."""
    city = request.args.get("city", type=int)
    rows = db.fetch_all("""
        SELECT o.public_id AS order_id, o.channel, o.status, o.total_cents, o.amount_paid_cents, o.created_at,
               o.invoice_due_on, o.po_number, o.buyer_company, o.buyer_first_name, o.buyer_last_name, o.buyer_email,
               o.buyer_phone_e164, u.display_name AS sold_by, u.email AS sold_by_email,
               link.url AS payment_url, link.expires_at AS link_expires_at,
               (SELECT max(n.sent_at) FROM notifications n WHERE n.subject_type = 'order' AND n.subject_id = o.id)
                 AS last_reminder_at,
               s.public_id AS class_id, s.starts_at, s.time_zone, cf.name AS course, si.name AS location,
               m.id AS city_id, m.name AS city
          FROM orders o
          LEFT JOIN user_accounts u ON u.id = o.created_by_user_id
          LEFT JOIN LATERAL (SELECT c.url, coalesce(h.expires_at, c.stripe_expires_at) AS expires_at
                               FROM checkout_sessions c LEFT JOIN seat_holds h ON h.id = c.seat_hold_id
                              WHERE c.order_id = o.id AND c.status = 'open' ORDER BY c.id DESC LIMIT 1) link ON true
          LEFT JOIN LATERAL (SELECT r.session_id FROM registrations r WHERE r.order_id = o.id ORDER BY r.id LIMIT 1) first ON true
          LEFT JOIN registration_transfers t ON t.settlement_order_id = o.id
          JOIN sessions s ON s.id = coalesce(first.session_id, t.to_session_id)
          JOIN course_families cf ON cf.id = s.course_family_id JOIN sites si ON si.id = s.site_id
          JOIN metros m ON m.id = s.metro_id
         WHERE ((o.status = 'open' AND o.channel IN ('phone', 'transfer_adjustment') AND link.url IS NOT NULL)
                OR o.status = 'awaiting_payment')
           AND user_has_permission(:uid, 'payment.view', s.metro_id)
           AND (CAST(:city AS bigint) IS NULL OR m.id = CAST(:city AS bigint))
         ORDER BY coalesce(o.invoice_due_on, (link.expires_at)::date), o.created_at
         LIMIT 500
    """, uid=auth.current_user().id, city=city)
    return ok(rows, count=len(rows))


@bp.get("/bookings/<public_id>/addon-options")
@needs("student.view")
def booking_addon_options(public_id: str):
    """The extras this seat can still get (for its course; less those already paid for it)."""
    from .. import addons_after
    r = console._booking_or_404(public_id)
    in_city("student.view", r["metro_id"])
    return ok(addons_after.options(r["id"]))


@bp.post("/bookings/<public_id>/addons")
@needs("booking.create_phone", "student.edit")
def booking_addons(public_id: str):
    """Customer service adds extras after booking: {"addon_ids": [..], "send_link": true}. Makes a small order (you're
    recorded as the seller) and its payment link; with send_link, GHL texts and emails it to the buyer. You can also
    open the link and type the card in while on the phone."""
    from .. import addons_after
    r = console._booking_or_404(public_id)
    in_city("student.edit", r["metro_id"])
    b = body()
    ids = b.get("addon_ids")
    if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
        return refuse(400, "Send addon_ids: a list of add-on ids from addon-options.")
    try:
        made = addons_after.buy(r["id"], ids, base_url=base_url(), staff=True)
    except addons_after.AddonError as exc:
        return refuse(400, str(exc))
    if made["payment_url"] and b.get("send_link"):
        addons_after.send_link(made["order_id"], made["payment_url"])
    made.pop("order_id")
    return ok(made, 201)


# --- Corporate codes (0027) --------------------------------------------------------------------

def _date_arg(raw) -> date | None:
    try:
        return date.fromisoformat(str(raw)) if raw else None
    except ValueError:
        return None


@bp.post("/corporate-codes")
@needs("corporate.manage")
def corporate_create():
    """{"company", "poc_email", "poc_first_name", "poc_last_name", "seats", "expires_on" (YYYY-MM-DD), "courses"
    (course codes; empty = any), "note"}. The contact gets a student account (if new) and a link to choose a
    password (GHL). Returns the code."""
    from .. import corporate
    b = body()
    try:
        made = corporate.create(company=str(b.get("company", "")), poc_email=str(b.get("poc_email", "")),
                                poc_first_name=str(b.get("poc_first_name", "")),
                                poc_last_name=str(b.get("poc_last_name", "")), seats=b.get("seats"),
                                expires_on=_date_arg(b.get("expires_on")), course_codes=b.get("courses") or [],
                                note=str(b.get("note", "")))
    except corporate.CorporateError as exc:
        return refuse(400, str(exc))
    return ok(made, 201)


@bp.get("/corporate-codes")
@needs("corporate.manage")
def corporate_list():
    """Corporate codes, newest first: `q` (company, contact email or the code)."""
    from .. import corporate
    return ok(corporate.listing(request.args.get("q", "")))


@bp.get("/corporate-codes/<code>")
@needs("corporate.manage")
def corporate_detail(code: str):
    """One code: seats bought, used and left, until when, the courses, and every seat it paid for (person, class,
    status, certificate)."""
    from .. import corporate
    found = corporate.find(code)
    return ok(found) if found else refuse(404, "No such code.")


@bp.post("/corporate-codes/<code>/seats")
@needs("corporate.manage")
def corporate_seats(code: str):
    """More seats bought: {"add": n, "expires_on": "YYYY-MM-DD" (optional, never earlier than now)}."""
    from .. import corporate
    b = body()
    try:
        return ok(corporate.add_seats(code, b.get("add", 0), _date_arg(b.get("expires_on"))))
    except corporate.CorporateError as exc:
        return refuse(400, str(exc))


@bp.post("/corporate-codes/<code>/void")
@needs("corporate.manage")
def corporate_void(code: str):
    """Stop a code: {"why"}. Seats already booked stay booked."""
    from .. import corporate
    try:
        return ok(corporate.void(code, str(body().get("why", ""))))
    except corporate.CorporateError as exc:
        return refuse(404, str(exc))


@bp.get("/promo-codes")
@needs("promo_code.manage")
def promo_list():
    """Every promo code, newest first (0040): `kind` (SC, BC or DC), `q` (code, name, email or company)."""
    from .. import promo_codes
    return ok(promo_codes.listing(request.args.get("q", ""), request.args.get("kind", "")))


@bp.post("/promo-codes")
@needs("promo_code.manage")
def promo_create():
    """A DC- discount code: {"name" (after DC-), "percent_off" or "amount_off_cents", "expires_on" (YYYY-MM-DD,
    required), "max_uses", "courses" (course codes; empty = any), "reason", "red_cross_match", "proof" (required for a
    Red Cross match)}. BC- codes are made with POST /corporate-codes and SC- with POST /bookings/<id>/credit."""
    from .. import promo_codes
    b = body()
    try:
        made = promo_codes.create_discount(
            name=str(b.get("name", "")), percent_off=b.get("percent_off"), amount_off_cents=b.get("amount_off_cents"),
            expires_on=_date_arg(b.get("expires_on")), max_uses=b.get("max_uses"), courses=b.get("courses") or [],
            reason=str(b.get("reason", "")), red_cross_match=bool(b.get("red_cross_match")),
            proof=str(b.get("proof", "") or ""))
    except promo_codes.PromoError as exc:
        return refuse(400, str(exc))
    return ok(made, 201)


@bp.get("/promo-codes/companies")
@needs("promo_code.manage")
def promo_companies():
    """Companies to generate a BC- business seats code for: `q` matches the company, contact name or email."""
    from .. import promo_codes
    rows = promo_codes.companies(request.args.get("q", ""))
    return ok([{"company": r["name"], "contact_first_name": r["first_name"], "contact_last_name": r["last_name"] or "",
                "contact_email": r["email"], "last_activity": r["last_at"].isoformat(), "codes": r["codes"],
                "seats_booked": r["seats_booked"]} for r in rows])


@bp.get("/promo-codes/student-credit/seats")
@needs("promo_code.manage")
def promo_credit_seats():
    """Seats that can become an SC- student credit: `q` is the student's or payer's name or email. Each has
    `worth_cents` (what the code will be worth) and the payer (who gets it)."""
    from .. import promo_codes
    rows = promo_codes.seats_for_credit(request.args.get("q", ""))
    return ok([{"registration_id": str(r["public_id"]), "status": r["status"],
                "attendee": f"{r['attendee_first_name']} {r['attendee_last_name']}", "attendee_email": r["attendee_email"],
                "payer": f"{r['buyer_first_name']} {r['buyer_last_name']}", "payer_email": r["buyer_email"],
                "course": r["course_name"], "location": r["site_name"], "starts_at": r["starts_at"].isoformat(),
                "worth_cents": r["worth_cents"]} for r in rows])


@bp.post("/promo-codes/student-credit")
@needs("promo_code.manage")
def promo_credit_create():
    """{"registration_id", "reason", "expires_on" (optional)}: cancel the seat (if it isn't already) and make an SC-
    code worth what it paid, for the person who paid."""
    from .. import promo_codes
    b = body()
    try:
        made = promo_codes.credit_from_seat(str(b.get("registration_id", "")), expires_on=_date_arg(b.get("expires_on")),
                                            reason=str(b.get("reason", "")))
    except promo_codes.PromoError as exc:
        return refuse(400, str(exc))
    return ok(made, 201)


@bp.get("/promo-codes/<code>")
@needs("promo_code.manage")
def promo_detail(code: str):
    """One code of any kind, with its change history."""
    from .. import promo_codes
    found = promo_codes.detail(code)
    return ok(found) if found else refuse(404, "No such code.")


@bp.post("/promo-codes/<code>/end-date")
@needs("promo_code.manage")
def promo_end_date(code: str):
    """{"expires_on": "YYYY-MM-DD"}: extend (or shorten, not into the past) any code."""
    from .. import promo_codes
    try:
        return ok(promo_codes.extend(code, _date_arg(body().get("expires_on"))))
    except promo_codes.PromoError as exc:
        return refuse(400, str(exc))


@bp.post("/promo-codes/<code>/stop")
@needs("promo_code.manage")
def promo_stop(code: str):
    """{"why"}: stop any code. What it already paid for stays."""
    from .. import promo_codes
    try:
        return ok(promo_codes.stop(code, str(body().get("why", ""))))
    except promo_codes.PromoError as exc:
        return refuse(400, str(exc))


@bp.post("/promo-codes/<code>/seats")
@needs("promo_code.manage")
def promo_seats(code: str):
    """{"add": n, "payment_ref": "..."}: paid seats on a BC- code (the payment is required)."""
    from .. import promo_codes
    b = body()
    try:
        return ok(promo_codes.add_business_seats(code, b.get("add"), str(b.get("payment_ref", ""))))
    except promo_codes.PromoError as exc:
        return refuse(400, str(exc))


@bp.post("/students/password-reset")
@needs("student.edit")
def student_password_reset():
    """{"email"}: email the account a "choose a new password" link (GHL sends it)."""
    email = str(body().get("email", "")).strip()
    if not desk_actions.password_reset(email, by_staff=True):
        return refuse(404, "No active account has that email.")
    return ok({"queued": True}, 202)


@bp.get("/bookings/<public_id>/move-options")
@needs("booking.transfer")
def booking_move_options(public_id: str):
    """Classes this seat can move to, with prices and seats left."""
    user = auth.current_user()
    r = console._booking_or_404(public_id)
    in_city("booking.transfer", r["metro_id"])
    options = desk.targets(r, user.id, q=(request.args.get("q") or "").strip()[:80])
    for o in options:
        o["class"] = o.pop("public_id")
        o.pop("id", None)
    return ok(options, hint=desk.suggestions(r), reasons=desk.MOVE_REASONS,
              can_add_extra_seat=user.can("class.capacity_override", r["metro_id"]))


@bp.post("/bookings/<public_id>/move")
@needs("booking.transfer")
def booking_move(public_id: str):
    """Move a seat to another class, charging or crediting the difference."""
    r = console._booking_or_404(public_id)
    in_city("booking.transfer", r["metro_id"])
    b = body()
    to = session_id_from(b.get("to_class"))
    product = b.get("product_id")
    fee = cents(b.get("fee_cents", 0))
    if not to or not isinstance(product, int):
        return refuse(400, "Send to_class (a class id from move-options) and product_id.")
    if fee is None:
        return refuse(400, "fee_cents must be a whole number of cents, like 2500 or 0.")
    try:
        done = desk.move(r["id"], to_session_id=to, to_product_id=product, reason=str(b.get("reason", "")),
                         fee_cents=fee, note=str(b.get("note", ""))[:500],
                         extra_seat_reason=str(b.get("extra_seat_reason", ""))[:500], base_url=base_url())
    except desk.DeskError as exc:
        return refuse(400, str(exc))
    return ok({k: v for k, v in done.items() if not isinstance(v, (bytes, memoryview))})


@bp.post("/bookings/<public_id>/cancel")
@needs("booking.cancel")
def booking_cancel(public_id: str):
    """Cancel a seat (it goes back on sale, waiting list first), with an optional refund."""
    r = console._booking_or_404(public_id)
    in_city("booking.cancel", r["metro_id"])
    b = body()
    refund = cents(b.get("refund_cents", 0))
    if refund is None:
        return refuse(400, "refund_cents must be a whole number of cents, like 10800 or 0.")
    try:
        done = desk.cancel(r["id"], reason=str(b.get("reason", "")), refund_cents=refund,
                           note=str(b.get("note", ""))[:500])
    except desk.DeskError as exc:
        return refuse(400, str(exc))
    except refunds.RefundError as exc:
        return ok({"cancelled": True, "refund": None}, refund_error=str(exc))
    return ok({"cancelled": True, "refund": _refund_out(done["refund"]["id"]) if done.get("refund") else None})


@bp.get("/bookings/<public_id>/credit-preview")
@needs("booking.credit")
def booking_credit_preview(public_id: str):
    """Whether a seat can be turned into a credit code, and for how much (what it paid, less refunds)."""
    r = console._booking_or_404(public_id)
    in_city("booking.credit", r["metro_id"])
    return ok(selfservice.credit_options(r["id"], staff=True))


@bp.post("/bookings/<public_id>/credit")
@needs("booking.credit")
def booking_credit(public_id: str):
    """Turn a seat into a credit code for the buyer: {"gift_email": "...", "note": "..."} (both optional). The seat is
    cancelled ('credit'), its place goes to the waiting list first, and GHL emails the code (and to gift_email)."""
    r = console._booking_or_404(public_id)
    in_city("booking.credit", r["metro_id"])
    b = body()
    try:
        made = selfservice.to_credit(r["id"], gift_email=str(b.get("gift_email") or ""), staff=True,
                                     note=str(b.get("note") or "")[:500])
    except selfservice.SelfServiceError as exc:
        return refuse(400, str(exc))
    return ok({"code": made["code"], "amount_cents": made["amount_cents"], "expires_at": made["expires_at"],
               "seat": public_id}, 201)


@bp.get("/credits")
@needs("booking.credit")
def credits_list():
    """Credit codes by holder email (?email=) or code (?code=), newest first, with what was used and where."""
    email = (request.args.get("email") or "").strip()
    code = selfservice.clean_code(request.args.get("code")) if request.args.get("code") else ""
    if not email and not code:
        return refuse(400, "Send ?email= (the holder) or ?code= (NBC-XXXX-XXXX).")
    rows = db.fetch_all("""
        SELECT c.code, c.amount_cents, c.balance_cents, c.status, c.via, c.issued_to_first_name, c.issued_to_email,
               c.gift_email, c.gift_sent_at, c.expires_at, c.created_at, r.public_id AS from_seat,
               (SELECT json_agg(json_build_object('order', o.public_id, 'amount_cents', d.amount_cents,
                                                  'at', d.created_at, 'given_back', d.reversed_at) ORDER BY d.id)
                  FROM credit_redemptions d JOIN orders o ON o.id = d.order_id WHERE d.credit_code_id = c.id) AS used
          FROM credit_codes c LEFT JOIN registrations r ON r.id = c.source_registration_id
         WHERE (:e = '' OR c.issued_to_email = :e OR c.gift_email = :e) AND (:c = '' OR c.code = :c)
         ORDER BY c.created_at DESC LIMIT 200
    """, e=email, c=code)
    return ok(rows, count=len(rows))


@bp.put("/bookings/<public_id>/certificate")
@needs("certificate.record")
def booking_certificate(public_id: str):
    """Record a student's Red Cross certificate link: {"url": "https://..."} (null clears it). The student's page then
    shows it instead of the delay notice."""
    r = console._booking_or_404(public_id)
    in_city("certificate.record", r["metro_id"])
    try:
        url = selfservice.clean_certificate_url(body().get("url"))
    except selfservice.SelfServiceError as exc:
        return refuse(400, str(exc))
    with db.transaction() as conn:
        changed = selfservice.record_certificate(conn, r["id"], url)
    return ok({"seat": public_id, "url": url, "changed": changed})


@bp.post("/certificates")
@needs("certificate.record")
def certificates_bulk():
    """Many certificate links at once: {"certificates": [{"booking_id": "...", "url": "https://..."}, ...]} (up to
    2000). Unknown bookings and bad links are listed, not fatal."""
    items = body().get("certificates")
    if not isinstance(items, list) or not items or len(items) > 2000:
        return refuse(400, "Send certificates: a list of {booking_id, url} (up to 2000).")
    user = auth.current_user()
    changed, unknown, refused, problems = 0, [], [], []
    with db.transaction() as conn:
        for it in items:
            bid = str((it or {}).get("booking_id") or "")
            row = db.fetch_one("""SELECT r.id, s.metro_id FROM registrations r JOIN sessions s ON s.id = r.session_id
                                   WHERE r.public_id = CAST(:p AS uuid)""", p=bid) \
                if re.fullmatch(r"[0-9a-fA-F-]{36}", bid) else None
            if row is None:
                unknown.append(bid)
                continue
            if not user.can("certificate.record", row["metro_id"]):
                refused.append(bid)
                continue
            try:
                url = selfservice.clean_certificate_url(it.get("url"))
            except selfservice.SelfServiceError as exc:
                problems.append({"booking_id": bid, "problem": str(exc)})
                continue
            changed += selfservice.record_certificate(conn, row["id"], url)
    return ok({"changed": changed, "unknown": unknown, "not_your_city": refused, "problems": problems})


@bp.get("/bookings/<public_id>/refund-preview")
@needs("refund.issue")
def booking_refund_preview(public_id: str):
    """What can still be refunded on a seat, and the manager threshold."""
    r = console._booking_or_404(public_id)
    in_city("refund.issue", r["metro_id"])
    return ok(refunds.preview(r["id"]), reasons=refunds.REASONS, manager_threshold_cents=refunds.threshold_cents())


@bp.post("/bookings/<public_id>/refunds")
@needs("refund.issue")
def booking_refund(public_id: str):
    """Refund a seat. Over the manager threshold it waits for a manager (POST /refunds/<id>/approve)."""
    r = console._booking_or_404(public_id)
    in_city("refund.issue", r["metro_id"])
    b = body()
    amount = cents(b.get("amount_cents"))
    if not amount:
        return refuse(400, "Send amount_cents: the refund in cents, like 10800.")
    try:
        done = refunds.request(r["id"], amount, str(b.get("reason", "")), str(b.get("note", ""))[:500])
    except refunds.RefundError as exc:
        return refuse(400, str(exc))
    return ok(_refund_out(done["id"]), 201)


def _refund_out(refund_id: int) -> dict:
    return db.fetch_one("""
        SELECT f.id, f.status, f.amount_cents, f.reason, f.requires_manager_approval, f.failure_reason,
               f.stripe_refund_id, f.created_at, f.processed_at, r.public_id AS seat
          FROM refunds f LEFT JOIN registrations r ON r.id = f.registration_id WHERE f.id = :id
    """, id=refund_id)


@bp.post("/bookings/<public_id>/payments")
@needs("booking.create_invoice")
def booking_payment(public_id: str):
    """An invoice or PO paid outside Stripe (a cheque, a bank transfer)."""
    from ..integrations import checkout
    r = console._booking_or_404(public_id)
    in_city("booking.create_invoice", r["metro_id"])
    b = body()
    amount = cents(b.get("amount_cents"))
    reference = str(b.get("reference", "")).strip()[:120]
    if not amount or not reference:
        return refuse(400, "Send amount_cents and reference (the cheque number or bank transfer id).")
    try:
        checkout.record_payment(r["order_id"], amount, reference, auth.current_user().id)
    except checkout.BookingError as exc:
        return refuse(400, str(exc))
    return ok({"order_status": db.fetch_value("SELECT status FROM orders WHERE id = :o", o=r["order_id"])}, 201)


@bp.post("/bookings/<public_id>/payment-link")
@needs("booking.create_phone", "booking.transfer")
def booking_payment_link(public_id: str):
    """Send the open payment link again (GHL texts and emails it)."""
    from ..integrations.outbox import enqueue
    r = console._booking_or_404(public_id)
    pay = console._payment_state(r)
    if not pay["can_send"]:
        abort(403)
    want = body().get("order")
    target = None
    if pay["link"] and want in (None, r["order_id"]):
        target = (r["order_id"], pay["link"]["url"], r["total_cents"])
    for d in pay["differences"]:
        if d["status"] == "awaiting_payment" and want in (None, d["id"]) and target is None:
            url = d["url"] or desk.send_payment_link(d["id"], base_url())
            target = (d["id"], url, d["total_cents"]) if url else None
    if not target:
        return refuse(400, "There's no open payment link on this booking.")
    with db.transaction() as conn:
        enqueue(conn, "ghl", "send_payment_link", key=f"ghl-payment-link-{target[0]}-{uuid.uuid4().hex[:8]}",
                entity_type="order", entity_id=target[0],
                payload={"order_id": target[0], "url": target[1], "amount_cents": target[2]})
        audit.record(conn, "booking.payment_link_send", "order", target[0])
    return ok({"sent": True, "url": target[1], "amount_cents": target[2]})


# --- Refunds -------------------------------------------------------------------------

@bp.get("/refunds")
@needs("refund.issue", "refund.approve_large")
def refund_list():
    """Refunds in the staff member's cities, by status (waiting, sending, done, problems, all)."""
    tab = request.args.get("status", "waiting")
    if tab not in {t[0] for t in console.REFUND_TABS}:
        return refuse(400, "status is one of: " + ", ".join(t[0] for t in console.REFUND_TABS))
    rows, tabs = console.refund_rows(tab, request.args.get("q", "").strip()[:120])
    for row in rows:
        row["seat"] = row.pop("public_id")
        row.pop("metro_id", None)
    return ok(rows, counts={t["key"]: t["count"] for t in tabs})


@bp.post("/refunds/<int:refund_id>/approve")
@needs("refund.approve_large")
def refund_approve(refund_id: int):
    """A manager approves a large refund; it goes to Stripe."""
    try:
        refunds.approve(refund_id)
    except refunds.RefundError as exc:
        return refuse(400, str(exc))
    return ok(_refund_out(refund_id))


@bp.post("/refunds/<int:refund_id>/turn-down")
@needs("refund.approve_large")
def refund_turn_down(refund_id: int):
    """A manager turns a large refund down, with a reason."""
    try:
        refunds.turn_down(refund_id, str(body().get("why", "")))
    except refunds.RefundError as exc:
        return refuse(400, str(exc))
    return ok(_refund_out(refund_id))


# --- Waiting lists -------------------------------------------------------------------

@bp.get("/waitlists")
@needs("waitlist.view")
def waitlists():
    """Waiting lists of upcoming classes (filters: city, status, class). card_saved: the card is charged and the
    seat given automatically when one opens 24+ hours before class; without one, the place gets a pay link."""
    user = auth.current_user()
    a = request.args
    rows = db.fetch_all("""
        SELECT w.id, w.first_name, w.last_name, w.email, w.phone_e164, w.party_size, w.status, w.joined_at,
               w.card_saved_at IS NOT NULL AS card_saved, w.saved_card_brand AS card_brand,
               w.saved_card_last4 AS card_last4, w.card_problem,
               q.position, s.public_id AS class, s.starts_at, s.time_zone, cf.name AS course_name,
               si.name AS site_name, m.slug AS city, av.seats_left,
               user_has_permission(:uid, 'student.view', s.metro_id) AS contacts
          FROM waitlist_entries w
          LEFT JOIN waitlist_queue q ON q.id = w.id
          JOIN sessions s ON s.id = w.session_id
          JOIN sites si ON si.id = s.site_id
          JOIN metros m ON m.id = s.metro_id
          JOIN course_families cf ON cf.id = s.course_family_id
          JOIN session_availability av ON av.session_id = s.id
         WHERE user_has_permission(:uid, 'waitlist.view', s.metro_id)
           AND s.starts_at > now()
           AND (:city = '' OR m.slug = :city)
           AND (:status = '' OR w.status = :status)
           AND (:cls = '' OR CAST(s.public_id AS text) = :cls)
         ORDER BY s.starts_at, q.position NULLS LAST, w.joined_at
         LIMIT 500
    """, uid=user.id, city=a.get("city", ""), status=a.get("status", ""), cls=a.get("class", ""))
    for row in rows:
        if not (row.pop("contacts") and "student.view" in user.permissions):
            row.pop("email", None)
            row.pop("phone_e164", None)
    return ok(rows, count=len(rows))


@bp.post("/waitlist/<int:entry_id>/remove")
@needs("waitlist.manage")
def waitlist_remove(entry_id: int):
    """Take someone off a waiting list."""
    try:
        waitlist.remove(entry_id, str(body().get("why", "")))
    except waitlist.WaitlistError as exc:
        return refuse(400, str(exc))
    return ok({"removed": True})


@bp.post("/waitlist/<int:entry_id>/reoffer")
@needs("waitlist.manage")
def waitlist_reoffer(entry_id: int):
    """Offer a seat again after an offer expired."""
    try:
        waitlist.reoffer(entry_id)
    except waitlist.WaitlistError as exc:
        return refuse(400, str(exc))
    return ok({"offered": True})


# --- Reference lists -----------------------------------------------------------------

# Instructor data is Airtable's (synced read only, migration 0011); these calls are how the Ops Hub reads it.
_INSTRUCTOR_SCOPE = """(user_has_permission(:uid, 'instructor.view', i.home_metro_id)
                        OR user_has_permission(:uid, 'instructor.view', NULL))"""
_INSTRUCTOR_LIST = """
    SELECT i.public_id AS id, i.full_name AS name, i.first_name, i.last_name, i.email, i.phone_e164 AS phone,
           i.status, i.city, i.state, i.postal_code, hm.slug AS home_city, i.page_type, i.is_hub_instructor,
           i.active_in_enrollware, i.available_days, i.available_times, i.classes_per_month,
           i.travel_radius_miles, i.notice_needed, cs.cert_status, cs.next_expiry AS next_cert_expiry,
           coalesce((SELECT array_agg(im.metro_label ORDER BY im.metro_label) FROM instructor_metros im
                      WHERE im.instructor_id = i.id), '{}') AS metros,
           (SELECT count(*) FROM session_instructor_details d JOIN sessions s ON s.id = d.session_id
             WHERE d.lead_instructor_id = i.id AND s.status = 'scheduled' AND s.starts_at > now()) AS upcoming_classes_led,
           i.source_deleted_at IS NOT NULL AS removed_from_airtable
      FROM instructors i
      LEFT JOIN metros hm ON hm.id = i.home_metro_id
      LEFT JOIN instructor_cert_status cs ON cs.instructor_id = i.id
"""


@bp.get("/instructors")
@needs("instructor.view")
def instructors():
    """Instructors from Airtable: contact, city areas, certification status and availability (filters: q, status,
    metro, page_type, cert_status)."""
    a = request.args
    rows = db.fetch_all(_INSTRUCTOR_LIST + f"""
         WHERE {_INSTRUCTOR_SCOPE}
           AND (:q = '' OR i.full_name ILIKE '%' || :q || '%' OR i.email ILIKE '%' || :q || '%')
           AND (:status = '' OR i.status = :status)
           AND (:page_type = '' OR i.page_type = :page_type)
           AND (:cert = '' OR cs.cert_status = :cert)
           AND (:metro = '' OR EXISTS (SELECT 1 FROM instructor_metros im LEFT JOIN metros mm ON mm.id = im.metro_id
                                        WHERE im.instructor_id = i.id AND (mm.slug = :metro OR im.metro_label = :metro)))
           AND (i.source_deleted_at IS NULL OR :removed = 'yes')
         ORDER BY i.last_name, i.first_name
         LIMIT 1000
    """, uid=auth.current_user().id, q=a.get("q", "").strip()[:80], status=a.get("status", ""),
        page_type=a.get("page_type", ""), cert=a.get("cert_status", ""), metro=a.get("metro", ""),
        removed=a.get("removed", ""))
    return ok(rows, count=len(rows))


@bp.get("/instructors/<public_id>")
@needs("instructor.view")
def instructor(public_id: str):
    """One instructor, with everything Airtable holds: availability, outreach and removal, certifications, city
    areas, HUB team, pre-approved and taught-at locations, and the classes they lead."""
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", public_id or ""):
        abort(404)
    uid = auth.current_user().id
    row = db.fetch_one(f"""
        SELECT i.*, hm.slug AS home_city, cs.cert_status, cs.next_expiry AS next_cert_expiry
          FROM instructors i LEFT JOIN metros hm ON hm.id = i.home_metro_id
          LEFT JOIN instructor_cert_status cs ON cs.instructor_id = i.id
         WHERE i.public_id = CAST(:p AS uuid) AND {_INSTRUCTOR_SCOPE}
    """, p=public_id, uid=uid)
    if not row:
        abort(404)
    iid = row["id"]
    out = {k: v for k, v in row.items() if k not in ("id", "user_account_id", "airtable_record_id", "qbo_vendor_id",
                                                    "home_metro_id", "hub_metro_id", "reliability_score")}
    out["id"] = out.pop("public_id")
    out["phone"] = out.pop("phone_e164")
    out["courses_certified"] = out.pop("certifications", [])     # Airtable's Certifications list (course names)
    out["certifications"] = db.fetch_all("""SELECT cert_type, expires_on, issued_on, cert_number FROM instructor_certs
                                             WHERE instructor_id = :i ORDER BY expires_on""", i=iid)
    out["metros"] = db.fetch_all("""SELECT im.metro_label AS label, m.slug AS city FROM instructor_metros im
                                     LEFT JOIN metros m ON m.id = im.metro_id WHERE im.instructor_id = :i
                                     ORDER BY im.metro_label""", i=iid)
    out["hub_team"] = db.fetch_all("""SELECT o.public_id AS id, o.full_name AS name, 'member' AS role
                                        FROM instructor_hub_members h JOIN instructors o ON o.id = h.member_instructor_id
                                       WHERE h.lead_instructor_id = :i
                                      UNION ALL
                                      SELECT o.public_id, o.full_name, 'lead'
                                        FROM instructor_hub_members h JOIN instructors o ON o.id = h.lead_instructor_id
                                       WHERE h.member_instructor_id = :i ORDER BY 3, 2""", i=iid)
    out["locations"] = db.fetch_all("""SELECT l.relation, l.location_record_id, coalesce(si.name, lis.location_name) AS name,
                                              m.slug AS city
                                         FROM instructor_locations l
                                         LEFT JOIN sites si ON si.id = l.site_id LEFT JOIN metros m ON m.id = si.metro_id
                                         LEFT JOIN location_instructor_settings lis
                                                ON lis.location_record_id = l.location_record_id
                                        WHERE l.instructor_id = :i ORDER BY l.relation, 3""", i=iid)
    out["upcoming_classes_led"] = db.fetch_all("""
        SELECT s.public_id AS class, s.starts_at, s.time_zone, cf.name AS course_name, si.name AS site_name
          FROM session_instructor_details d JOIN sessions s ON s.id = d.session_id
          JOIN sites si ON si.id = s.site_id JOIN course_families cf ON cf.id = s.course_family_id
         WHERE d.lead_instructor_id = :i AND s.status = 'scheduled' AND s.starts_at > now()
         ORDER BY s.starts_at LIMIT 100""", i=iid)
    return ok(out)


@bp.get("/recruiting-needs")
@needs("instructor.view", "teaching.coverage_view")
def recruiting_needs():
    """Instructor Recruiting Needs: locations that need an instructor, why, and the cancelled classes behind it."""
    rows = db.fetch_all("""
        SELECT n.airtable_record_id AS id, n.need, n.need_reasons, n.recruiting_status, n.recruiting_notes,
               n.enrollware_no_instructor_cancels, n.cls_lost_cents, n.profit_while_running_cents,
               n.students_per_class, n.last_month_held, n.airtable_created_at AS added_at,
               coalesce((SELECT json_agg(json_build_object('location_record_id', l, 'name',
                                  coalesce(si.name, lis.location_name), 'city', m.slug))
                           FROM unnest(n.location_record_ids) AS l
                           LEFT JOIN location_instructor_settings lis ON lis.location_record_id = l
                           LEFT JOIN sites si ON si.airtable_record_id = l LEFT JOIN metros m ON m.id = si.metro_id),
                        '[]') AS locations,
               (SELECT count(*) FROM recruiting_need_classes c WHERE c.recruiting_need_id = n.id) AS cancelled_classes
          FROM recruiting_needs n
         WHERE n.source_deleted_at IS NULL AND (:status = '' OR n.recruiting_status = :status)
         ORDER BY n.airtable_created_at DESC NULLS LAST
    """, status=request.args.get("status", ""))
    return ok(rows, count=len(rows))


@bp.get("/locations")
@needs("class.view")
def locations():
    """Cities and their locations, with how each is staffed (instructor assignment type, primary and HUB instructors,
    instructor notes; extra pay with pay.view_all)."""
    user = auth.current_user()
    rows = db.fetch_all("""
        SELECT m.slug AS city, m.name AS city_name, m.state_code, m.booking_system, m.time_zone,
               coalesce((SELECT json_agg(json_build_object('id', si.id, 'name', si.name, 'address', si.address_line1,
                                                           'city', si.city, 'state', si.state_code,
                                                           'postal_code', si.postal_code, 'active', si.is_active,
                                                           'location_record_id', si.airtable_record_id,
                                                           'instructors', CASE WHEN lis.location_record_id IS NOT NULL THEN
                                                             json_build_object(
                                                               'assignment_types', lis.assignment_types,
                                                               'primary_instructor', lis.primary_instructor_name,
                                                               'hub_primary_instructor', lis.hub_primary_instructor_name,
                                                               'hub_primary_instructor_id', hp.public_id,
                                                               'hub_secondary_instructor', lis.hub_secondary_instructor_name,
                                                               'hub_secondary_instructor_id', hs.public_id,
                                                               'instructor_training_location', lis.is_instructor_training_location,
                                                               'instructor_notes', lis.instructor_notes,
                                                               'extra_pay_cents', lis.extra_pay_cents,
                                                               'extra_pay_reason', lis.extra_pay_reason) END)
                                         ORDER BY si.name)
                           FROM sites si
                           LEFT JOIN location_instructor_settings lis ON lis.site_id = si.id
                           LEFT JOIN instructors hp ON hp.id = lis.hub_primary_instructor_id
                           LEFT JOIN instructors hs ON hs.id = lis.hub_secondary_instructor_id
                          WHERE si.metro_id = m.id), '[]') AS sites
          FROM metros m WHERE user_has_permission(:uid, 'class.view', m.id) ORDER BY m.name
    """, uid=user.id)
    if "pay.view_all" not in user.permissions:          # instructors' extra pay is for those who see pay
        for city in rows:
            for site in city["sites"]:
                if site.get("instructors"):
                    site["instructors"].pop("extra_pay_cents", None)
                    site["instructors"].pop("extra_pay_reason", None)
    return ok(rows, count=len(rows))


# --- Instructors' requests from the portal --------------------------------------------------------

@bp.get("/instructor-requests")
@needs("instructor.requests")
def instructor_requests():
    """Instructors' availability changes and "can't teach" notices (status: open (default), done, dismissed,
    withdrawn, all; kind: availability, cant_teach)."""
    a = request.args
    status = a.get("status", "open")
    if status not in ("open", "done", "dismissed", "withdrawn", "all"):
        return refuse(400, "status is open, done, dismissed, withdrawn or all.")
    kind = a.get("kind", "")
    if kind not in ("", "availability", "cant_teach"):
        return refuse(400, "kind is availability or cant_teach.")
    rows = db.fetch_all("""
        SELECT r.id, r.kind, r.status, r.reason, r.details, r.created_at, r.handled_at, r.handled_note,
               r.availability_request_id, r.airtable_written_at, r.airtable_problem,
               json_build_object('id', i.public_id, 'name', coalesce(i.full_name, i.first_name || ' ' || i.last_name),
                                 'email', i.email, 'phone', i.phone_e164) AS instructor,
               CASE WHEN s.id IS NOT NULL THEN json_build_object(
                 'id', s.public_id, 'course', cf.name, 'site', si.name, 'city', m.name, 'starts_at', s.starts_at,
                 'time_zone', s.time_zone, 'role', CASE a.role WHEN 'co' THEN 'helper' ELSE a.role END,
                 'seats_sold', av.sold_seats) END AS class,
               h.display_name AS handled_by
          FROM instructor_requests r
          JOIN instructors i ON i.id = r.instructor_id
          LEFT JOIN assignments a ON a.id = r.assignment_id
          LEFT JOIN sessions s ON s.id = a.session_id
          LEFT JOIN course_families cf ON cf.id = s.course_family_id
          LEFT JOIN sites si ON si.id = s.site_id
          LEFT JOIN metros m ON m.id = s.metro_id
          LEFT JOIN session_availability av ON av.session_id = s.id
          LEFT JOIN user_accounts h ON h.id = r.handled_by_user_id
         WHERE (:st = 'all' OR r.status = :st) AND (:k = '' OR r.kind = :k)
           AND (s.id IS NULL OR user_has_permission(:uid, 'instructor.requests', s.metro_id))
         ORDER BY (r.kind <> 'cant_teach'), coalesce(s.starts_at, r.created_at), r.id
         LIMIT 500
    """, st=status, k=kind, uid=auth.current_user().id)
    counts = {r["kind"]: r["n"] for r in db.fetch_all(
        "SELECT kind, count(*) AS n FROM instructor_requests WHERE status = 'open' GROUP BY kind")}
    return ok(rows, count=len(rows), open={"availability": counts.get("availability", 0),
                                           "cant_teach": counts.get("cant_teach", 0)})


@bp.post("/instructor-requests/<int:request_id>/close")
@needs("instructor.requests")
def instructor_request_close(request_id: int):
    """Close a request once it's handled in Airtable: {"outcome": "done" | "dismissed", "note": "…"}.
    The note is shown to the instructor."""
    b = body()
    outcome = b.get("outcome")
    if outcome not in ("done", "dismissed"):
        return refuse(400, 'outcome is "done" (changed in Airtable) or "dismissed" (not changed).')
    note = (b.get("note") or "").strip()[:1000] or None
    if outcome == "dismissed" and not note:
        return refuse(400, "Say why it isn't changed (the instructor sees the note).")
    with db.transaction() as conn:
        row = conn.execute(text("""
            SELECT r.id, r.status, r.kind, s.metro_id FROM instructor_requests r
              LEFT JOIN assignments a ON a.id = r.assignment_id LEFT JOIN sessions s ON s.id = a.session_id
             WHERE r.id = :r FOR NO KEY UPDATE OF r
        """), {"r": request_id}).mappings().first()
        if row is None or (row["metro_id"] and not auth.current_user().can("instructor.requests", row["metro_id"])):
            return refuse(404, "No such request.")
        if row["status"] != "open":
            return refuse(400, f"This request is already {row['status']}.")
        conn.execute(text("""
            UPDATE instructor_requests SET status = :o, handled_by_user_id = :u, handled_at = now(), handled_note = :n
             WHERE id = :r
        """), {"o": outcome, "u": auth.current_user().id, "n": note, "r": request_id})
        audit.record(conn, f"instructor_request.{outcome}", "instructor_request", request_id, after={"note": note})
    return ok({"id": request_id, "status": outcome})


@bp.post("/instructor-requests/<int:request_id>/approve")
@needs("instructor.requests")
def instructor_request_approve(request_id: int):
    """Approve an availability change: it's written to the instructor's Airtable record, then closed as done
    (the note goes to the instructor). Needs the Airtable write switch on (Integrations); otherwise change it in
    Airtable by hand and close it."""
    try:
        return ok(instructor_writeback.approve(request_id, str(body().get("note") or "")), 202)
    except instructor_writeback.WritebackError as exc:
        return refuse(400, str(exc))


# --- Team alerts (0025) -----------------------------------------------------------------------

@bp.get("/alerts")
@needs("alerts.view")
def alerts_list():
    """Team alerts in your cities: ?status=open (default) | handled | all, ?desk=vendor_relations |
    customer_service | va_manager | class_processing. Newest first; counts of open alerts per desk."""
    a = request.args
    status, desk = a.get("status", "open"), a.get("desk", "")
    if status not in ("open", "handled", "all"):
        return refuse(400, "status is open, handled or all.")
    if desk and desk not in alerts.DESKS:
        return refuse(400, "desk is " + ", ".join(alerts.DESKS) + ".")
    user = auth.current_user()
    rows = alerts.listing(user, status=status, desk=desk)
    return ok(rows, count=len(rows), open=alerts.open_counts(user))


@bp.post("/alerts/<int:alert_id>/handled")
@needs("alerts.view")
def alerts_handled(alert_id: int):
    """Mark an alert handled: {"note": "…"} (optional). Who and when are recorded."""
    try:
        return ok(alerts.handle(alert_id, str(body().get("note") or "")))
    except alerts.AlertError as exc:
        return refuse(404 if "No such" in str(exc) else 400, str(exc))


@bp.get("/alert-settings")
@needs("alerts.settings")
def alert_settings():
    """Who gets each kind of team alert (group, urgent = also on Teams, email = each member emailed) and the staff
    groups with their members, for the Ops Hub's notification settings page."""
    return ok(alerts.settings())


@bp.put("/alert-settings")
@needs("alerts.settings")
def alert_settings_save():
    """{"routes": [{"kind", "group", "urgent", "email"}], "groups": {"class_processing": ["ella@…"], …}}. Either part
    may be left out; a group named gets exactly the members listed (active Superadmin or Customer service accounts)."""
    b = body()
    routes, groups = b.get("routes"), b.get("groups")
    if routes is not None and not isinstance(routes, list) or groups is not None and not isinstance(groups, dict):
        return refuse(400, "routes is a list and groups an object of lists of emails.")
    try:
        return ok(alerts.save_settings(routes=routes, groups=groups))
    except alerts.AlertError as exc:
        return refuse(400, str(exc))


@bp.get("/unconfirmed")
@needs("teaching.coverage_view")
def unconfirmed():
    """Classes in the next `days` days (default: the unconfirmed_list_days setting, 3) whose assigned instructor hasn't
    confirmed, with the instructor's phone: Kim's daily call list. `format=csv` gives a file DialMyCalls imports
    (Phone, First Name, Last Name, Notes)."""
    days = request.args.get("days", type=int)
    if days is None:
        days = db.fetch_value("SELECT value FROM app_settings WHERE key = 'unconfirmed_list_days'") or 3
    days = min(max(int(days), 0), 30)
    rows = alerts.unconfirmed(auth.current_user(), days)
    if request.args.get("format") == "csv":
        import csv
        import io
        from ..filters import class_date, class_time
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["Phone", "First Name", "Last Name", "Notes"])
        for r in rows:
            w.writerow([r["phone"] or "", r["first_name"], r["last_name"],
                        f"{r['course']} · {class_date(r['starts_at'], r['time_zone'])} "
                        f"{class_time(r['starts_at'], r['ends_at'], r['time_zone'])} · {r['location']}"])
        return Response(out.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": f"attachment; filename=not-confirmed-{date.today()}.csv"})
    return ok(rows, count=len(rows), days=days)


# --- Enrollware history (0025) ----------------------------------------------------------------

@bp.get("/history")
@needs("history.view")
def history():
    """A student's Enrollware history by ?email= : each class they were registered for in Enrollware, with its
    Enrollware status, newest first."""
    email = (request.args.get("email") or "").strip()
    if "@" not in email:
        return refuse(400, "Send ?email= (the student's email).")
    rows = enrollware_history.for_email(email)
    return ok(rows, count=len(rows))


# --- Instructor bids (0013) -------------------------------------------------------------------

def _offer_in_my_cities(offer_id: int, permission: str):
    row = db.fetch_one("""SELECT o.id, o.role, s.metro_id FROM class_offers o JOIN sessions s ON s.id = o.session_id
                           WHERE o.id = :o""", o=offer_id)
    if row is None or not auth.current_user().can(permission, row["metro_id"]):
        return None
    return row


@bp.post("/class-offers/<int:offer_id>/choose")
@needs("teaching.award", "teaching.helper_assign")
def class_offer_choose(offer_id: int):
    """Choose who teaches: {"request_id": n}. A lead waits for Airtable (put the name in ASSIGN INSTRUCTOR; the
    next sync assigns them and awards the offer). A helper is assigned at once. Choosing another request replaces
    a choice still waiting."""
    row = _offer_in_my_cities(offer_id, "teaching.coverage_view")
    if row is None:
        return refuse(404, "No such offer.")
    rid = body().get("request_id")
    if not isinstance(rid, int):
        return refuse(400, "Send request_id (a number from /feeds/bids).")
    try:
        return ok(bidding.choose(offer_id, rid))
    except bidding.BidError as exc:
        return refuse(403 if "can't choose who teaches" in str(exc) else 400, str(exc))


@bp.post("/class-offers/<int:offer_id>/unchoose")
@needs("teaching.award", "teaching.helper_assign")
def class_offer_unchoose(offer_id: int):
    """Undo a choice still waiting for Airtable: the class is open for requests again."""
    row = _offer_in_my_cities(offer_id, "teaching.award" if _role_of(offer_id) == "lead" else "teaching.helper_assign")
    if row is None:
        return refuse(404, "No such offer.")
    try:
        return ok(bidding.unchoose(offer_id))
    except bidding.BidError as exc:
        return refuse(400, str(exc))


def _role_of(offer_id: int) -> str | None:
    return db.fetch_value("SELECT role FROM class_offers WHERE id = :o", o=offer_id)


@bp.post("/class-offers/<int:offer_id>/close")
@needs("teaching.post_offer")
def class_offer_close(offer_id: int):
    """Close an offer: {"reason": "…"} (optional). Its requests close; it isn't opened again by itself."""
    if _offer_in_my_cities(offer_id, "teaching.post_offer") is None:
        return refuse(404, "No such offer.")
    try:
        return ok(bidding.close(offer_id, str(body().get("reason") or "")))
    except bidding.BidError as exc:
        return refuse(400, str(exc))


@bp.post("/classes/<public_id>/offers")
@needs("teaching.post_offer")
def class_offer_open(public_id: str):
    """Open a class for requests by hand: {"role": "lead" | "co"} (e.g. one closed earlier, or a helper slot
    before the class is full)."""
    metro = db.fetch_value("SELECT metro_id FROM sessions WHERE public_id = CAST(:p AS uuid)", p=public_id) \
        if re.fullmatch(r"[0-9a-fA-F-]{36}", public_id or "") else None
    if metro is None or not auth.current_user().can("teaching.post_offer", metro):
        return refuse(404, "No such class.")
    try:
        return ok(bidding.open_by_hand(public_id, str(body().get("role") or "")), status=201)
    except bidding.BidError as exc:
        return refuse(400, str(exc))


# --- Certified helpers on Instructor Training classes (0021) ------------------------------------------------

@bp.get("/classes/<public_id>/certified-helpers")
@needs("teaching.coverage_view")
def certified_helper_list(public_id: str):
    """The certified helpers on a class, current and removed."""
    try:
        rows = certified_helpers.listing(public_id)
    except certified_helpers.HelperError as exc:
        return refuse(exc.status, str(exc))
    return ok(rows, count=len(rows))


@bp.post("/classes/<public_id>/certified-helpers")
@needs("teaching.helper_assign")
def certified_helper_add(public_id: str):
    """Add a certified helper to an Instructor Training class: {"instructor_id": "<uuid>"} or
    {"airtable_record_id": "rec…"}, and an optional "note". The database checks the class, the person's
    certification on the class date, clashes, time off and the most helpers a class may have."""
    b = body()
    try:
        return ok(certified_helpers.add(public_id, instructor_id=str(b.get("instructor_id") or ""),
                                        airtable_record_id=str(b.get("airtable_record_id") or ""),
                                        note=str(b.get("note") or "")), status=201)
    except certified_helpers.HelperError as exc:
        return refuse(exc.status, str(exc))


@bp.post("/certified-helpers/<int:assignment_id>/remove")
@needs("teaching.helper_assign")
def certified_helper_remove(assignment_id: int):
    """Take a certified helper off a class: {"reason": "…"} (optional)."""
    try:
        return ok(certified_helpers.remove(assignment_id, str(body().get("reason") or "")))
    except certified_helpers.HelperError as exc:
        return refuse(exc.status, str(exc))


@bp.get("/log")
@needs("audit.view")
def action_log():
    """The action log (since, area)."""
    a = request.args
    since = a.get("since")
    try:
        since_dt = datetime.fromisoformat(since) if since else datetime.now() - timedelta(days=7)
    except ValueError:
        return refuse(400, "since must be an ISO date or time.")
    rows = db.fetch_all("""
        SELECT l.id, l.occurred_at, l.action, l.entity_type, l.entity_id, l.reason, l.after, l.before,
               a.display_name AS actor, a.email AS actor_email
          FROM audit_log l LEFT JOIN user_accounts a ON a.id = l.user_account_id
         WHERE l.occurred_at >= :since AND (:area = '' OR l.action LIKE :area || '.%')
         ORDER BY l.occurred_at DESC, l.id DESC LIMIT 500
    """, since=since_dt, area=a.get("area", ""))
    return ok(rows, count=len(rows))


def access_list() -> list[dict]:
    """Every endpoint with what it needs: the API access list (Superadmin → API keys, docs/api.md)."""
    from flask import current_app
    out = []
    for rule in current_app.url_map.iter_rules():
        if not rule.endpoint.startswith("api."):
            continue
        view = current_app.view_functions[rule.endpoint]
        for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
            out.append({"method": method, "path": rule.rule, "permissions": list(getattr(view, "permissions", ())),
                        "what": (view.__doc__ or "").strip().split("\n")[0]})
    return sorted(out, key=lambda e: (e["path"], e["method"]))
