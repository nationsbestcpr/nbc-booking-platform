"""Promo codes (0040, from the 12/29 meeting): one list for the three kinds, each with its own prefix.

    SC-  student credit: a seat turned into credit (credit_codes, app/selfservice.py)
    BC-  business seats a company paid for (corporate_codes, app/corporate.py)
    DC-  discount: percent or dollars off, always with an end date (discount_codes, here)

Customer service makes and changes them from the NBC Ops Hub (the /api/v1/promo-codes calls); the Superadmin has the
same page in the booking app (Superadmin > Payments > Promo codes). Every change is in the action log, which is the
code's change history. A discount code that matches a Red Cross price needs proof (a link or a note). Business seats
are added only once the company has paid: adding seats asks for the payment (an invoice or receipt number).

A discount code is typed in the booking page's promo code box like the others; the engine takes it off the order
and the payment page shows it. The database refuses a code that is stopped, past its end date, from the other site
(test or live), for another course, or used up.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timezone

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from . import audit, auth, db

KINDS = {"SC": "Student credit", "BC": "Bulk credit", "DC": "Discount"}   # 12/30 meeting: "Bulk credit" for BC-
NAME_RE = re.compile(r"^[A-Z0-9]{3,24}$")


class PromoError(Exception):
    pass


def _sync_stripe(conn, discount_code_id: int) -> None:
    """Queue the Stripe copy of a DC- code (its coupon and promotion code) in the same transaction (0041)."""
    from datetime import datetime as _dt
    from .integrations import outbox
    outbox.enqueue(conn, "stripe", "promo_sync", key=f"promo-sync-{discount_code_id}-{_dt.now().timestamp()}",
                   entity_type="discount_code", entity_id=discount_code_id,
                   payload={"discount_code_id": discount_code_id})


def kind_of(code: str) -> str | None:
    from .selfservice import clean_code
    c = clean_code(code)
    if c.startswith("DC-"):
        return "DC"
    if db.fetch_value("SELECT 1 FROM corporate_codes WHERE code = :c", c=c):
        return "BC"
    if db.fetch_value("SELECT 1 FROM credit_codes WHERE code = :c", c=c):
        return "SC"
    return None


def _end_of(day: date) -> datetime:
    return datetime.combine(day, time(23, 59), tzinfo=timezone.utc)


def _live() -> bool:
    from .corporate import _live as live
    return live()


def _course_ids(conn, codes: list[str]) -> list[int]:
    if not codes:
        return []
    rows = conn.execute(text("SELECT id FROM course_families WHERE code = ANY(:c) OR CAST(id AS text) = ANY(:c)"),
                        {"c": [str(c) for c in codes]}).scalars().all()
    if len(rows) != len(set(codes)):
        raise PromoError("One of the courses isn't known.")
    return list(rows)


# --- DC- discount codes ------------------------------------------------------------------------------------------

def create_discount(*, name: str, percent_off=None, amount_off_cents=None, expires_on: date | None,
                    max_uses=None, courses: list[str] | None = None, reason: str = "", red_cross_match: bool = False,
                    proof: str = "") -> dict:
    """A new DC- code. name: the part after DC- (letters and numbers, 3-24), e.g. REDCROSS10."""
    name = re.sub(r"[^A-Za-z0-9]", "", (name or "")).upper()
    if name.startswith("DC") and len(name) > 5:
        name = name[2:]
    if not NAME_RE.match(name):
        raise PromoError("Give the code a name of 3 to 24 letters and numbers (it will start DC-).")
    if (percent_off in (None, "")) == (amount_off_cents in (None, "")):
        raise PromoError("Choose a percent off or a dollar amount off (one of them).")
    if percent_off not in (None, "") and not (isinstance(percent_off, int) and 1 <= percent_off <= 100):
        raise PromoError("The percent off is a whole number from 1 to 100.")
    if amount_off_cents not in (None, "") and not (isinstance(amount_off_cents, int) and amount_off_cents > 0):
        raise PromoError("The amount off must be more than $0.")
    if expires_on is None:
        raise PromoError("Every promo code needs an end date.")
    if expires_on < date.today():
        raise PromoError("The end date can't be in the past.")
    if max_uses not in (None, "") and not (isinstance(max_uses, int) and max_uses > 0):
        raise PromoError("The number of uses is a whole number, or leave it empty for no limit.")
    if not (reason or "").strip():
        raise PromoError("Say what the code is for.")
    if red_cross_match and not (proof or "").strip():
        raise PromoError("A Red Cross price match needs proof: a link or a note.")
    code = f"DC-{name}"
    try:
        with db.transaction() as conn:
            ids = _course_ids(conn, courses or [])
            new_id = conn.execute(text("""
                INSERT INTO discount_codes (code, percent_off, amount_off_cents, expires_at, max_uses,
                                            course_family_ids, reason, red_cross_match, proof, livemode,
                                            created_by_user_id)
                VALUES (:code, :pct, :amt, :exp, :max, :ids, :reason, :rc, :proof, :live, :by) RETURNING id
            """), {"code": code, "pct": percent_off or None, "amt": amount_off_cents or None,
                   "exp": _end_of(expires_on), "max": max_uses or None, "ids": ids, "reason": reason.strip()[:300],
                   "rc": bool(red_cross_match), "proof": (proof or "").strip()[:1000] or None, "live": _live(),
                   "by": auth.current_user().id}).scalar_one()
            audit.record(conn, "promo.create", "discount_code", new_id,
                         after={"code": code, "percent_off": percent_off or None, "amount_off_cents": amount_off_cents or None,
                                "expires_on": expires_on.isoformat(), "max_uses": max_uses or None,
                                "red_cross_match": bool(red_cross_match), "reason": reason.strip()[:300]})
            _sync_stripe(conn, new_id)
    except DBAPIError as exc:
        if "unique" in str(exc.orig).lower() or "duplicate" in str(exc.orig).lower():
            raise PromoError(f"{code} already exists. Pick another name.") from exc
        raise
    return detail(code)


def discount_for_checkout(raw: str, *, subtotal_cents: int, course_family_id: int, livemode: bool) -> dict:
    """{kind: 'discount', discount_id, code, apply_cents} for a DC- code typed at checkout, or PromoError."""
    from .selfservice import clean_code
    code = clean_code(raw)
    c = db.fetch_one("""
        SELECT d.*, d.expires_at > now() AS live,
               (SELECT count(*) FROM discount_code_uses u WHERE u.discount_code_id = d.id AND u.reversed_at IS NULL) AS used
          FROM discount_codes d WHERE d.code = :c""", c=code)
    if c is None or c["status"] != "active":
        raise PromoError("We don't know that promo code. Check it and try again.")
    if not c["live"]:
        raise PromoError("That promo code has ended.")
    if c["livemode"] != livemode:
        raise PromoError("That promo code is from the test site and can't be used here.")
    if c["course_family_ids"] and course_family_id not in c["course_family_ids"]:
        raise PromoError("That promo code doesn't cover this course.")
    if c["max_uses"] is not None and c["used"] >= c["max_uses"]:
        raise PromoError("That promo code has been used up.")
    off = (subtotal_cents * c["percent_off"] + 50) // 100 if c["percent_off"] else c["amount_off_cents"]
    return {"kind": "discount", "discount_id": c["id"], "code": c["code"], "apply_cents": min(off, subtotal_cents),
            "stripe": {"coupon": c.get("stripe_coupon_id"), "promotion_code": c.get("stripe_promotion_code_id")}}


# --- the list, one code, and changes -----------------------------------------------------------------------------

_LIST_SQL = """
    SELECT * FROM (
      SELECT 'DC' AS kind, d.code, d.reason AS who,
             CASE WHEN d.percent_off IS NOT NULL THEN d.percent_off || '% off'
                  ELSE '$' || to_char(d.amount_off_cents / 100.0, 'FM999990.00') || ' off' END AS value,
             (SELECT count(*) FROM discount_code_uses u WHERE u.discount_code_id = d.id AND u.reversed_at IS NULL)
               || CASE WHEN d.max_uses IS NULL THEN ' used' ELSE ' of ' || d.max_uses || ' used' END AS used,
             d.expires_at, d.status, d.red_cross_match, d.created_at, d.livemode,
             concat_ws(' ', d.code, d.reason, d.proof) AS search
        FROM discount_codes d
      UNION ALL
      SELECT 'SC', c.code, c.issued_to_first_name || ' (' || c.issued_to_email || ')',
             '$' || to_char(c.balance_cents / 100.0, 'FM999990.00') || ' left of $'
               || to_char(c.amount_cents / 100.0, 'FM999990.00'),
             CASE WHEN c.balance_cents < c.amount_cents THEN 'partly used' ELSE 'not used' END,
             c.expires_at, c.status, false, c.created_at, c.livemode,
             -- 12/30 meeting: found by the payer's or the student's name or email
             concat_ws(' ', c.code, c.issued_to_first_name, c.issued_to_email, c.gift_email,
                       (SELECT concat_ws(' ', r.attendee_first_name, r.attendee_last_name, r.attendee_email,
                                         o.buyer_first_name, o.buyer_last_name, o.buyer_email)
                          FROM registrations r JOIN orders o ON o.id = r.order_id
                         WHERE r.id = c.source_registration_id))
        FROM credit_codes c
      UNION ALL
      SELECT 'BC', b.code, b.company_name, b.seats_total || ' seats',
             (SELECT count(*) FROM corporate_code_uses u WHERE u.corporate_code_id = b.id AND u.reversed_at IS NULL)
               || ' of ' || b.seats_total || ' used',
             b.expires_at, b.status, false, b.created_at, b.livemode,
             -- 12/30 meeting: found by the company or its contact's name or email
             concat_ws(' ', b.code, b.company_name, b.note,
                       (SELECT concat_ws(' ', u.display_name, u.email) FROM user_accounts u WHERE u.id = b.poc_user_id))
        FROM corporate_codes b
    ) x
    WHERE (:kind = '' OR x.kind = :kind)
      AND (:q = '' OR x.search ILIKE '%' || :q || '%' OR x.who ILIKE '%' || :q || '%')
    ORDER BY x.created_at DESC LIMIT 300"""


def listing(q: str = "", kind: str = "") -> list[dict]:
    kind = (kind or "").upper()
    rows = db.fetch_all(_LIST_SQL, q=(q or "").strip(), kind=kind if kind in KINDS else "")
    for r in rows:
        r["kind_label"] = KINDS[r["kind"]]
        r["ended"] = r["status"] == "active" and r["expires_at"] <= datetime.now(timezone.utc)
    return rows


def _row(code: str) -> tuple[str, dict] | None:
    from .selfservice import clean_code
    c = clean_code(code)
    for kind, table in (("DC", "discount_codes"), ("BC", "corporate_codes"), ("SC", "credit_codes")):
        found = db.fetch_one(f"SELECT * FROM {table} WHERE code = :c", c=c)
        if found:
            return kind, found
    return None


_ENTITY = {"DC": "discount_code", "BC": "corporate_code", "SC": "credit_code"}
_TABLE = {"DC": "discount_codes", "BC": "corporate_codes", "SC": "credit_codes"}


def detail(code: str) -> dict | None:
    """One code with its kind, what it's worth, and its change history (the action log)."""
    found = _row(code)
    if not found:
        return None
    kind, row = found
    listed = [r for r in listing(row["code"], kind) if r["code"] == row["code"]]
    out = {**(listed[0] if listed else {}), "kind": kind, "kind_label": KINDS[kind], "id": row["id"],
           "proof": row.get("proof"), "reason": row.get("reason"), "note": row.get("note")}
    out["history"] = db.fetch_all("""
        SELECT l.occurred_at, l.action, coalesce(l.after ->> 'for', a.display_name, a.email, 'System') AS by_name,
               l.after, l.reason
          FROM audit_log l LEFT JOIN user_accounts a ON a.id = l.user_account_id
         WHERE l.entity_type = :t AND l.entity_id = :i ORDER BY l.occurred_at DESC LIMIT 100""",
                                  t=_ENTITY[kind], i=row["id"])
    return out


