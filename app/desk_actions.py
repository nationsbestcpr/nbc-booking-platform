"""Messages customer service sends a student from the Ops Hub's student search (Build checklist e16, e17), and the
password reset students ask for themselves.

    resend_confirmation(seat)    the booking confirmation again (GHL workflow on nbc-resend-confirmation)
    send_receipt(seat)           a link to the order's receipt (nbc-send-receipt)
    send_review_link(seat)       the Google review link (nbc-google-review; off while google_review_url is blank)
    survey_link(seat)            the class survey link with the student's details filled in (nothing is sent)
    password_reset(email)        a one-time "choose a new password" link (nbc-password-reset)

The booking app never emails anyone: each of these puts what the email needs on the student's GHL contact and
adds the tag its workflow starts on (app/integrations/ghl.py, booking_message and password_reset).
"""

from __future__ import annotations

import time
from urllib.parse import quote

from sqlalchemy import text

from . import audit, db

MESSAGES = {"confirmation": "booking.confirmation_resend", "receipt": "booking.receipt_send",
            "review": "booking.review_link_send"}


class ActionError(ValueError):
    """Why the message can't go, worded for the desk."""


def _setting(key: str):
    return db.fetch_value("SELECT value FROM app_settings WHERE key = :k", k=key)


def _seat(registration_id: int) -> dict:
    r = db.fetch_one("""
        SELECT r.id, r.public_id, r.status, r.attendee_first_name, r.attendee_last_name, r.attendee_email,
               o.public_id AS order_public_id, s.public_id AS class_public_id, s.starts_at, s.time_zone,
               cf.name AS course_name
          FROM registrations r JOIN orders o ON o.id = r.order_id JOIN sessions s ON s.id = r.session_id
          JOIN course_families cf ON cf.id = s.course_family_id
         WHERE r.id = :r""", r=registration_id)
    if r is None:
        raise ActionError("That booking isn't there any more.")
    return r


def _queue(registration_id: int, kind: str) -> None:
    from .integrations.outbox import enqueue
    with db.transaction() as conn:
        enqueue(conn, "ghl", "booking_message", key=f"ghl-{kind}-{registration_id}-{int(time.time() * 1000)}",
                entity_type="registration", entity_id=registration_id,
                payload={"registration_id": registration_id, "kind": kind})
        audit.record(conn, MESSAGES[kind], "registration", registration_id)


def resend_confirmation(registration_id: int) -> None:
    r = _seat(registration_id)
    if r["status"] not in ("confirmed", "completed", "displaced"):
        raise ActionError("Only a paid seat has a confirmation to send.")
    _queue(registration_id, "confirmation")


def send_receipt(registration_id: int) -> None:
    r = _seat(registration_id)
    if r["status"] in ("pending", "expired"):
        raise ActionError("This seat was never paid for, so there's no receipt.")
    _queue(registration_id, "receipt")


def send_review_link(registration_id: int) -> None:
    if not (_setting("google_review_url") or "").strip():
        raise ActionError("No Google review link is set yet (Superadmin → Business settings).")
    r = _seat(registration_id)
    if r["status"] != "completed":
        raise ActionError("Send the review link once the student has completed the class.")
    _queue(registration_id, "review")


def survey_link(registration_id: int) -> str | None:
    """The class survey link with this student's details filled in, or None while no survey link is set."""
    template = (_setting("class_survey_url") or "").strip()
    if not template:
        return None
    from .filters import local_dt
    r = _seat(registration_id)
    values = {"booking": str(r["public_id"]), "class": str(r["class_public_id"]),
              "first_name": r["attendee_first_name"], "last_name": r["attendee_last_name"],
              "email": r["attendee_email"], "course": r["course_name"],
              "date": local_dt(r["starts_at"], r["time_zone"]).strftime("%Y-%m-%d")}
    out = template
    for k, v in values.items():
        out = out.replace("{" + k + "}", quote(str(v or ""), safe=""))
    return out


def password_reset(email: str, *, by_staff: bool) -> bool:
    """Queue a "choose a new password" link for the account with this email. Returns whether one was queued (False
    for an unknown or switched-off account, or when one went in the last 10 minutes). Students asking for one get
    the same answer either way."""
    email = (email or "").strip().lower()
    if not email or "@" not in email or len(email) > 254:
        return False
    acct = db.fetch_one("SELECT id FROM user_accounts WHERE lower(email) = :e AND status = 'active'", e=email)
    if acct is None:
        return False
    from .integrations.outbox import enqueue
    bucket = int(time.time() // 600)
    with db.transaction() as conn:
        fresh = conn.execute(text("""
            INSERT INTO notifications (kind, audience, channel, provider, recipient, subject_type, subject_id,
                                       dedupe_key, status)
            VALUES ('password_reset', 'customer', 'email', 'ghl', :to, 'user_account', :u, :k, 'queued')
            ON CONFLICT (dedupe_key) DO NOTHING RETURNING id
        """), {"to": email, "u": acct["id"], "k": f"pw-reset:{acct['id']}:{bucket}"}).scalar()
        if fresh is None and not by_staff:
            return False
        enqueue(conn, "ghl", "password_reset", key=f"pw-reset-{acct['id']}-{int(time.time() * 1000)}",
                entity_type="user_account", entity_id=acct["id"],
                payload={"user_id": acct["id"], "notification_id": fresh})
        if by_staff:
            audit.record(conn, "user.password_reset_sent", "user_account", acct["id"])
    return True
