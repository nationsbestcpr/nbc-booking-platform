"""What students do with their own bookings, and the certificate link (12/16 decisions).

    move_options(reg_id)              Can this seat move, and to which classes: the same course and price, within
                                      self_transfer_miles of the booked location, starting between transfer_cutoff_hours
                                      and self_transfer_days from now, with a seat free (and nobody waiting for it).
    move(reg_id, to_session_id, ...)  The student moves the seat. GHL's opportunity gets the new date and place and the
                                      student the "class changed" email (their updated confirmation).
    credit_options(reg_id)            Can this seat be turned into credit, and for how much (what it paid, less refunds).
    to_credit(reg_id, ...)            The seat is cancelled ('credit') and a code worth that much is made; GHL emails it,
                                      and to a friend too when the student asks.
    credit_for_checkout(code, total)  A code typed at checkout: how much of the total it covers (or why it can't).
    remind_credits()                  The worker's regular pass: a reminder for unused credits every
                                      credit_reminder_days.
    record_certificate(reg_id, url)   The Ops Hub records a student's Red Cross certificate link.
    certificate_state(seat)           What the student's page shows: the link, "on its way", or the delay notice.

The database has the last word: no transfer inside transfer_cutoff_hours of either class, a student moves a seat
themselves at most self_transfers_per_seat times, a credit is worth at most what its seat has left, and a code can't
be used for more than its balance (migration 0024).

Instructor training seats aren't moved or turned in here: their transfers carry a fee (d-1216-transfer-24h), so
customer service handles them.
"""

from __future__ import annotations

import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError, IntegrityError

from . import audit, auth, db

CODE_LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"         # no 0/O, 1/I: read out over the phone
CODE_RE = re.compile(r"^(NBC|SC)-[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}$")   # SC- since 0040; NBC- before
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
NO_SELF_SERVICE_COURSES = ("IT",)                          # instructor training: customer service only


class SelfServiceError(ValueError):
    """Why the student (or the desk) can't do this, in plain words."""


def _setting(conn: Connection, key: str, default: int) -> int:
    v = conn.execute(text("SELECT value FROM app_settings WHERE key = :k"), {"k": key}).scalar()
    return int(v) if isinstance(v, (int, float)) else default


def settings(conn: Connection | None = None) -> dict:
    conn = conn or db.connection()
    return {"cutoff_hours": _setting(conn, "transfer_cutoff_hours", 24),
            "days": _setting(conn, "self_transfer_days", 14),
            "miles": _setting(conn, "self_transfer_miles", 15),
            "per_seat": _setting(conn, "self_transfers_per_seat", 1),
            "credit_days": _setting(conn, "credit_valid_days", 365),
            "reminder_days": _setting(conn, "credit_reminder_days", 30),
            "certificate_hours": _setting(conn, "certificate_delay_hours", 24)}


_SEAT = """
    SELECT r.id, r.public_id, r.status, r.cancel_reason_code, r.order_id, r.session_id, r.product_id, r.unit_price_cents,
           r.amount_paid_cents, r.amount_refunded_cents, r.attendee_first_name, r.attendee_last_name,
           r.attendee_email, r.certificate_url, r.certificate_recorded_at, r.completed_at,
           (SELECT coalesce(sum(f.amount_cents), 0) FROM refunds f
             WHERE f.registration_id = r.id AND f.status IN ('requested', 'approved', 'processing')) AS refunds_pending,
           (SELECT count(*) FROM registration_transfers t
             WHERE t.registration_id = r.id AND t.via = 'customer_link' AND t.reason = 'customer_request') AS self_moves,
           s.starts_at, s.ends_at, s.time_zone, s.status AS class_status, s.metro_id, s.course_family_id,
           s.site_id, cf.code AS course_code, cf.name AS course_name,
           si.latitude, si.longitude, o.livemode, o.buyer_first_name, o.buyer_last_name, o.buyer_email,
           now() + make_interval(hours => :cut) < s.starts_at AS outside_cutoff
      FROM registrations r
      JOIN sessions s ON s.id = r.session_id
      JOIN sites si ON si.id = s.site_id
      JOIN course_families cf ON cf.id = s.course_family_id
      JOIN orders o ON o.id = r.order_id
     WHERE r.id = :r"""


def _seat(conn: Connection, registration_id: int, *, lock: bool = False) -> dict:
    cfg = settings(conn)
    row = conn.execute(text(_SEAT + (" FOR NO KEY UPDATE OF r" if lock else "")),
                       {"r": registration_id, "cut": cfg["cutoff_hours"]}).mappings().first()
    if row is None:
        raise SelfServiceError("That booking isn't there any more.")
    return {**dict(row), "cfg": cfg}


