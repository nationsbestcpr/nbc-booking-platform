"""Corporate codes (Build checklist e13): seats a company bought, used at checkout by anyone with the code.

    create(...)          Customer service (Mark, corporate.manage) makes a code: company, seats, until when, courses.
                         The company's point of contact gets a student account (if they have none) and one email
                         with the code and a temporary password (app/account_setup.py, 12/29).
    for_checkout(...)    At checkout the code covers whole seats of an allowed course (never add-ons), up to the
                         seats left; the database checks the seats, the date and the courses again.
    add_seats(...)       More seats bought (and, if given, a later date); void(...) stops a code.
    for_contact(user)    The point of contact's page: each code, seats left, who used them, their certificates.

The code uses the same generator as credit codes, with its own prefix: BC-XXXX-XXXX (NBC- before 0040).
"""

from __future__ import annotations

from datetime import date, datetime, time, timezone

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from . import audit, auth, db


class CorporateError(ValueError):
    """Why it can't go ahead, worded for the person."""


def _live() -> bool:
    from .integrations import checkout, stripe_api
    return False if checkout.test_checkout() else stripe_api.is_live_key()


def create(*, company: str, poc_email: str, poc_first_name: str, poc_last_name: str, seats: int, expires_on: date,
           course_codes: list[str] | None = None, note: str = "") -> dict:
    """Returns {code, public_id, poc_account_created}."""
    from . import selfservice
    user = auth.current_user()
    company, email = (company or "").strip(), (poc_email or "").strip().lower()
    if not company:
        raise CorporateError("Enter the company's name.")
    if "@" not in email or len(email) > 254:
        raise CorporateError("Enter the point of contact's email.")
    if not isinstance(seats, int) or not 0 < seats <= 5000:
        raise CorporateError("Seats is a whole number from 1 to 5000.")
    if not isinstance(expires_on, date) or expires_on <= date.today():
        raise CorporateError("The code must last until a date after today.")
    families = []
    if course_codes:
        rows = db.fetch_all("SELECT id, code FROM course_families WHERE code = ANY(:c)", c=list(course_codes))
        if len(rows) != len(set(course_codes)):
            raise CorporateError("Courses are course codes: " + ", ".join(
                r["code"] for r in db.fetch_all("SELECT code FROM course_families ORDER BY id")) + ".")
        families = [r["id"] for r in rows]
    created = False
    for _attempt in range(5):
        code = selfservice.new_code("BC")
        try:
            with db.transaction() as conn:
                poc = conn.execute(text("SELECT id FROM user_accounts WHERE lower(email) = :e"), {"e": email}).scalar()
                if poc is None:
                    name = f"{(poc_first_name or '').strip()} {(poc_last_name or '').strip()}".strip() or company
                    poc = conn.execute(text("""INSERT INTO user_accounts (email, display_name, status)
                                               VALUES (:e, :n, 'active') RETURNING id"""),
                                       {"e": email, "n": name}).scalar_one()
                    conn.execute(text("INSERT INTO user_roles (user_account_id, role_code) VALUES (:u, 'student')"),
                                 {"u": poc})
                    created = True
                row = conn.execute(text("""
                    INSERT INTO corporate_codes (code, company_name, poc_user_id, seats_total, course_family_ids,
                                                 expires_at, livemode, note, created_by_user_id)
                    VALUES (:code, :co, :poc, :n, :fam, :exp, :live, :note, :u)
                    RETURNING id, public_id
                """), {"code": code, "co": company[:200], "poc": poc, "n": seats, "fam": families,
                       "exp": datetime.combine(expires_on, time(23, 59), tzinfo=timezone.utc), "live": _live(),
                       "note": (note or "").strip()[:1000] or None, "u": user.id}).mappings().one()
                audit.record(conn, "corporate.create", "corporate_code", row["id"],
                             after={"company": company, "seats": seats, "expires_on": expires_on.isoformat(),
                                    "courses": course_codes or [], "poc_account_created": created})
            break
        except IntegrityError as exc:
            if "already taken" in str(exc.orig) or "corporate_codes_code_key" in str(exc.orig):
                continue
            raise
    else:
        raise CorporateError("Couldn't make a unique code. Try again.")
    # 12/29: the point of contact gets one email with the code and the way in (a temporary password if their account
    # has no way in yet, whether it was made now or earlier).
    from . import account_setup
    with db.transaction() as conn:
        account_setup.queue_message(conn, "company_contact", poc, key=f"code-{row['id']}", code=code,
                                    company=company[:200], seats=seats)
    return {"code": code, "public_id": row["public_id"], "poc_account_created": created}


def _code(raw: str) -> dict | None:
    from .selfservice import clean_code
    return db.fetch_one("""
        SELECT c.*, (SELECT count(*) FROM corporate_code_uses u WHERE u.corporate_code_id = c.id
                       AND u.reversed_at IS NULL) AS seats_used,
               c.expires_at > now() AS live
          FROM corporate_codes c WHERE c.code = :c""", c=clean_code(raw))


def is_corporate(raw: str) -> bool:
    return _code(raw) is not None


