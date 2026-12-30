"""Cancelled classes and classes that change date, time or place (Build checklist e6, e7), and the helper-instructor
cutoff (e9).

Cancelled (Airtable's status becomes Cancelled, or staff cancel it): the worker's notify_cancelled() pass, once per
class (sessions.cancel_notified_at), for classes cancelled in the last two days:
  * each paid seat becomes 'displaced' (it stays booked: no automatic credit or refund) and its student is told
    through GHL (nbc-class-cancelled) with a link to their booking page, where moving is free;
  * the class's released instructors are told (nbc-instructor-class-cancelled);
  * the location is told by the Ops Hub (its Cancellation Desk), so no team alert is raised here any more (12/29;
    the class_cancelled_location alert kind stays for old alerts).

Changed: staff replace a class with another one (replace(): POST /api/v1/classes/<old>/replace). Each student gets an
Accept link (nbc-class-change, /change/<token>): accepting moves them to the new class; until then they stay in the
original, and "Keep my original class" says no. class_change_seats keeps each answer (waiting, accepted, declined)
for customer service. The class's instructors are told too (nbc-instructor-class-change).

Too few move (12/30 meeting): a time or date change needs a new class (its Red Cross listing has its own
registration link). low_moves() tells the team when fewer than class_change_min_students (or the course's own
minimum) of the old class's students have moved once they've all answered, or two days before the new class: they
cancel the new class in Airtable (the engine doesn't change the schedule itself). class_changes links the two
classes for history.

Co-instructors: co_cutoff() releases the helper slot co_instructor_cutoff_hours (36) before class when fewer than
the course's co_instructor_min_enrollment students are booked: an open helper request closes, an assigned helper is
released, the seat limit goes back to one instructor's maximum (never below the seats sold), both instructors are
told (nbc-helper-released) and vendor relations gets a team alert.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

from . import audit, auth, db

LINK_DAYS = 30
WHAT = {"date": "a new date", "time": "a new time", "location": "a new place", "several": "a new date and place"}


class ChangeError(ValueError):
    """Why the change can't go ahead, worded for the person."""


def _hash(raw: str) -> bytes:
    return hashlib.sha256(raw.encode()).digest()


# --- Cancelled classes ------------------------------------------------------------------------------------------

def notify_cancelled(limit: int = 50) -> int:
    """Tell students and instructors about classes cancelled in the last two days, once each."""
    from .integrations.outbox import enqueue
    done = 0
    with db.transaction() as conn:
        classes = conn.execute(text("""
            SELECT s.id, s.public_id, s.metro_id, s.starts_at, s.ends_at, s.time_zone, s.cancel_reason,
                   cf.name AS course_name, si.name AS site_name, si.id AS site_id
              FROM sessions s JOIN course_families cf ON cf.id = s.course_family_id JOIN sites si ON si.id = s.site_id
             WHERE s.status = 'cancelled' AND s.cancel_notified_at IS NULL AND s.starts_at > now()
               AND s.cancelled_at > now() - interval '2 days'
             ORDER BY s.cancelled_at LIMIT :n FOR NO KEY UPDATE OF s SKIP LOCKED
        """), {"n": limit}).mappings().all()
        for c in classes:
            seats = conn.execute(text("""
                UPDATE registrations SET status = 'displaced'
                 WHERE session_id = :s AND status IN ('confirmed', 'awaiting_payment') RETURNING id
            """), {"s": c["id"]}).scalars().all()
            for rid in seats:
                enqueue(conn, "ghl", "class_cancelled_notice", key=f"ghl-cancelled-{c['id']}-{rid}",
                        entity_type="registration", entity_id=rid, payload={"registration_id": rid})
            released = conn.execute(text("""
                SELECT id FROM assignments WHERE session_id = :s AND status = 'removed'
                   AND release_reason = 'class_cancelled'
            """), {"s": c["id"]}).scalars().all()
            for aid in released:
                enqueue(conn, "ghl", "instructor_class_notice", key=f"ghl-instr-cancelled-{aid}",
                        entity_type="assignment", entity_id=aid, payload={"assignment_id": aid, "kind": "cancelled"})
            conn.execute(text("UPDATE sessions SET cancel_notified_at = now() WHERE id = :s"), {"s": c["id"]})
            done += 1
    return done