def _money_left(r: dict) -> int:
    return max(r["amount_paid_cents"] - r["amount_refunded_cents"] - r["refunds_pending"], 0)


# --- Moving a seat ----------------------------------------------------------------------------------------------

def _why_not_move(r: dict) -> str | None:
    cfg = r["cfg"]
    if r["course_code"] in NO_SELF_SERVICE_COURSES:
        return ("Instructor training seats are moved by our team (a transfer fee may apply). Email "
                "info@nationsbestcpr.com or call us.")
    if r["status"] == "displaced":
        return None                       # NBC cancelled the class: always free to move (p-self-transfer)
    if r["status"] != "confirmed":
        return "Only a paid seat can be moved here. Email info@nationsbestcpr.com and we'll help."
    if not r["outside_cutoff"]:
        return (f"Classes can't be changed within {cfg['cutoff_hours']} hours of the start. Email "
                "info@nationsbestcpr.com if something came up.")
    if r["self_moves"] >= cfg["per_seat"]:
        return ("You've already moved this seat yourself. Email info@nationsbestcpr.com and our team can help "
                "with another change.")
    return None


_MILES = """3958.8 * 2 * asin(sqrt(
            power(sin(radians((si.latitude - CAST(:lat AS float)) / 2)), 2)
          + cos(radians(CAST(:lat AS float))) * cos(radians(si.latitude))
          * power(sin(radians((si.longitude - CAST(:lng AS float)) / 2)), 2)))"""


WIDER_MILES = (25, 50, 100)      # 0039: "more classes further away" choices under the nearby list


def _targets(conn: Connection, r: dict, *, only: int | None = None, miles: float | None = None,
             origin: tuple[float, float] | None = None, beyond: float | None = None) -> list[dict]:
    """Classes the seat can move to: within cfg miles of the class's location (or of `origin`, the student's own
    location, 0039), or within `miles` when given; `beyond` leaves out those within that many miles."""
    cfg = r["cfg"]
    if origin:
        r = {**r, "latitude": origin[0], "longitude": origin[1]}
    has_point = r["latitude"] is not None and r["longitude"] is not None
    near = f"si.latitude IS NOT NULL AND {_MILES} <= :miles" if has_point else "s.metro_id = :metro"
    if has_point and beyond is not None:
        near += f" AND {_MILES} > :beyond"
    order_by = "miles, s.starts_at" if has_point and (origin or beyond is not None) else "s.starts_at, si.name"
    return [dict(x) for x in conn.execute(text(f"""
        SELECT s.id, s.public_id, s.starts_at, s.ends_at, s.time_zone, s.delivery_mode,
               si.name AS site_name, si.address_line1, si.city AS site_city, si.state_code AS site_state,
               si.postal_code, m.name AS city_name, {_MILES if has_point else 'NULL'} AS miles
          FROM sessions s
          JOIN sites si ON si.id = s.site_id
          JOIN metros m ON m.id = s.metro_id
          JOIN session_products sp ON sp.session_id = s.id AND sp.product_id = :p AND sp.is_offered
          JOIN session_availability a ON a.session_id = s.id
         WHERE s.course_family_id = :fam AND s.id <> :from_s AND s.status = 'scheduled' AND s.is_published
           AND m.booking_system = 'engine' AND m.is_active
           AND (s.sales_close_at IS NULL OR s.sales_close_at > now())
           AND s.starts_at >= now() + make_interval(hours => :cut)
           -- up to :days days after the booked class (12/29: a class weeks away also gets later dates), at least :days from now
           AND s.starts_at < greatest(now(), CAST(:from_at AS timestamptz)) + make_interval(days => :days)
           AND sp.price_cents = :price
           AND a.seats_left > 0
           AND NOT EXISTS (SELECT 1 FROM waitlist_entries w WHERE w.session_id = s.id AND w.status = 'waiting')
           AND {near}
           AND (CAST(:only AS bigint) IS NULL OR s.id = CAST(:only AS bigint))
         ORDER BY {order_by}
         LIMIT 30
    """), {"beyond": beyond, "p": r["product_id"], "fam": r["course_family_id"], "from_s": r["session_id"], "cut": cfg["cutoff_hours"],
           "days": cfg["days"], "from_at": r["starts_at"], "price": r["unit_price_cents"], "lat": r["latitude"], "lng": r["longitude"],
           "miles": miles or cfg["miles"], "metro": r["metro_id"], "only": only}).mappings()]


