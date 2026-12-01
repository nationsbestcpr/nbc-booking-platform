"""Instructors choose their own password at first sign-in, on the live site only.

When an admin gives an account the instructor role and it has no way to sign in yet (no password, and Microsoft or
Google never used), GHL emails the instructor a one-time link (outbox 'instructor_password_link'; GHL's workflow on
the tag sends it, never the booking app):

    /welcome/<token>     "Hi Dana, choose your password for dana@example.com."

Opening it and choosing a password proves they read that inbox: the password is saved, the email counts as
confirmed, and they're signed in to the portal. Nobody ever gets a shared or default password on the live site.
Only a hash of the token is kept (action_tokens, purpose 'sign_in_link'); a new link ends the earlier ones, a
used link can't be used again, and links last LINK_DAYS. An admin can send a fresh one from the account's page.

Off on the test site and local copies (PASSWORD_SETUP_LINKS, default: only when APP_ENV is production): there the
test instructor accounts share the test password (app/testdata.py) and nothing is emailed.
"""

from __future__ import annotations

import hashlib
import secrets
import time

from flask import current_app
from sqlalchemy import text
from sqlalchemy.engine import Connection
from werkzeug.security import generate_password_hash

from . import audit, db

LINK_DAYS = 7


class SetupError(ValueError):
    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field = field
        self.message = message


def enabled() -> bool:
    return bool(current_app.config.get("PASSWORD_SETUP_LINKS", current_app.config["APP_ENV"] == "production"))


def _hash(raw: str) -> bytes:
    return hashlib.sha256(raw.encode()).digest()


def needs_link(conn: Connection, user_id: int) -> bool:
    """No way in yet: no password and Microsoft or Google never used."""
    return not conn.execute(text("SELECT 1 FROM user_identities WHERE user_account_id = :u"), {"u": user_id}).first()


def queue(conn: Connection, user_id: int, *, again: bool = False) -> bool:
    """Queue the set-password email (in the same transaction as the role grant). Returns whether it was queued."""
    if not enabled() or (not again and not needs_link(conn, user_id)):
        return False
    from .integrations import outbox
    outbox.enqueue(conn, "ghl", "instructor_password_link",
                   key=f"pw-link:{user_id}:{'again-' + str(int(time.time())) if again else 'first'}",
                   entity_type="user_account", entity_id=user_id, payload={"user_id": user_id})
    return True


def new_link(conn: Connection, user_id: int) -> str:
    """A fresh link for this account (earlier unused ones stop working). Made when GHL is told, never stored."""
    from .invites import base_url
    raw = secrets.token_urlsafe(32)
    conn.execute(text("""UPDATE action_tokens SET expires_at = now()
                          WHERE purpose = 'sign_in_link' AND user_account_id = :u AND used_at IS NULL
                            AND expires_at > now()"""), {"u": user_id})
    conn.execute(text("""INSERT INTO action_tokens (purpose, token_hash, user_account_id, expires_at)
                         VALUES ('sign_in_link', :h, :u, now() + make_interval(days => :d))"""),
                 {"h": _hash(raw), "u": user_id, "d": LINK_DAYS})
    return f"{base_url()}/welcome/{raw}"


def lookup(raw: str) -> dict | None:
    """The account a live link is for, or None (unknown, used, expired, or the account is switched off)."""
    if not raw or len(raw) > 200:
        return None
    return db.fetch_one("""
        SELECT t.id AS token_id, a.id AS user_id, a.email, a.display_name
          FROM action_tokens t JOIN user_accounts a ON a.id = t.user_account_id
         WHERE t.token_hash = :h AND t.purpose = 'sign_in_link' AND t.used_at IS NULL AND t.expires_at > now()
           AND a.status = 'active'
    """, h=_hash(raw))


def set_password(found: dict, password: str, confirm: str) -> None:
    """Save the password the instructor chose, use up the link and confirm the email."""
    minimum = current_app.config["PASSWORD_MIN_LENGTH"]
    if len(password) < minimum:
        raise SetupError("password", f"Use at least {minimum} characters.")
    if password != confirm:
        raise SetupError("confirm_password", "The two passwords don't match.")
    with db.transaction() as conn:
        used = conn.execute(text("""UPDATE action_tokens SET used_at = now()
                                     WHERE id = :t AND used_at IS NULL AND expires_at > now()"""),
                            {"t": found["token_id"]}).rowcount
        if not used:
            raise SetupError("password", "This link has just been used or has expired. Ask NBC for a new one.")
        conn.execute(text("""
            INSERT INTO user_identities (user_account_id, provider, subject, password_hash, password_changed_at)
            VALUES (:u, 'password', lower(:e), :h, now())
            ON CONFLICT (user_account_id, provider) DO UPDATE
               SET password_hash = EXCLUDED.password_hash, password_changed_at = now(),
                   failed_attempts = 0, locked_until = NULL
        """), {"u": found["user_id"], "e": found["email"], "h": generate_password_hash(password)})
        conn.execute(text("""UPDATE user_accounts SET email_verified_at = coalesce(email_verified_at, now()),
                                    updated_at = now() WHERE id = :u"""), {"u": found["user_id"]})
        conn.execute(text("""INSERT INTO audit_log (actor_type, user_account_id, action, entity_type, entity_id)
                             VALUES ('user', :u, 'user.password_set_by_link', 'user_account', :u)"""),
                     {"u": found["user_id"]})


def resend(user_id: int) -> bool:
    """An admin sends a fresh link (a lost or expired email). Returns whether it was queued."""
    with db.transaction() as conn:
        done = queue(conn, user_id, again=True)
        if done:
            audit.record(conn, "user.password_link_sent", "user_account", user_id)
    return done