# --- Class changes ----------------------------------------------------------------------------------------------

def _session(conn: Connection, public_id: str) -> dict | None:
    return conn.execute(text("""
        SELECT s.id, s.public_id, s.metro_id, s.status, s.starts_at, s.course_family_id, s.delivery_mode
          FROM sessions s WHERE s.public_id = CAST(:p AS uuid)"""), {"p": public_id}).mappings().first()


def replace(from_public_id: str, to_public_id: str, what_changed: str, note: str = "") -> dict:
    """Staff (class.change in both cities): the class `from` is replaced by `to`. Every live seat in `from` is asked
    to accept the new class. Returns {change_id, seats}."""
    user = auth.current_user()
    if what_changed not in WHAT:
        raise ChangeError("what_changed is date, time, location or several.")
    from .integrations.outbox import enqueue
    with db.transaction() as conn:
        a, b = _session(conn, from_public_id), _session(conn, to_public_id)
        if a is None or b is None:
            raise ChangeError("Both classes must exist (class ids from /classes).")
        if not (user.can("class.change", a["metro_id"]) and user.can("class.change", b["metro_id"])):
            raise ChangeError("You can't change classes in this city.")
        if a["id"] == b["id"]:
            raise ChangeError("Pick a different class to replace it with.")
        if (a["course_family_id"], a["delivery_mode"]) != (b["course_family_id"], b["delivery_mode"]):
            raise ChangeError("The new class must be the same course (and the same kind: classroom or blended).")
        if b["status"] != "scheduled":
            raise ChangeError("The new class isn't on.")
        missing = conn.execute(text("""
            SELECT DISTINCT p.short_name FROM registrations r JOIN products p ON p.id = r.product_id
             WHERE r.session_id = :a AND r.status IN ('confirmed', 'awaiting_payment', 'displaced')
               AND NOT EXISTS (SELECT 1 FROM session_products sp WHERE sp.session_id = :b AND sp.product_id = r.product_id)
        """), {"a": a["id"], "b": b["id"]}).scalars().all()
        if missing:
            raise ChangeError("The new class doesn't offer " + ", ".join(missing) + "; add it in Airtable first.")
        change_id = conn.execute(text("""
            INSERT INTO class_changes (from_session_id, to_session_id, what_changed, note, created_by_user_id)
            VALUES (:a, :b, :w, :n, :u)
            ON CONFLICT (from_session_id, to_session_id) DO UPDATE SET note = EXCLUDED.note
            RETURNING id
        """), {"a": a["id"], "b": b["id"], "w": what_changed, "n": (note or "").strip()[:1000] or None,
               "u": user.id}).scalar_one()
        seats = conn.execute(text("""
            INSERT INTO class_change_seats (class_change_id, registration_id)
            SELECT :c, r.id FROM registrations r
             WHERE r.session_id = :a AND r.status IN ('confirmed', 'awaiting_payment', 'displaced')
            ON CONFLICT (class_change_id, registration_id) DO NOTHING
            RETURNING registration_id
        """), {"c": change_id, "a": a["id"]}).scalars().all()
        for rid in seats:
            enqueue(conn, "ghl", "class_change_notice", key=f"ghl-change-{change_id}-{rid}", entity_type="registration",
                    entity_id=rid, payload={"registration_id": rid, "change_id": change_id})
        for aid in conn.execute(text("""SELECT id FROM assignments WHERE session_id = :a AND status = 'assigned'
                                         AND role IN ('lead', 'co')"""), {"a": a["id"]}).scalars():
            enqueue(conn, "ghl", "instructor_class_notice", key=f"ghl-instr-change-{change_id}-{aid}",
                    entity_type="assignment", entity_id=aid,
                    payload={"assignment_id": aid, "kind": "changed", "change_id": change_id})
        audit.record(conn, "class.replace", "session", a["id"],
                     after={"to_session_id": b["id"], "what": what_changed, "seats": len(seats)})
    return {"change_id": change_id, "seats": len(seats)}


