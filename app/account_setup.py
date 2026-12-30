"""Accounts the engine makes for people, their temporary passwords, and the account emails (12/29 testing notes).

Who gets an account made for them:
  * someone booked by another person (bring a friend, an employer's staff): at payment, if their email has none;
  * a company's point of contact, when customer service makes a company code;
  * a caller customer service books by phone.

The first email (GHL, one message) carries a temporary password when the account has no way in yet. The password is
made when the email is sent, so it is never kept anywhere in the engine but as a hash; the identity is marked
must_change. Signing in with it works, but every page then shows a "Choose your password" window and refuses any
other change until they choose their own (init_app). Choosing it confirms the email (the password came to that inbox).

Account emails (queue_message): the engine writes the words (subject, heading, body, button) into the contact's
"NBC Message …" fields and adds the nbc-engine-message tag; GHL's one "NBC Accounts | Engine message" workflow sends
them in the branded layout. Kinds: welcome (self sign-up), booked_for_you (seat booked by someone else: the booking
and the way in, in one email), company_contact (a company code), phone_booking (the booking, the way in and the
payment link).
"""

from __future__ import annotations

import secrets
import time

from flask import Flask, abort, g, request, session
from sqlalchemy import text
from sqlalchemy.engine import Connection
from werkzeug.security import generate_password_hash

from . import db

ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"          # no 0/O, 1/I/L
KINDS = ("welcome", "booked_for_you", "company_contact", "phone_booking")


class PasswordError(ValueError):
    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field = field
        self.message = message


def temp_password() -> str:
    """e.g. NBC-7KQ4-M2XT: easy to read and type."""
    part = lambda: "".join(secrets.choice(ALPHABET) for _ in range(4))  # noqa: E731
    return f"NBC-{part()}-{part()}"


def ensure_account(conn: Connection, email: str, first: str, last: str) -> tuple[int, bool]:
    """The account for this email, made (a student, no way in yet) if there's none. -> (id, made now)."""
    email = (email or "").strip().lower()
    uid = conn.execute(text("SELECT id FROM user_accounts WHERE email = :e"), {"e": email}).scalar()
    if uid:
        return uid, False
    name = f"{(first or '').strip()} {(last or '').strip()}".strip() or email.split("@")[0]
    uid = conn.execute(text("""INSERT INTO user_accounts (email, display_name, status) VALUES (:e, :n, 'active')
                               RETURNING id"""), {"e": email, "n": name[:120]}).scalar_one()
    conn.execute(text("INSERT INTO user_roles (user_account_id, role_code) VALUES (:u, 'student')"), {"u": uid})
    return uid, True


def can_sign_in(conn: Connection, uid: int) -> bool:
    """Has a way in they chose: a password they've used or set themselves, or Google / Microsoft."""
    return bool(conn.execute(text("""
        SELECT 1 FROM user_identities
         WHERE user_account_id = :u AND (provider <> 'password' OR NOT must_change)
    """), {"u": uid}).first())


def issue_temp_password(conn: Connection, uid: int) -> str | None:
    """A new temporary password for an account with no way in of its own yet; None if they can sign in already
    (the email then says to sign in as usual). Call inside the transaction that sends it."""
    if can_sign_in(conn, uid):
        return None
    pw = temp_password()
    email = conn.execute(text("SELECT email FROM user_accounts WHERE id = :u"), {"u": uid}).scalar_one()
    conn.execute(text("""
        INSERT INTO user_identities (user_account_id, provider, subject, password_hash, password_changed_at,
                                     must_change)
        VALUES (:u, 'password', lower(:e), :h, now(), true)
        ON CONFLICT (provider, subject) DO UPDATE
           SET password_hash = EXCLUDED.password_hash, password_changed_at = now(), must_change = true,
               failed_attempts = 0, locked_until = NULL
         WHERE user_identities.user_account_id = :u
    """), {"u": uid, "e": email, "h": generate_password_hash(pw)})
    return pw