def extend(code: str, new_end: date | None) -> dict:
    """Move a code's end date (later, or earlier but not in the past)."""
    found = _row(code)
    if not found:
        raise PromoError("No such code.")
    if new_end is None or new_end < date.today():
        raise PromoError("Pick an end date from today on.")
    kind, row = found
    if row["status"] != "active":
        raise PromoError("That code is stopped or used, so its end date can't change.")
    with db.transaction() as conn:
        conn.execute(text(f"UPDATE {_TABLE[kind]} SET expires_at = :e, updated_at = now() WHERE id = :i"),
                     {"e": _end_of(new_end), "i": row["id"]})
        audit.record(conn, "promo.end_date", _ENTITY[kind], row["id"],
                     before={"expires_at": row["expires_at"].isoformat()},
                     after={"code": row["code"], "expires_on": new_end.isoformat()})
        if kind == "DC":
            _sync_stripe(conn, row["id"])
    return detail(row["code"])


def stop(code: str, why: str) -> dict:
    """Stop a code from being used again. What it already paid for stays."""
    found = _row(code)
    if not found:
        raise PromoError("No such code.")
    if not (why or "").strip():
        raise PromoError("Say why the code is being stopped.")
    kind, row = found
    with db.transaction() as conn:
        extra = ", void_reason = :why" if kind == "SC" else ""
        conn.execute(text(f"""UPDATE {_TABLE[kind]} SET status = 'void', voided_at = now(), updated_at = now(){extra}
                              WHERE id = :i AND status = 'active'"""), {"i": row["id"], "why": why.strip()[:300]})
        audit.record(conn, "promo.stop", _ENTITY[kind], row["id"], after={"code": row["code"]},
                     reason=why.strip()[:300])
        if kind == "DC":
            _sync_stripe(conn, row["id"])
    return detail(row["code"])