def new_link(conn: Connection, change_id: int, registration_id: int) -> str:
    """A fresh Accept link for one student (made when GHL is told; only the hash is kept)."""
    from .invites import base_url
    raw = secrets.token_urlsafe(32)
    conn.execute(text("""UPDATE action_tokens SET expires_at = now()
                          WHERE purpose = 'class_change' AND registration_id = :r AND used_at IS NULL
                            AND expires_at > now()"""), {"r": registration_id})
    conn.execute(text("""INSERT INTO action_tokens (purpose, token_hash, registration_id, expires_at)
                         VALUES ('class_change', :h, :r, now() + make_interval(days => :d))"""),
                 {"h": _hash(raw), "r": registration_id, "d": LINK_DAYS})
    return f"{base_url()}/change/{raw}"


_LOOKUP = """
    SELECT t.id AS token_id, cs.id AS answer_id, cs.status AS answer, cc.id AS change_id, cc.what_changed,
           r.id AS registration_id, r.status AS seat_status, r.session_id AS seat_session_id, r.product_id,
           r.attendee_first_name, r.attendee_last_name,
           fs.id AS from_id, fs.starts_at AS from_starts, fs.ends_at AS from_ends, fs.time_zone AS from_tz,
           fsi.name AS from_site, fsi.address_line1 AS from_address, fsi.city AS from_city,
           ts.id AS to_id, ts.public_id AS to_public_id, ts.starts_at AS to_starts, ts.ends_at AS to_ends,
           ts.time_zone AS to_tz, ts.status AS to_status, tsi.name AS to_site, tsi.address_line1 AS to_address,
           tsi.city AS to_city, cf.name AS course_name
      FROM action_tokens t
      JOIN class_change_seats cs ON cs.registration_id = t.registration_id
      JOIN class_changes cc ON cc.id = cs.class_change_id
      JOIN registrations r ON r.id = cs.registration_id
      JOIN sessions fs ON fs.id = cc.from_session_id JOIN sites fsi ON fsi.id = fs.site_id
      JOIN sessions ts ON ts.id = cc.to_session_id JOIN sites tsi ON tsi.id = ts.site_id
      JOIN course_families cf ON cf.id = fs.course_family_id
     WHERE t.token_hash = :h AND t.purpose = 'class_change' AND t.expires_at > now()
     ORDER BY cc.id DESC LIMIT 1"""


def lookup(raw: str) -> dict | None:
    if not raw or len(raw) > 200:
        return None
    return db.fetch_one(_LOOKUP, h=_hash(raw))


def answer(raw: str, accept: bool) -> dict:
    """The student's answer from the Accept link: move to the new class, or keep the original."""
    found = lookup(raw)
    if found is None:
        raise ChangeError("This link has expired. Email info@nationsbestcpr.com and we'll sort it out.")
    if found["answer"] != "waiting":
        raise ChangeError("You've already answered. Email info@nationsbestcpr.com to change it.")
    try:
        with db.transaction() as conn:
            r = conn.execute(text("""SELECT id, session_id, status, product_id FROM registrations WHERE id = :r
                                      FOR NO KEY UPDATE"""), {"r": found["registration_id"]}).mappings().one()
            if not accept:
                conn.execute(text("""UPDATE class_change_seats SET status = 'declined', responded_at = now()
                                      WHERE id = :a"""), {"a": found["answer_id"]})
                conn.execute(text("UPDATE action_tokens SET used_at = now() WHERE id = :t"), {"t": found["token_id"]})
                return {"accepted": False}
            if r["session_id"] != found["from_id"] or r["status"] not in ("confirmed", "awaiting_payment", "displaced"):
                raise ChangeError("This booking has changed since we wrote. Email info@nationsbestcpr.com.")
            if found["to_status"] != "scheduled":
                raise ChangeError("The new class isn't available any more. Email info@nationsbestcpr.com.")
            conn.execute(text("""UPDATE registrations SET session_id = :s,
                                        status = CASE WHEN status = 'displaced' THEN 'confirmed' ELSE status END,
                                        checked_in_at = NULL WHERE id = :r"""),
                         {"s": found["to_id"], "r": r["id"]})
            transfer_id = conn.execute(text("""
                INSERT INTO registration_transfers (registration_id, from_session_id, from_product_id, to_session_id,
                                                    to_product_id, reason, via, policy_rule)
                VALUES (:r, :fs, :p, :ts, :p, 'class_rescheduled', 'customer_link', 'class_change')
                RETURNING id
            """), {"r": r["id"], "fs": found["from_id"], "ts": found["to_id"], "p": r["product_id"]}).scalar_one()
            conn.execute(text("""UPDATE class_change_seats SET status = 'accepted', responded_at = now(),
                                        transfer_id = :t WHERE id = :a"""), {"t": transfer_id, "a": found["answer_id"]})
            conn.execute(text("UPDATE action_tokens SET used_at = now() WHERE id = :t"), {"t": found["token_id"]})
            from .integrations.outbox import enqueue
            enqueue(conn, "ghl", "move_registration", key=f"ghl-move-{transfer_id}", entity_type="registration",
                    entity_id=r["id"], payload={"registration_id": r["id"]})
            conn.execute(text("""
                INSERT INTO audit_log (actor_type, action, entity_type, entity_id, after)
                VALUES ('system', 'booking.class_change_accept', 'registration', :r, CAST(:a AS jsonb))
            """), {"r": r["id"], "a": f'{{"transfer_id": {transfer_id}, "to_session_id": {found["to_id"]}}}'})
    except DBAPIError as exc:
        msg = str(exc.orig)
        if "is full" in msg:
            raise ChangeError("The new class just filled up. Email info@nationsbestcpr.com and we'll find you a seat.") from exc
        if "transfer inside" in msg:
            raise ChangeError("The new class starts within 24 hours, so we can't move you online. Call or email us.") from exc
        raise
    return {"accepted": True, "to_public_id": found["to_public_id"]}