def must_change(uid: int) -> bool:
    return bool(db.fetch_value("""SELECT 1 FROM user_identities WHERE user_account_id = :u AND provider = 'password'
                                    AND must_change""", u=uid))


def choose_password(uid: int, password: str, confirm: str) -> None:
    """Replace the temporary password with their own; the email counts as confirmed."""
    from flask import current_app
    from werkzeug.security import check_password_hash
    least = current_app.config["PASSWORD_MIN_LENGTH"]
    if len(password) < least:
        raise PasswordError("password", f"Use at least {least} characters.")
    if password != confirm:
        raise PasswordError("confirm_password", "The two passwords don't match.")
    with db.transaction() as conn:
        row = conn.execute(text("""SELECT id, password_hash FROM user_identities
                                    WHERE user_account_id = :u AND provider = 'password' AND must_change
                                    FOR NO KEY UPDATE"""), {"u": uid}).mappings().first()
        if row is None:
            return
        if check_password_hash(row["password_hash"], password):
            raise PasswordError("password", "Choose a new password, not the temporary one from the email.")
        conn.execute(text("""UPDATE user_identities SET password_hash = :h, password_changed_at = now(),
                                    must_change = false WHERE id = :i"""),
                     {"h": generate_password_hash(password), "i": row["id"]})
        conn.execute(text("UPDATE user_accounts SET email_verified_at = COALESCE(email_verified_at, now()) "
                          "WHERE id = :u"), {"u": uid})
        conn.execute(text("SELECT grant_student_role_if_booked(:u)"), {"u": uid})
    session["verified"] = True
    g.pop("current_user", None)


def queue_message(conn: Connection, kind: str, uid: int, *, key: str, **payload) -> None:
    """Queue one account email (GHL), in the same transaction as the change it's about."""
    assert kind in KINDS, kind
    from .integrations import outbox
    outbox.enqueue(conn, "ghl", "account_message", key=f"acct-msg:{kind}:{key}", entity_type="user_account",
                   entity_id=uid, payload={"kind": kind, "user_id": uid, **payload})


def queue_again(kind: str, uid: int, **payload) -> None:
    """A resend (a fresh temporary password if they still haven't chosen one)."""
    with db.transaction() as conn:
        queue_message(conn, kind, uid, key=f"{uid}:{int(time.time())}", **payload)


# --- The "Choose your password" window ----------------------------------------------------

ALLOWED = {"account.choose_password", "account.sign_out", "static", "health.health"}


def init_app(app: Flask) -> None:
    @app.before_request
    def _temporary_password_first():
        from . import auth
        g.must_choose_password = False
        if request.blueprint in ("api", "webhooks") or request.endpoint in ALLOWED:
            return None
        user = auth.current_user()
        if user is None or auth.viewing_as() or not must_change(user.id):
            return None
        g.must_choose_password = True
        if request.method not in ("GET", "HEAD"):
            abort(403)
        return None

    @app.context_processor
    def _birth_lists():
        return {"birth_months": MONTHS, "birth_years": birth_years()}

    @app.context_processor
    def _window():
        out = {"must_choose_password": bool(g.get("must_choose_password"))}
        if out["must_choose_password"]:
            from . import auth
            user = auth.current_user()
            out["window_needs_birth"] = bool(user and needs_birth(user.id))
            out["window_needs_phone"] = bool(user and needs_phone(user.email))
        return out


# --- Birth month and year (0043, the 12/30 meeting) -----------------------------------------------
# Asked once, on the account, when it is set up: at sign-up, in the "Choose your password" window (an account made
# at booking: a friend, an employee), on an invite, or on the dashboard for an older account that has none. Never on
# a registration form, so an employer or a friend's booker never enters it. The roster's Under 18 flag reads it.

MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December"]


def birth_years() -> list[int]:
    from datetime import date
    this = date.today().year
    return list(range(this - 8, this - 101, -1))