def add_business_seats(code: str, add: int, payment_ref: str) -> dict:
    """More seats on a BC- code, only with the company's payment (an invoice or receipt number)."""
    from . import corporate
    if not (payment_ref or "").strip():
        raise PromoError("Seats are added only once the company has paid: enter the invoice or receipt number.")
    if kind_of(code) != "BC":
        raise PromoError("Seats can be added to business (BC-) codes only.")
    try:
        corporate.add_seats(code, add, None)
    except corporate.CorporateError as exc:
        raise PromoError(str(exc)) from exc
    row = _row(code)[1]
    with db.transaction() as conn:
        audit.record(conn, "promo.seats_paid", "corporate_code", row["id"],
                     after={"code": row["code"], "added": add, "payment": payment_ref.strip()[:200]})
    return detail(row["code"])


# --- SC- student credit: find the seat ----------------------------------------------------------------------------

def seats_for_credit(q: str) -> list[dict]:
    """Paid seats that can become a student credit (12/29: the form searches the student, not a booking reference).
    Matches the attendee's or the payer's name or email. Each row says what the code will be worth (what was paid
    for the seat, less refunds) and who gets it (the person who paid)."""
    q = (q or "").strip()
    if len(q) < 2:
        return []
    rows = db.fetch_all("""
        SELECT r.id, r.public_id, r.status, r.cancel_reason_code, r.attendee_first_name, r.attendee_last_name,
               r.attendee_email, o.buyer_first_name, o.buyer_last_name, o.buyer_email,
               s.starts_at, s.time_zone, cf.name AS course_name, si.name AS site_name, s.metro_id,
               r.amount_paid_cents - r.amount_refunded_cents
                 - (SELECT coalesce(sum(f.amount_cents), 0) FROM refunds f
                     WHERE f.registration_id = r.id AND f.status IN ('requested', 'approved', 'processing')) AS worth_cents
          FROM registrations r
          JOIN orders o ON o.id = r.order_id
          JOIN sessions s ON s.id = r.session_id
          JOIN course_families cf ON cf.id = s.course_family_id
          JOIN sites si ON si.id = s.site_id
         WHERE (r.status IN ('confirmed', 'displaced')
                OR (r.status = 'cancelled' AND r.cancel_reason_code IS DISTINCT FROM 'credit'))
           AND NOT EXISTS (SELECT 1 FROM credit_codes c WHERE c.source_registration_id = r.id)
           AND (r.attendee_email ILIKE :like OR o.buyer_email ILIKE :like
                OR (r.attendee_first_name || ' ' || r.attendee_last_name) ILIKE :like
                OR (o.buyer_first_name || ' ' || o.buyer_last_name) ILIKE :like
                -- 12/30 meeting: or the phone (any 7+ digits of it)
                OR (length(:digits) >= 7 AND (right(regexp_replace(coalesce(r.attendee_phone_e164, ''), '[^0-9]', '', 'g'), 10)
                                                LIKE '%' || :digits || '%'
                                              OR right(regexp_replace(coalesce(o.buyer_phone_e164, ''), '[^0-9]', '', 'g'), 10)
                                                LIKE '%' || :digits || '%')))
         ORDER BY s.starts_at DESC LIMIT 40""", like=f"%{q}%", digits=re.sub(r"\D", "", q)[-10:])
    user = auth.current_user()
    return [r for r in rows if r["worth_cents"] > 0 and user.can("booking.credit", r["metro_id"])]