def changes_for(user, class_public_id: str) -> list[dict]:
    """A class's changes (as the old or the new class), each with every student's answer."""
    return db.fetch_all("""
        SELECT cc.public_id AS change_id, cc.what_changed, cc.note, cc.created_at, fs.public_id AS from_class,
               ts.public_id AS to_class, u.display_name AS changed_by,
               (SELECT json_agg(json_build_object('booking_id', r.public_id, 'first_name', r.attendee_first_name,
                                                  'last_name', r.attendee_last_name, 'email', r.attendee_email,
                                                  'answer', cs.status, 'answered_at', cs.responded_at)
                                ORDER BY r.attendee_last_name)
                  FROM class_change_seats cs JOIN registrations r ON r.id = cs.registration_id
                 WHERE cs.class_change_id = cc.id) AS students
          FROM class_changes cc
          JOIN sessions fs ON fs.id = cc.from_session_id JOIN sessions ts ON ts.id = cc.to_session_id
          LEFT JOIN user_accounts u ON u.id = cc.created_by_user_id
         WHERE (fs.public_id = CAST(:p AS uuid) OR ts.public_id = CAST(:p AS uuid))
           AND user_has_permission(:uid, 'class.view', fs.metro_id)
         ORDER BY cc.id DESC
    """, p=class_public_id, uid=user.id)


def low_moves(limit: int = 50) -> int:
    """Tell the team about changed classes whose new class got too few of the old class's students."""
    from . import alerts
    from .filters import class_date
    raised = 0
    with db.transaction() as conn:
        rows = conn.execute(text("""
            SELECT cc.id, cc.to_session_id, ts.public_id AS to_public_id, ts.starts_at, ts.time_zone, ts.metro_id,
                   cf.name AS course_name, si.name AS site_name,
                   GREATEST(coalesce((SELECT (value #>> '{}')::int FROM app_settings
                                       WHERE key = 'class_change_min_students'), 3),
                            coalesce(cf.min_students_to_run, 0)) AS need,
                   count(cs.id) AS asked,
                   count(cs.id) FILTER (WHERE cs.status = 'accepted') AS moved,
                   count(cs.id) FILTER (WHERE cs.status = 'waiting') AS waiting
              FROM class_changes cc
              JOIN sessions ts ON ts.id = cc.to_session_id
              JOIN course_families cf ON cf.id = ts.course_family_id
              JOIN sites si ON si.id = ts.site_id
              JOIN class_change_seats cs ON cs.class_change_id = cc.id
             WHERE ts.status = 'scheduled' AND ts.starts_at > now() AND cc.created_at > now() - interval '60 days'
             GROUP BY cc.id, ts.id, cf.id, si.id
             LIMIT :n
        """), {"n": limit}).mappings().all()
        for r in rows:
            decided = r["waiting"] == 0 or r["starts_at"] < datetime.now(timezone.utc) + timedelta(days=2)
            if not decided or r["moved"] >= r["need"]:
                continue
            made = alerts.raise_alert(
                conn, "class_change_low_moves", f"class_change_low_moves:{r['id']}",
                f"Only {r['moved']} of {r['asked']} moved to the new {r['course_name']} class",
                detail=f"{class_date(r['starts_at'], r['time_zone'])} · {r['site_name']}. It needs {r['need']}. "
                       "Cancel the new class in Airtable and help the students who moved pick another date.",
                metro_id=r["metro_id"], session_id=r["to_session_id"],
                link_path=f"/console/classes/{r['to_public_id']}")
            raised += bool(made)
    return raised


