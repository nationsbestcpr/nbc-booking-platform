"""Keys other tools (the NBC Ops Hub) use to call the booking engine's API (/api/v1).

A key looks like ``nbc_<8 letters/digits>_<secret>``. The first part (the
prefix) is stored so a key can be named on screen; only a SHA-256 hash of the
secret is kept, and the whole key is shown once, when a Superadmin makes it.

Each key has a list of permissions it may use. Every call also names the person
it is for (``X-Acting-User``, an email; ``X-Acting-Name`` optional). A Superadmin
with a booking-app account: the call runs as them, limited to the key's
permissions. Anyone else (customer service works only in the Ops Hub, 0031): the
call runs as the Ops Hub's own service account (NBC Ops Hub), limited the same
way; the hub vouches for the person and their name is written to the action log.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import text

from . import audit, auth, db

KEY_RE = re.compile(r"^nbc_([a-z0-9]{8})_([A-Za-z0-9_-]{32,})$")
_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"


class ApiKeyError(ValueError):
    """A problem making or switching off a key, worded for the Superadmin."""


def _hash(secret: str) -> bytes:
    return hashlib.sha256(secret.encode()).digest()


@dataclass
class Key:
    id: int
    name: str
    prefix: str
    permissions: set[str] = field(default_factory=set)


def create(name: str, permissions: list[str], expires_at: datetime | None = None) -> tuple[int, str]:
    """Make a key for a tool. Returns (key id, the full key: shown once, never stored)."""
    name = name.strip()[:80]
    if not name:
        raise ApiKeyError("Name the tool this key is for, like “NBC Ops Hub”.")
    valid = {p["code"] for p in db.fetch_all("SELECT code FROM permissions")}
    wanted = sorted(set(permissions))
    if not wanted:
        raise ApiKeyError("Tick at least one thing this key may do.")
    if not set(wanted) <= valid:
        raise ApiKeyError("One of the permissions isn't known.")
    prefix = "".join(secrets.choice(_ALPHABET) for _ in range(8))
    secret = secrets.token_urlsafe(32)
    with db.transaction() as conn:
        key_id = conn.execute(text("""
            INSERT INTO api_keys (name, prefix, secret_hash, created_by_user_id, expires_at)
            VALUES (:n, :p, :h, :u, :e) RETURNING id
        """), {"n": name, "p": prefix, "h": _hash(secret), "u": auth.current_user().id, "e": expires_at}).scalar_one()
        conn.execute(text("""
            INSERT INTO api_key_permissions (api_key_id, permission_code) SELECT :k, unnest(CAST(:perms AS text[]))
        """), {"k": key_id, "perms": wanted})
        audit.record(conn, "api_key.create", "api_key", key_id,
                     after={"name": name, "prefix": prefix, "permissions": wanted})
    return key_id, f"nbc_{prefix}_{secret}"


def add_permissions(key_id: int, permissions: list[str]) -> tuple[str, list[str]]:
    """Let a working key do more: adds the permissions it doesn't have yet (never takes any away). Returns
    (its name, what was added). The secret is unchanged, so the tool using it keeps working."""
    valid = {p["code"] for p in db.fetch_all("SELECT code FROM permissions")}
    wanted = sorted(set(permissions) & valid)
    with db.transaction() as conn:
        row = conn.execute(text("SELECT name FROM api_keys WHERE id = :k AND revoked_at IS NULL FOR NO KEY UPDATE"),
                           {"k": key_id}).mappings().first()
        if row is None:
            raise ApiKeyError("That key is switched off.")
        added = list(conn.execute(text("""
            INSERT INTO api_key_permissions (api_key_id, permission_code) SELECT :k, unnest(CAST(:perms AS text[]))
            ON CONFLICT DO NOTHING RETURNING permission_code
        """), {"k": key_id, "perms": wanted}).scalars())
        if added:
            audit.record(conn, "api_key.permissions_added", "api_key", key_id, after={"added": sorted(added)})
    return row["name"], sorted(added)


def revoke(key_id: int) -> str:
    """Switch a key off at once. Returns its name."""
    with db.transaction() as conn:
        row = conn.execute(text("""
            UPDATE api_keys SET revoked_at = now(), revoked_by_user_id = :u
             WHERE id = :k AND revoked_at IS NULL RETURNING name, prefix
        """), {"k": key_id, "u": auth.current_user().id}).mappings().first()
        if row is None:
            raise ApiKeyError("That key is already switched off.")
        audit.record(conn, "api_key.revoke", "api_key", key_id, before={"name": row["name"], "prefix": row["prefix"]})
    return row["name"]


def verify(raw: str) -> Key | None:
    """The live key this is, or None (unknown, wrong secret, switched off or expired)."""
    m = KEY_RE.match(raw or "")
    if not m:
        return None
    row = db.fetch_one("""
        SELECT id, name, prefix, secret_hash, last_used_at < now() - interval '1 minute' AS stale,
               last_used_at IS NULL AS never
          FROM api_keys
         WHERE prefix = :p AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at > now())
    """, p=m.group(1))
    if not row or not hmac.compare_digest(bytes(row["secret_hash"]), _hash(m.group(2))):
        return None
    if row["stale"] or row["never"]:
        with db.transaction() as conn:
            conn.execute(text("UPDATE api_keys SET last_used_at = now() WHERE id = :k"), {"k": row["id"]})
    perms = {r["permission_code"] for r in db.fetch_all(
        "SELECT permission_code FROM api_key_permissions WHERE api_key_id = :k", k=row["id"])}
    return Key(id=row["id"], name=row["name"], prefix=row["prefix"], permissions=perms)


class ApiUser(auth.CurrentUser):
    """The staff member a call is for, limited to what the key may do. on_behalf_of: the person the Ops Hub vouches
    for when the call runs as its service account ({email, name}), else None."""

    key: Key
    on_behalf_of: dict | None = None

    def can(self, permission: str, metro_id: int | None = None) -> bool:
        return permission in self.key.permissions and super().can(permission, metro_id)


SERVICE_ACCOUNT_SQL = """
    SELECT a.id FROM user_accounts a
      JOIN user_roles ur ON ur.user_account_id = a.id AND ur.revoked_at IS NULL
      JOIN roles r ON r.code = ur.role_code AND r.is_service
     WHERE a.status = 'active' ORDER BY a.id LIMIT 1"""


def acting_user(key: Key, email: str, name: str = "") -> ApiUser | None:
    """Who the call runs as, with the key's limits: the active staff account named on the call, or (0031) the Ops
    Hub's service account acting for that person. None only if neither exists."""
    email = (email or "").strip().lower()[:254]
    uid = db.fetch_value("SELECT id FROM user_accounts WHERE email = :e AND status = 'active'", e=email)
    person = auth.load_user(uid, service=True) if uid else None
    on_behalf = None
    if person is None or not person.is_staff:
        known = db.fetch_one("SELECT display_name FROM user_accounts WHERE email = :e", e=email) if email else None
        svc = db.fetch_value(SERVICE_ACCOUNT_SQL)
        person = auth.load_user(svc, service=True) if svc else None
        if person is None:
            return None
        who = (name or "").strip()[:120] or (known["display_name"] if known else "") or email or "Ops Hub"
        on_behalf = {"email": email or None, "name": who}
    user = ApiUser(id=person.id, email=person.email, display_name=person.display_name,
                   signup_intent=person.signup_intent, email_verified=person.email_verified, roles=person.roles,
                   permissions=person.permissions & key.permissions)
    user.key = key
    user.on_behalf_of = on_behalf
    return user


def listing() -> list[dict]:
    rows = db.fetch_all("""
        SELECT k.id, k.name, k.prefix, k.created_at, k.expires_at, k.last_used_at, k.revoked_at,
               c.display_name AS created_by, r.display_name AS revoked_by,
               coalesce((SELECT array_agg(p.permission_code ORDER BY p.permission_code)
                           FROM api_key_permissions p WHERE p.api_key_id = k.id), '{}') AS permissions
          FROM api_keys k
          JOIN user_accounts c ON c.id = k.created_by_user_id
          LEFT JOIN user_accounts r ON r.id = k.revoked_by_user_id
         ORDER BY k.revoked_at IS NOT NULL, k.created_at DESC
    """)
    return rows