def move_options(registration_id: int, *, wider: int | None = None,
                 origin: tuple[float, float] | None = None) -> dict:
    """{allowed, why, classes, further, wider, cfg}: whether the seat can move and where to. `classes` are within the
    usual miles; `further` (0039, Bre 12/29) are more, up to `wider` miles, so a city whose classes are 16-30 miles apart
    still offers them. Distances are from the student's own location when `origin` is given."""
    conn = db.connection()
    r = _seat(conn, registration_id)
    why = _why_not_move(r)
    wider = wider if wider in WIDER_MILES else WIDER_MILES[0]
    near = [] if why else _targets(conn, r, origin=origin)
    further = [] if why else _targets(conn, r, origin=origin, miles=max(wider, r["cfg"]["miles"]),
                                      beyond=r["cfg"]["miles"])
    return {"allowed": why is None, "why": why, "classes": near, "further": further, "wider": wider,
            "wider_choices": WIDER_MILES, "from_you": bool(origin), "cfg": r["cfg"],
            "displaced": r["status"] == "displaced"}


def _db_message(exc: DBAPIError) -> str | None:
    msg = str(exc.orig)
    if "is full" in msg:
        return "Someone just took the last seat in that class. Pick another one."
    if "transfer inside" in msg:
        return "Classes can't be changed within 24 hours of the start. Email info@nationsbestcpr.com if something came up."
    if "self-service transfers used up" in msg:
        return "You've already moved this seat yourself. Email info@nationsbestcpr.com and our team can help."
    if "registrations_one_seat_per_person" in msg:
        return "This person already has a seat in that class."
    if "same course within" in msg:
        return "This person already has another class of this course booked."
    if "not open for booking" in msg:
        return "That class isn't open any more. Pick another one."
    return None


def move(registration_id: int, to_session_id: int) -> dict:
    """The signed-in student (who may see this seat) moves it. Returns {transfer_id, to_session_id}."""
    user = auth.current_user()
    try:
        with db.transaction() as conn:
            r = _seat(conn, registration_id, lock=True)
            why = _why_not_move(r)
            if why:
                raise SelfServiceError(why)
            if not _targets(conn, r, only=to_session_id, miles=max(WIDER_MILES)):
                raise SelfServiceError("That class can't be chosen any more (it may have filled up). Pick another one.")
            was_displaced = r["status"] == "displaced"
            conn.execute(text("""
                UPDATE registrations SET session_id = :s, status = 'confirmed',
                       confirmed_at = COALESCE(confirmed_at, now()), checked_in_at = NULL
                 WHERE id = :r
            """), {"s": to_session_id, "r": r["id"]})
            transfer_id = conn.execute(text("""
                INSERT INTO registration_transfers (registration_id, from_session_id, from_product_id, to_session_id,
                                                    to_product_id, reason, via, price_difference_cents, fee_cents,
                                                    policy_rule, performed_by_user_id)
                VALUES (:r, :fs, :p, :ts, :p, :reason, 'customer_link', 0, 0, 'self_service', :u)
                RETURNING id
            """), {"r": r["id"], "fs": r["session_id"], "ts": to_session_id, "p": r["product_id"],
                   "reason": "class_cancelled" if was_displaced else "customer_request", "u": user.id}).scalar_one()
            from .integrations.outbox import enqueue
            enqueue(conn, "ghl", "move_registration", key=f"ghl-move-{transfer_id}", entity_type="registration",
                    entity_id=r["id"], payload={"registration_id": r["id"]})
            audit.record(conn, "booking.self_transfer", "registration", r["id"],
                         before={"session_id": r["session_id"], "status": r["status"]},
                         after={"session_id": to_session_id, "transfer_id": transfer_id},
                         reason="Moved by the student" + (" (NBC cancelled the class)" if was_displaced else ""))
    except DBAPIError as exc:
        message = _db_message(exc)
        if message:
            raise SelfServiceError(message) from exc
        raise
    _waitlist_after(r["session_id"])
    return {"transfer_id": transfer_id, "to_session_id": to_session_id}


def _waitlist_after(session_id: int) -> None:
    from . import waitlist
    try:
        waitlist.offer_free_seats(session_id)
    except Exception:          # noqa: BLE001 - the worker tries again on its next pass
        pass


# --- Credit codes -----------------------------------------------------------------------------------------------