# --- Co-instructor cutoff ---------------------------------------------------------------------------------------

def co_cutoff(limit: int = 50) -> int:
    """Release helper slots co_instructor_cutoff_hours before class where enrollment is below the course minimum."""
    from . import alerts
    from .filters import class_date
    from .integrations.outbox import enqueue
    done = 0
    with db.transaction() as conn:
        hours = conn.execute(text("SELECT value FROM app_settings WHERE key = 'co_instructor_cutoff_hours'")).scalar()
        mins = conn.execute(text("SELECT value FROM app_settings WHERE key = 'co_instructor_min_enrollment'")).scalar() or {}
        rows = conn.execute(text("""
            SELECT s.id, s.public_id, s.metro_id, s.starts_at, s.time_zone, s.capacity, s.one_instructor_max,
                   cf.code AS course_code, cf.name AS course_name, si.name AS site_name,
                   (SELECT count(*) FROM registrations r WHERE r.session_id = s.id
                       AND r.status IN ('pending', 'confirmed', 'awaiting_payment')) AS booked,
                   (SELECT a.id FROM assignments a WHERE a.session_id = s.id AND a.role = 'co'
                       AND a.status = 'assigned' LIMIT 1) AS co_assignment,
                   (SELECT o.id FROM class_offers o WHERE o.session_id = s.id AND o.role = 'co'
                       AND o.status IN ('open', 'chosen') LIMIT 1) AS co_offer
              FROM sessions s JOIN course_families cf ON cf.id = s.course_family_id JOIN sites si ON si.id = s.site_id
             WHERE s.status = 'scheduled' AND s.co_cancelled_at IS NULL AND s.location_type = 'co_instructor'
               AND s.starts_at > now() AND s.starts_at <= now() + make_interval(hours => :h)
             ORDER BY s.starts_at LIMIT :n FOR NO KEY UPDATE OF s SKIP LOCKED
        """), {"h": int(hours) if isinstance(hours, (int, float)) else 36, "n": limit}).mappings().all()
        for s in rows:
            need = mins.get(s["course_code"]) if isinstance(mins, dict) else None
            if not isinstance(need, int) or s["booked"] >= need or not (s["co_assignment"] or s["co_offer"]):
                continue
            if s["co_offer"]:
                conn.execute(text("""UPDATE class_offers SET status = 'cancelled', closed_at = now(),
                                            closed_reason = 'Helper slot released: not enough students at the cutoff.'
                                      WHERE id = :o"""), {"o": s["co_offer"]})
                conn.execute(text("""UPDATE class_offer_requests SET status = 'closed', decided_at = now()
                                      WHERE class_offer_id = :o AND status IN ('pending', 'chosen')"""), {"o": s["co_offer"]})
            if s["co_assignment"]:
                conn.execute(text("""UPDATE assignments SET status = 'released', released_at = now(), released_by = 'ops',
                                            release_reason = 'low_enrollment' WHERE id = :a"""), {"a": s["co_assignment"]})
            new_cap = max(min(s["capacity"], s["one_instructor_max"]), s["booked"])
            conn.execute(text("""UPDATE sessions SET co_cancelled_at = now(), capacity = :c,
                                        capacity_basis = CASE WHEN :c <= one_instructor_max THEN 'one_instructor'
                                                              ELSE capacity_basis END
                                  WHERE id = :s"""), {"c": new_cap, "s": s["id"]})
            for aid in conn.execute(text("""SELECT id FROM assignments WHERE session_id = :s
                                             AND (status = 'assigned' OR id = :co) AND role IN ('lead', 'co')"""),
                                    {"s": s["id"], "co": s["co_assignment"]}).scalars():
                enqueue(conn, "ghl", "instructor_class_notice", key=f"ghl-helper-released-{s['id']}-{aid}",
                        entity_type="assignment", entity_id=aid, payload={"assignment_id": aid, "kind": "helper_released"})
            alerts.raise_alert(
                conn, "co_instructor_released", f"co_instructor_released:{s['id']}",
                f"Co-instructor released: {s['course_name']} at {s['site_name']}",
                detail=f"{class_date(s['starts_at'], s['time_zone'])}. {s['booked']} booked, {need} needed to keep a "
                       f"helper. Seat limit now {new_cap}; both instructors told.",
                metro_id=s["metro_id"], session_id=s["id"])
            done += 1
    return done


