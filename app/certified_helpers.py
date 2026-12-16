"""Certified helpers on Instructor Training classes (migration 0021).

The Red Cross needs certified helpers (Adult CPR/AED or higher) on an Instructor Training class with fewer than
3 candidates. Vendor Relations finds them on the Ops Hub's Certified Helpers desk; the hub records them here through
/api/v1. A certified helper is an assignment with role 'certified_helper', beside the lead and the helper instructor.

The database decides who may be one (trg_certified_helper_rules): an Instructor Training class that hasn't started, a
certification from the certified_helper_cert_types setting current on the class date, no other class at that time
(assignments_no_instructor_clash, so never the class's own Instructor Trainer), no time off, at most
certified_helper_max on the class, and the teaching.helper_assign permission in the class's city. The pay
(certified_helper_pay_cents) is kept on the assignment; the pay record is made when the class is finished, like the
instructors'. A certified helper sees the class in the portal but not the class list, and can't take attendance.
"""

from __future__ import annotations

import re

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from . import audit, auth, db

ROLE = "certified_helper"
_UUID = re.compile(r"[0-9a-fA-F-]{36}")
_REC = re.compile(r"rec[A-Za-z0-9]{14}")


class HelperError(ValueError):
    """Why a certified helper can't be added or removed, worded for the person doing it."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _db_message(exc: DBAPIError) -> str:
    return str(getattr(exc, "orig", exc)).split("\n")[0]


def _class(conn, class_public_id: str) -> dict:
    if not _UUID.fullmatch(class_public_id or ""):
        raise HelperError("No such class.", 404)
    s = conn.execute(text("""SELECT s.id, s.public_id, s.metro_id, cf.code AS course_code FROM sessions s
                               JOIN course_families cf ON cf.id = s.course_family_id
                              WHERE s.public_id = CAST(:p AS uuid) FOR NO KEY UPDATE OF s"""),
                     {"p": class_public_id}).mappings().first()
    if not s or not auth.current_user().can("teaching.coverage_view", s["metro_id"]):
        raise HelperError("No such class.", 404)
    return dict(s)


def listing(class_public_id: str) -> list[dict]:
    """The certified helpers on a class (current and past)."""
    with db.transaction() as conn:
        s = _class(conn, class_public_id)
        return [dict(r) for r in conn.execute(text("""
            SELECT a.id AS assignment_id, i.public_id AS instructor_id, i.airtable_record_id,
                   coalesce(i.full_name, i.first_name || ' ' || i.last_name) AS name, i.email, a.status,
                   a.rate_cents, a.awarded_at, a.confirmed_at, a.released_at, a.release_reason
              FROM assignments a JOIN instructors i ON i.id = a.instructor_id
             WHERE a.session_id = :s AND a.role = :role ORDER BY a.awarded_at
        """), {"s": s["id"], "role": ROLE}).mappings().all()]


def add(class_public_id: str, *, instructor_id: str | None = None, airtable_record_id: str | None = None,
        note: str = "") -> dict:
    """Make someone a certified helper on a class. The database refuses anyone who doesn't qualify."""
    user = auth.current_user()
    if instructor_id and _UUID.fullmatch(instructor_id):
        where, ref = "public_id = CAST(:ref AS uuid)", instructor_id
    elif airtable_record_id and _REC.fullmatch(airtable_record_id):
        where, ref = "airtable_record_id = :ref", airtable_record_id
    else:
        raise HelperError("Send instructor_id (from /instructors) or airtable_record_id (rec…).")
    who: dict = {"name": "This person"}
    try:
        with db.transaction() as conn:
            s = _class(conn, class_public_id)
            if not user.can("teaching.helper_assign", s["metro_id"]):
                raise HelperError("You can't add certified helpers to classes in this city.", 403)
            found = conn.execute(text(f"""SELECT id, public_id, coalesce(full_name, first_name || ' ' || last_name) AS name
                                            FROM instructors WHERE {where}"""), {"ref": ref}).mappings().first()
            if not found:
                raise HelperError("There's no instructor record with that id.", 404)
            who = dict(found)
            aid, rate = conn.execute(text("""
                INSERT INTO assignments (session_id, instructor_id, role, source, awarded_by_user_id)
                VALUES (:s, :i, :role, 'console', :u) RETURNING id, rate_cents
            """), {"s": s["id"], "i": who["id"], "role": ROLE, "u": user.id}).one()
            audit.record(conn, "teaching.certified_helper_add", "assignment", aid,
                         after={"class": str(s["public_id"]), "instructor": who["name"], "rate_cents": rate},
                         reason=note.strip()[:500] or None)
    except DBAPIError as exc:
        msg = _db_message(exc)
        if "assignments_no_instructor_clash" in msg:
            msg = (f"{who['name']} already teaches or helps on another class at that time"
                   " (or is already on this one).")
        raise HelperError(msg, 403 if "can't add certified helpers" in msg else 400) from exc
    return {"assignment_id": aid, "instructor": who["name"], "instructor_id": str(who["public_id"]),
            "rate_cents": rate, "message": f"{who['name']} is a certified helper on this class."}


def remove(assignment_id: int, reason: str = "") -> dict:
    """Take a certified helper off a class (the record stays, marked removed)."""
    user = auth.current_user()
    with db.transaction() as conn:
        a = conn.execute(text("""SELECT a.id, a.status, a.role, s.metro_id,
                                        coalesce(i.full_name, i.first_name || ' ' || i.last_name) AS name
                                   FROM assignments a JOIN sessions s ON s.id = a.session_id
                                   JOIN instructors i ON i.id = a.instructor_id
                                  WHERE a.id = :a FOR NO KEY UPDATE OF a"""), {"a": assignment_id}).mappings().first()
        if not a or a["role"] != ROLE or not user.can("teaching.coverage_view", a["metro_id"]):
            raise HelperError("No such certified helper.", 404)
        if not user.can("teaching.helper_assign", a["metro_id"]):
            raise HelperError("You can't remove certified helpers from classes in this city.", 403)
        if a["status"] != "assigned":
            raise HelperError(f"This certified helper is already {a['status']}.")
        why = reason.strip()[:500] or "Removed by NBC staff."
        conn.execute(text("""UPDATE assignments SET status = 'removed', released_at = now(), released_by = 'ops',
                                    release_reason = :why WHERE id = :a"""), {"a": assignment_id, "why": why})
        audit.record(conn, "teaching.certified_helper_remove", "assignment", assignment_id,
                     before={"status": "assigned"}, after={"status": "removed", "instructor": a["name"]}, reason=why)
    return {"assignment_id": assignment_id, "status": "removed", "instructor": a["name"]}