def _why_not_credit(r: dict, *, staff: bool) -> str | None:
    if r["course_code"] in NO_SELF_SERVICE_COURSES and not staff:
        return "Instructor training seats are handled by our team. Email info@nationsbestcpr.com or call us."
    if staff and r["status"] == "cancelled" and r.get("cancel_reason_code") != "credit" and _money_left(r) > 0:
        return None          # 12/29: the team can turn a seat cancelled without a refund into credit afterwards
    if r["status"] not in ("confirmed", "displaced"):
        return "Only a paid seat that hasn't happened yet can be turned into credit."
    if r["status"] == "confirmed" and not r["outside_cutoff"] and not staff:
        return (f"A seat can't be turned into credit within {r['cfg']['cutoff_hours']} hours of class. Email "
                "info@nationsbestcpr.com if something came up.")
    if _money_left(r) <= 0:
        return "Nothing was paid for this seat (or it was refunded), so there's no credit to give."
    return None


CREDIT_PAUSED = "This option is not currently available."


def student_credit_on() -> bool:
    """0039: students turning a seat into credit is paused until after launch (Phase 2); the team still can."""
    from . import booking_setup
    return bool(booking_setup.setting("self_service_credit_enabled", False))


def credit_options(registration_id: int, *, staff: bool = False) -> dict:
    r = _seat(db.connection(), registration_id)
    why = _why_not_credit(r, staff=staff)
    if not staff and not student_credit_on():
        why = CREDIT_PAUSED
    return {"allowed": why is None, "why": why, "amount_cents": 0 if why else _money_left(r),
            "valid_days": r["cfg"]["credit_days"]}


def new_code(prefix: str = "SC") -> str:
    """A new code: SC- student credit, BC- business seats (0040). Older codes start NBC-."""
    pick = lambda: "".join(secrets.choice(CODE_LETTERS) for _ in range(4))  # noqa: E731
    return f"{prefix}-{pick()}-{pick()}"


def clean_code(raw: str | None) -> str:
    """'sc 7k2m-q9xp' -> 'SC-7K2M-Q9XP', 'nbc7k2mq9xp' -> 'NBC-7K2M-Q9XP', 'dc-redcross10' -> 'DC-REDCROSS10'
    (spaces and dashes forgiven)."""
    s = re.sub(r"[^A-Za-z0-9]", "", raw or "").upper()
    if s.startswith("DC") and len(s) > 2:
        return f"DC-{s[2:]}"
    for prefix in ("NBC", "SC", "BC"):
        if s.startswith(prefix) and len(s) == len(prefix) + 8:
            return f"{prefix}-{s[len(prefix):len(prefix) + 4]}-{s[len(prefix) + 4:]}"
    if len(s) == 8:
        return f"NBC-{s[:4]}-{s[4:8]}"
    return (raw or "").strip().upper()