def co_status(session_id: int) -> str | None:
    """'secured' (a helper is assigned), 'asking' (a helper request is open), 'cancelled' (released at the cutoff),
    or None."""
    return db.fetch_value("""
        SELECT CASE WHEN EXISTS (SELECT 1 FROM assignments a WHERE a.session_id = s.id AND a.role = 'co'
                                   AND a.status = 'assigned') THEN 'secured'
                    WHEN s.co_cancelled_at IS NOT NULL THEN 'cancelled'
                    WHEN EXISTS (SELECT 1 FROM class_offers o WHERE o.session_id = s.id AND o.role = 'co'
                                   AND o.status IN ('open', 'chosen')) THEN 'asking' END
          FROM sessions s WHERE s.id = :s""", s=session_id)


# --- When the Ops Hub unassigned an instructor (e10) ------------------------------------------------------------

def record_unassign(class_public_id: str, instructor_ref: str, at, reason: str = "") -> dict:
    """The Ops Hub unassigned an instructor at `at` (its own action time): kept on the assignment, so the 24-hour
    notice is judged from then and not from when the Airtable sync noticed. An assignment already removed by the
    sync takes the earlier time. Returns {assignment_id, released_at, notice_hours, notice_24h}."""
    from datetime import datetime, timezone
    user = auth.current_user()
    now = datetime.now(timezone.utc)
    if at is None or at > now + timedelta(minutes=5):
        raise ChangeError("at is the time the instructor was unassigned (ISO 8601 with its offset), not in the future.")
    with db.transaction() as conn:
        s = _session(conn, class_public_id)
        if s is None:
            raise ChangeError("No such class.")
        if not (user.can("teaching.award", s["metro_id"]) or user.can("teaching.helper_assign", s["metro_id"])):
            raise ChangeError("You can't change instructors in this city.")
        a = conn.execute(text("""
            SELECT a.id, a.status, a.role, a.awarded_at, a.released_at FROM assignments a JOIN instructors i ON i.id = a.instructor_id
             WHERE a.session_id = :s AND a.role IN ('lead', 'co')
               AND (CAST(i.public_id AS text) = :ref OR i.airtable_record_id = :ref)
             ORDER BY (a.status = 'assigned') DESC, a.id DESC LIMIT 1 FOR NO KEY UPDATE OF a
        """), {"s": s["id"], "ref": instructor_ref}).mappings().first()
        if a is None:
            raise ChangeError("That instructor isn't on this class.")
        at = max(at, a["awarded_at"])
        conn.execute(text("""
            UPDATE assignments SET unassign_reported_at = :at, unassign_reported_by_user_id = :u,
                   released_at = CASE WHEN status IN ('released', 'removed') THEN LEAST(released_at, :at) ELSE released_at END,
                   release_reason = CASE WHEN status IN ('released', 'removed') THEN coalesce(release_reason, :why)
                                         ELSE release_reason END
             WHERE id = :a
        """), {"at": at, "u": user.id, "a": a["id"], "why": (reason or "").strip()[:300] or "Unassigned in the Ops Hub"})
        audit.record(conn, "assignment.unassign_reported", "assignment", a["id"],
                     after={"at": at.isoformat(), "reason": (reason or "")[:200]})
    hours = round((s["starts_at"] - at).total_seconds() / 3600, 1)
    return {"assignment_id": a["id"], "unassigned_at": at, "still_assigned_until_airtable_sync": a["status"] == "assigned",
            "notice_hours": hours, "notice_24h": hours >= 24}