def needs_birth(uid: int | None) -> bool:
    if not uid:
        return False
    return bool(db.fetch_value("""SELECT 1 FROM user_accounts u JOIN user_roles r ON r.user_account_id = u.id
                                   WHERE u.id = :u AND u.birth_year IS NULL AND r.role_code = 'student'""", u=uid))


def read_birth(form) -> tuple[int, int]:
    """(year, month) from the form's birth_month and birth_year, or a PasswordError worded for the person."""
    from datetime import date
    try:
        month, year = int(form.get("birth_month") or 0), int(form.get("birth_year") or 0)
    except (TypeError, ValueError):
        month = year = 0
    if not 1 <= month <= 12:
        raise PasswordError("birth_month", "Choose the month you were born.")
    today = date.today()
    if not today.year - 110 <= year <= today.year or (year, month) > (today.year, today.month):
        raise PasswordError("birth_year", "Choose the year you were born.")
    return year, month


def save_birth(uid: int, year: int, month: int) -> None:
    with db.transaction() as conn:
        conn.execute(text("UPDATE user_accounts SET birth_year = :y, birth_month = :m, updated_at = now() "
                          "WHERE id = :u"), {"y": year, "m": month, "u": uid})


def needs_birth_date(email: str) -> bool:
    """0039: a friend (or anyone booked by someone else) gives their own date of birth when they set up the account:
    asked while birth dates are required and one of their upcoming seats has none."""
    from . import booking_setup
    if not booking_setup.setting("require_birth_date", False):
        return False
    return bool(db.fetch_value("""SELECT 1 FROM registrations r JOIN sessions s ON s.id = r.session_id
                                   WHERE lower(r.attendee_email) = lower(:e) AND r.attendee_birth_date IS NULL
                                     AND r.status IN ('confirmed', 'awaiting_payment') AND s.starts_at > now()
                                   LIMIT 1""", e=email))


def save_birth_date(email: str, raw: str) -> None:
    """Their date of birth onto their upcoming seats that have none (0039)."""
    from datetime import date
    try:
        d = date.fromisoformat((raw or "").strip())
    except ValueError:
        raise PasswordError("birth_date", "Enter your date of birth.") from None
    if d > date.today() or d.year < date.today().year - 110:
        raise PasswordError("birth_date", "Check your date of birth.")
    with db.transaction() as conn:
        conn.execute(text("""UPDATE registrations r SET attendee_birth_date = :d
                              FROM sessions s WHERE s.id = r.session_id AND lower(r.attendee_email) = lower(:e)
                               AND r.attendee_birth_date IS NULL AND r.status IN ('confirmed', 'awaiting_payment')
                               AND s.starts_at > now()"""), {"d": d, "e": email})


def needs_phone(email: str) -> bool:
    """12/30: someone booked by another person may have no mobile on their seat yet; they give it at first sign-in."""
    return bool(db.fetch_value("""SELECT 1 FROM registrations r JOIN sessions s ON s.id = r.session_id
                                   WHERE lower(r.attendee_email) = lower(:e) AND r.attendee_phone_e164 IS NULL
                                     AND r.status IN ('confirmed', 'awaiting_payment') AND s.starts_at > now()
                                   LIMIT 1""", e=email))


def save_phone(email: str, raw: str) -> None:
    """Their mobile onto their upcoming seats that have none (12/30); GHL hears of it with the next seat update."""
    from .integrations import checkout
    phone = checkout.normalise_phone(raw or "")
    if not phone:
        raise PasswordError("phone", "Enter your mobile phone number.")
    with db.transaction() as conn:
        conn.execute(text("""UPDATE registrations r SET attendee_phone_e164 = :p
                              FROM sessions s WHERE s.id = r.session_id AND lower(r.attendee_email) = lower(:e)
                               AND r.attendee_phone_e164 IS NULL AND r.status IN ('confirmed', 'awaiting_payment')
                               AND s.starts_at > now()"""), {"p": phone, "e": email})
        conn.execute(text("UPDATE people SET phone_e164 = COALESCE(phone_e164, :p) WHERE lower(email) = lower(:e)"),
                     {"p": phone, "e": email})