def credit_from_seat(registration_public_id: str, *, expires_on: date | None, reason: str) -> dict:
    """Turn the chosen seat into an SC- code worth what it paid; the code goes to the payer."""
    from . import selfservice
    if not (reason or "").strip():
        raise PromoError("Say why the seat is being turned into credit.")
    reg = db.fetch_one("SELECT id FROM registrations WHERE CAST(public_id AS text) = lower(:r)",
                       r=(registration_public_id or "").strip())
    if reg is None:
        raise PromoError("Pick the seat to turn into credit.")
    try:
        code = selfservice.to_credit(reg["id"], staff=True, note=reason)["code"]
    except selfservice.SelfServiceError as exc:
        raise PromoError(str(exc)) from exc
    if expires_on:
        extend(code, expires_on)
    return detail(code)


# --- BC- business seats: the companies to generate a code for ------------------------------------------------------

def companies(q: str = "") -> list[dict]:
    """Companies the Ops Hub can generate a business seats code for (12/30): every company that has booked as a
    business (its latest contact) and every company that already has a code, newest first. `q` matches the company,
    contact name or email."""
    like = f"%{(q or '').strip()}%"
    return db.fetch_all("""
        WITH booked AS (
            SELECT DISTINCT ON (lower(o.business_name)) o.business_name AS name, o.buyer_first_name AS first_name,
                   o.buyer_last_name AS last_name, o.buyer_email AS email, o.created_at AS last_at
              FROM orders o
             WHERE o.booking_type = 'business' AND o.business_name IS NOT NULL
               AND o.status IN ('paid', 'partially_refunded', 'awaiting_payment')
             ORDER BY lower(o.business_name), o.created_at DESC),
        coded AS (
            SELECT DISTINCT ON (lower(c.company_name)) c.company_name AS name, split_part(u.display_name, ' ', 1) AS first_name,
                   nullif(substr(u.display_name, length(split_part(u.display_name, ' ', 1)) + 2), '') AS last_name,
                   u.email::text AS email, c.created_at AS last_at
              FROM corporate_codes c JOIN user_accounts u ON u.id = c.poc_user_id
             ORDER BY lower(c.company_name), c.created_at DESC),
        allc AS (SELECT * FROM booked UNION ALL SELECT * FROM coded)
        SELECT DISTINCT ON (lower(a.name)) a.name, a.first_name, a.last_name, a.email, a.last_at,
               (SELECT count(*) FROM corporate_codes c WHERE lower(c.company_name) = lower(a.name)) AS codes,
               (SELECT count(*) FROM registrations r JOIN orders o ON o.id = r.order_id
                 WHERE o.booking_type = 'business' AND lower(o.business_name) = lower(a.name)
                   AND r.status IN ('confirmed', 'attended')) AS seats_booked
          FROM allc a
         WHERE :empty OR a.name ILIKE :q OR a.email ILIKE :q OR (a.first_name || ' ' || coalesce(a.last_name, '')) ILIKE :q
         ORDER BY lower(a.name), a.last_at DESC
         LIMIT 100""", q=like, empty=not (q or "").strip())