def to_credit(registration_id: int, *, gift_email: str = "", staff: bool = False, note: str = "") -> dict:
    """Turn a seat into a credit code. A student does it for their own seat; the desk (booking.credit) for anyone's.
    The code goes to the person doing it (a student) or the buyer (the desk), and to gift_email if given.
    Returns {code, amount_cents, expires_at, credit_id}."""
    user = auth.current_user()
    gift_email = (gift_email or "").strip()
    if gift_email and not EMAIL_RE.match(gift_email):
        raise SelfServiceError("Check the friend's email address.")
    with db.transaction() as conn:
        r = _seat(conn, registration_id, lock=True)
        why = _why_not_credit(r, staff=staff)
        if not staff and not student_credit_on():
            why = CREDIT_PAUSED
        if why:
            raise SelfServiceError(why)
        if staff and not user.can("booking.credit", r["metro_id"]):
            raise SelfServiceError("Your role can't turn bookings into credit in this city.")
        amount = _money_left(r)
        if staff:
            to_first, to_email = r["buyer_first_name"], r["buyer_email"]
        else:
            to_first = (user.display_name or "").split(" ")[0] or r["attendee_first_name"]
            to_email = user.email
        if gift_email and gift_email.lower() == to_email.lower():
            gift_email = ""
        conn.execute(text("""
            UPDATE registrations SET status = 'cancelled', cancelled_at = coalesce(cancelled_at, now()),
                   cancel_reason_code = 'credit', cancel_reason = :why, checked_in_at = NULL
             WHERE id = :r
        """), {"r": r["id"], "why": (note.strip() or "Turned into a credit code")[:500]})
        credit = None
        for _ in range(5):
            try:
                with conn.begin_nested():
                    credit = conn.execute(text("""
                        INSERT INTO credit_codes (code, amount_cents, balance_cents, source_registration_id,
                                                  issued_to_first_name, issued_to_email, via, issued_by_user_id,
                                                  gift_email, gift_sent_at, expires_at, livemode)
                        VALUES (:code, :a, :a, :r, :fn, :em, :via, :by, :gift, :gift_at,
                                now() + make_interval(days => :days), :live)
                        RETURNING id, code, amount_cents, expires_at
                    """), {"code": new_code(), "a": amount, "r": r["id"], "fn": to_first, "em": to_email,
                           "via": "staff" if staff else "student", "by": user.id, "gift": gift_email or None,
                           "gift_at": datetime.now(timezone.utc) if gift_email else None,
                           "days": r["cfg"]["credit_days"], "live": r["livemode"]}).mappings().one()
                break
            except IntegrityError as exc:
                if "credit_codes_code_key" not in str(exc.orig):
                    raise
        if credit is None:
            raise SelfServiceError("We couldn't make a code just now. Please try again.")
        from .integrations.outbox import enqueue
        enqueue(conn, "ghl", "sync_registration", key=f"ghl-registration-{r['id']}-credit",
                entity_type="registration", entity_id=r["id"], payload={"registration_id": r["id"]})
        enqueue(conn, "ghl", "credit_notice", key=f"ghl-credit-{credit['id']}-issued", entity_type="credit_code",
                entity_id=credit["id"], payload={"credit_id": credit["id"], "kind": "issued"})
        if gift_email:
            enqueue(conn, "ghl", "credit_notice", key=f"ghl-credit-{credit['id']}-gift", entity_type="credit_code",
                    entity_id=credit["id"], payload={"credit_id": credit["id"], "kind": "gift"})
        audit.record(conn, "booking.credit", "registration", r["id"], before={"status": r["status"]},
                     after={"status": "cancelled", "credit_id": credit["id"], "amount_cents": amount,
                            "gift": bool(gift_email), "by": "staff" if staff else "student"},
                     reason=note.strip()[:500] or ("Turned into credit by the student" if not staff
                                                   else "Turned into credit by customer service"))
    _waitlist_after(r["session_id"])
    return {"credit_id": credit["id"], "code": credit["code"], "amount_cents": credit["amount_cents"],
            "expires_at": credit["expires_at"]}


def send_gift(credit_public_id: str, email: str) -> None:
    """The student emails an unused credit (theirs) to a friend later, from their page."""
    user = auth.current_user()
    email = (email or "").strip()
    if not EMAIL_RE.match(email):
        raise SelfServiceError("Check the friend's email address.")
    with db.transaction() as conn:
        c = conn.execute(text("""
            SELECT id, status, balance_cents, issued_to_email, issued_by_user_id, expires_at > now() AS live
              FROM credit_codes
             WHERE public_id = CAST(:p AS uuid) FOR NO KEY UPDATE
        """), {"p": credit_public_id}).mappings().first() if re.fullmatch(r"[0-9a-fA-F-]{36}", credit_public_id or "") else None
        if c is None or c["issued_to_email"].lower() != user.email.lower() \
                or not (user.email_verified or c["issued_by_user_id"] == user.id):
            raise SelfServiceError("That credit isn't yours to send.")
        if c["status"] != "active" or not c["live"] or c["balance_cents"] <= 0:
            raise SelfServiceError("That credit has been used up or has run out.")
        conn.execute(text("UPDATE credit_codes SET gift_email = :e, gift_sent_at = now() WHERE id = :id"),
                     {"e": email, "id": c["id"]})
        from .integrations.outbox import enqueue
        enqueue(conn, "ghl", "credit_notice", key=f"ghl-credit-{c['id']}-gift-{uuid.uuid4().hex[:8]}",
                entity_type="credit_code", entity_id=c["id"], payload={"credit_id": c["id"], "kind": "gift"})
        audit.record(conn, "credit.gift", "credit_code", c["id"], after={"gift_email": email})


