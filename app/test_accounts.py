"""Delete an account on the test site, so the same email can sign up again (12/29, Christopher).

Testing starts by signing up as a student or an instructor with your own email, booking, cancelling, and checking
the GoHighLevel emails. To run it again with the same email, a Superadmin deletes the account on its Users page.

What goes: everything the account owns or that was booked with its email: its orders (and their seats, holds,
payments made in test mode, refunds, add-ons, shipments), seats booked for it by others, waiting places, its contact
row, sign-ins, roles and links. Rows that only point at it as "who did it" keep the row and lose the link. The action
log is append-only, so an account it names is renamed to a dead address and switched off instead of removed: either
way the email is free. Never on the live site, never a Superadmin or the Ops Hub's own account.
"""

from __future__ import annotations

import uuid

from flask import current_app
from sqlalchemy import text
from sqlalchemy.engine import Connection

from . import audit, db

KEEP = {"audit_log"}            # append-only: never touched


class DeleteError(ValueError):
    pass


def allowed() -> bool:
    return current_app.config.get("APP_ENV") != "production"


def _fks(conn: Connection, table: str) -> list[dict]:
    """Single-column foreign keys pointing at table.id: (child table, column, nullable, child has an id column)."""
    return [dict(r) for r in conn.execute(text("""
        SELECT c.conrelid::regclass::text AS child, a.attname AS col, NOT a.attnotnull AS nullable,
               EXISTS (SELECT 1 FROM pg_attribute x WHERE x.attrelid = c.conrelid AND x.attname = 'id'
                          AND NOT x.attisdropped) AS has_id
          FROM pg_constraint c
          JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
          JOIN pg_attribute r ON r.attrelid = c.confrelid AND r.attnum = c.confkey[1]
         WHERE c.contype = 'f' AND c.confrelid = to_regclass(:t) AND array_length(c.conkey, 1) = 1
           AND r.attname = 'id'
    """), {"t": table}).mappings()]


def _purge(conn: Connection, table: str, ids: list[int], counts: dict, *, delete_self: bool = True) -> None:
    """Delete these rows of table and what only exists for them; clear links to them from everything else."""
    ids = sorted({i for i in ids if i is not None})
    if not ids:
        return
    for fk in _fks(conn, table):
        child, col = fk["child"], fk["col"]
        if child in KEEP or (child == table and col == "id"):
            continue
        if fk["nullable"]:
            sp = conn.begin_nested()
            try:
                conn.execute(text(f'UPDATE {child} SET "{col}" = NULL WHERE "{col}" = ANY(:ids)'), {"ids": ids})
                sp.commit()
                continue
            except Exception:                                   # noqa: BLE001 - the row needs the link: it goes too
                sp.rollback()
        if fk["has_id"]:
            kids = conn.execute(text(f'SELECT id FROM {child} WHERE "{col}" = ANY(:ids)'), {"ids": ids}).scalars().all()
            _purge(conn, child, list(kids), counts)
        else:
            n = conn.execute(text(f'DELETE FROM {child} WHERE "{col}" = ANY(:ids)'), {"ids": ids}).rowcount
            counts[child] = counts.get(child, 0) + n
    if delete_self:
        n = conn.execute(text(f"DELETE FROM {table} WHERE id = ANY(:ids)"), {"ids": ids}).rowcount
        counts[table] = counts.get(table, 0) + n


def delete_account(user_id: int) -> dict:
    """Delete the account and everything tied to it (see the module docstring). Returns what went."""
    if not allowed():
        raise DeleteError("Accounts can't be deleted on the live site.")
    acct = db.fetch_one("""
        SELECT a.id, a.email, a.display_name,
               EXISTS (SELECT 1 FROM user_roles ur JOIN roles r ON r.code = ur.role_code
                        WHERE ur.user_account_id = a.id AND ur.revoked_at IS NULL AND (r.grants_all OR r.is_service))
                 AS protected
          FROM user_accounts a WHERE a.id = :u
    """, u=user_id)
    if not acct:
        raise DeleteError("That account doesn't exist.")
    if acct["protected"]:
        raise DeleteError("Superadmin accounts and the Ops Hub's own account can't be deleted.")
    email = (acct["email"] or "").lower()
    counts: dict[str, int] = {}
    with db.transaction() as conn:
        orders = conn.execute(text("""SELECT id FROM orders WHERE buyer_user_id = :u OR lower(buyer_email) = :e
                                       OR parent_order_id IN (SELECT id FROM orders WHERE buyer_user_id = :u)"""),
                              {"u": user_id, "e": email}).scalars().all()
        seats = conn.execute(text("SELECT id FROM registrations WHERE lower(attendee_email) = :e"),
                             {"e": email}).scalars().all()
        people = conn.execute(text("SELECT id FROM people WHERE lower(email) = :e"), {"e": email}).scalars().all()
        waiting = conn.execute(text("""SELECT id FROM waitlist_entries
                                        WHERE buyer_user_id = :u OR lower(email) = :e"""),
                               {"u": user_id, "e": email}).scalars().all()
        _purge(conn, "waitlist_entries", list(waiting), counts)
        _purge(conn, "registrations", list(seats), counts)
        _purge(conn, "orders", list(orders), counts)
        _purge(conn, "people", list(people), counts)
        named = conn.execute(text("SELECT EXISTS (SELECT 1 FROM audit_log WHERE user_account_id = :u)"),
                             {"u": user_id}).scalar()
        # The account's own rows go (sign-ins, roles, links); "who did it" columns elsewhere are cleared.
        _purge(conn, "user_accounts", [user_id], counts, delete_self=not named)
        if named:
            conn.execute(text("""
                UPDATE user_accounts SET email = :dead, display_name = 'Deleted test account', status = 'deactivated'
                 WHERE id = :u
            """), {"u": user_id, "dead": f"deleted-{user_id}-{uuid.uuid4().hex[:6]}@deleted.invalid"})
        audit.record(conn, "user.delete_test", "user_account", user_id,
                     before={"email": acct["email"], "name": acct["display_name"]},
                     after={"removed": {k: v for k, v in counts.items() if v}, "kept_renamed": bool(named)})
    return {"email": acct["email"], "counts": {k: v for k, v in counts.items() if v}, "renamed": bool(named)}