def for_checkout(raw: str, *, course_family_id: int, seats: int, price_cents: int, livemode: bool) -> dict:
    """{corporate_id, code, seats, apply_cents}: how many of these seats the code covers, or CorporateError."""
    c = _code(raw)
    if c is None or c["status"] != "active":
        raise CorporateError("We don't know that code. Check it and try again.")
    if not c["live"]:
        raise CorporateError("That company code has run out. Ask your company's contact for a new one.")
    if c["livemode"] != livemode:
        raise CorporateError("That company code is from the test site and can't be used here.")
    if c["course_family_ids"] and course_family_id not in c["course_family_ids"]:
        raise CorporateError("That company code doesn't cover this course.")
    left = c["seats_total"] - c["seats_used"]
    if left <= 0:
        raise CorporateError("That company code has no seats left. Ask your company's contact.")
    n = min(left, seats)
    return {"corporate_id": c["id"], "code": c["code"], "seats": n, "apply_cents": n * price_cents,
            "kind": "corporate"}


def detail(code_id: int) -> dict:
    c = db.fetch_one("""
        SELECT c.public_id, c.code, c.company_name, c.seats_total, c.expires_at, c.status, c.note, c.created_at,
               c.course_family_ids, a.email AS poc_email, a.display_name AS poc_name,
               (SELECT count(*) FROM corporate_code_uses u WHERE u.corporate_code_id = c.id
                  AND u.reversed_at IS NULL) AS seats_used,
               (SELECT array_agg(cf.name ORDER BY cf.id) FROM course_families cf
                 WHERE cf.id = ANY(c.course_family_ids)) AS courses
          FROM corporate_codes c JOIN user_accounts a ON a.id = c.poc_user_id WHERE c.id = :c""", c=code_id)
    c["seats_left"] = c["seats_total"] - c["seats_used"]
    c["uses"] = db.fetch_all("""
        SELECT r.public_id AS booking_id, r.attendee_first_name AS first_name, r.attendee_last_name AS last_name,
               r.attendee_email AS email, r.status, r.certificate_url, s.starts_at, s.time_zone, cf.name AS course,
               si.name AS location, u.created_at AS used_at
          FROM corporate_code_uses u JOIN registrations r ON r.id = u.registration_id
          JOIN sessions s ON s.id = r.session_id JOIN course_families cf ON cf.id = s.course_family_id
          JOIN sites si ON si.id = s.site_id
         WHERE u.corporate_code_id = :c AND u.reversed_at IS NULL AND r.status <> 'pending'
         ORDER BY s.starts_at DESC""", c=code_id)
    return c


def find(raw: str) -> dict | None:
    c = _code(raw)
    return detail(c["id"]) if c else None


def listing(q: str = "") -> list[dict]:
    return db.fetch_all("""
        SELECT c.code, c.company_name, c.seats_total, c.expires_at, c.status, a.email AS poc_email,
               (SELECT count(*) FROM corporate_code_uses u WHERE u.corporate_code_id = c.id
                  AND u.reversed_at IS NULL) AS seats_used
          FROM corporate_codes c JOIN user_accounts a ON a.id = c.poc_user_id
         WHERE :q = '' OR c.company_name ILIKE '%' || :q || '%' OR a.email ILIKE '%' || :q || '%' OR c.code = upper(:q)
         ORDER BY c.created_at DESC LIMIT 200""", q=(q or "").strip())


def add_seats(raw: str, add: int, expires_on: date | None) -> dict:
    c = _code(raw)
    if c is None:
        raise CorporateError("No such code.")
    if not isinstance(add, int) or not 0 <= add <= 5000:
        raise CorporateError("add is a whole number of seats from 0 to 5000.")
    if expires_on is not None and expires_on <= date.today():
        raise CorporateError("The new date must be after today.")
    with db.transaction() as conn:
        conn.execute(text("""
            UPDATE corporate_codes SET seats_total = seats_total + :n,
                   expires_at = CASE WHEN CAST(:exp AS timestamptz) IS NULL THEN expires_at
                                     ELSE GREATEST(expires_at, CAST(:exp AS timestamptz)) END
             WHERE id = :c"""), {"n": add, "c": c["id"],
                                 "exp": datetime.combine(expires_on, time(23, 59), tzinfo=timezone.utc) if expires_on else None})
        audit.record(conn, "corporate.add_seats", "corporate_code", c["id"],
                     after={"added": add, "expires_on": expires_on.isoformat() if expires_on else None})
    return detail(c["id"])


def void(raw: str, why: str) -> dict:
    c = _code(raw)
    if c is None:
        raise CorporateError("No such code.")
    with db.transaction() as conn:
        conn.execute(text("UPDATE corporate_codes SET status = 'void', voided_at = now() WHERE id = :c AND status = 'active'"),
                     {"c": c["id"]})
        audit.record(conn, "corporate.void", "corporate_code", c["id"], reason=(why or "").strip()[:300] or None)
    return detail(c["id"])


def for_contact(user_id: int) -> list[dict]:
    """The codes this person is the point of contact for, each with its seats and who used them."""
    ids = [r["id"] for r in db.fetch_all("SELECT id FROM corporate_codes WHERE poc_user_id = :u ORDER BY created_at DESC",
                                         u=user_id)]
    return [detail(i) for i in ids]