def my_credits(email: str, user_id: int, email_verified: bool) -> list[dict]:
    """Credits issued to this account (newest first), for the student's page: the ones it made, and, once its email is
    confirmed, the ones customer service issued to that email (so typing someone's address at sign-up shows nothing)."""
    return db.fetch_all("""
        SELECT c.public_id, c.code, c.amount_cents, c.balance_cents, c.status, c.expires_at, c.gift_email,
               c.gift_sent_at, c.created_at, c.expires_at > now() AS live, cf.name AS course_name
          FROM credit_codes c
          LEFT JOIN registrations r ON r.id = c.source_registration_id
          LEFT JOIN sessions s ON s.id = r.session_id
          LEFT JOIN course_families cf ON cf.id = s.course_family_id
         WHERE c.issued_to_email = :e AND c.status <> 'void'
           AND (CAST(:verified AS boolean) OR c.issued_by_user_id = :u)
         ORDER BY c.created_at DESC
    """, e=email, u=user_id, verified=email_verified)


def credit_for_checkout(raw_code: str, total_cents: int, *, livemode: bool) -> dict:
    """{credit_id, code, apply_cents, balance_cents} for a code typed at checkout, or SelfServiceError."""
    code = clean_code(raw_code)
    if not CODE_RE.match(code):
        raise SelfServiceError("That promo code doesn't look right. Check it and try again.")
    c = db.fetch_one("""SELECT id, code, status, balance_cents, livemode, expires_at > now() AS live
                          FROM credit_codes WHERE code = :c""", c=code)
    if c is None or c["status"] == "void":
        raise SelfServiceError("We don't know that credit code. Check it and try again.")
    if c["status"] == "used" or c["balance_cents"] <= 0:
        raise SelfServiceError("That credit code has been used up.")
    if not c["live"]:
        raise SelfServiceError("That credit code has run out.")
    if c["livemode"] != livemode:
        raise SelfServiceError("That credit code is from the test site and can't be used here.")
    return {"credit_id": c["id"], "code": c["code"], "apply_cents": min(c["balance_cents"], total_cents),
            "balance_cents": c["balance_cents"]}


def remind_credits(limit: int = 200) -> int:
    """Queue a reminder for each unused credit not reminded in credit_reminder_days (never in its first days)."""
    with db.transaction() as conn:
        days = _setting(conn, "credit_reminder_days", 30)
        if days <= 0:
            return 0
        ids = conn.execute(text("""
            SELECT id FROM credit_codes
             WHERE status = 'active' AND balance_cents > 0 AND expires_at > now()
               AND coalesce(last_reminded_at, created_at) < now() - make_interval(days => :d)
             ORDER BY coalesce(last_reminded_at, created_at) LIMIT :n
             FOR NO KEY UPDATE SKIP LOCKED
        """), {"d": days, "n": limit}).scalars().all()
        from .integrations.outbox import enqueue
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
        for cid in ids:
            conn.execute(text("UPDATE credit_codes SET last_reminded_at = now() WHERE id = :id"), {"id": cid})
            enqueue(conn, "ghl", "credit_notice", key=f"ghl-credit-{cid}-reminder-{stamp}",
                    entity_type="credit_code", entity_id=cid, payload={"credit_id": cid, "kind": "reminder"})
    return len(ids)


# --- Certificates -----------------------------------------------------------------------------------------------

def clean_certificate_url(raw: str | None) -> str | None:
    url = (raw or "").strip()
    if not url:
        return None
    if not re.fullmatch(r"https://[^\s<>\"']{4,1990}", url):
        raise SelfServiceError("A certificate link must start with https:// (no spaces).")
    return url


def record_certificate(conn: Connection, registration_id: int, url: str | None) -> bool:
    """Set (or clear, with None) a seat's certificate link. Returns True if it changed. The caller checks permission."""
    before = conn.execute(text("SELECT certificate_url FROM registrations WHERE id = :r FOR NO KEY UPDATE"),
                          {"r": registration_id}).scalar()
    if before == url:
        return False
    conn.execute(text("""UPDATE registrations SET certificate_url = CAST(:u AS text),
                                certificate_recorded_at = CASE WHEN CAST(:u AS text) IS NULL THEN NULL ELSE now() END
                          WHERE id = :r"""), {"u": url, "r": registration_id})
    audit.record(conn, "certificate.record", "registration", registration_id, before={"certificate_url": before},
                 after={"certificate_url": url})
    return True


def certificate_state(seat: dict, hours: int | None = None) -> str | None:
    """'ready' (link recorded), 'coming' (class finished, within the delay window), 'late' (no link after it), or
    None (not a finished, completed seat)."""
    if seat.get("status") != "completed":
        return None
    if seat.get("certificate_url"):
        return "ready"
    if hours is None:
        hours = settings()["certificate_hours"]
    ended = seat.get("ends_at")
    if ended is None:
        return "coming"
    return "late" if datetime.now(timezone.utc) > ended + timedelta(hours=hours) else "coming"
