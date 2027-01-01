"""Class day (launch hub 9 step 9, 9d): the live roster, check-in, Complete / No Show.

Either instructor on the class (lead or helper) can check students in and mark
them Complete or No Show; each mark records who made it (attendance_marks,
append-only). Office staff with 'booking.attendance' can mark any class in
their cities, at any time. Instructors can mark from class day until
'attendance_instructor_days' after it, and not after the class is finished.

A Complete / No Show mark moves the student's GHL opportunity to that stage
(and "Clear" moves it back to Pending). "Finish the class" closes it once
every student has a result, and creates a pay record for each instructor at
their rate (hub 9d: two pay records when a class with a helper is completed).
The roster export is the class list for the Red Cross Learning Center.

Open (hub 9d): which contact details instructors see on the roster
(Jennifer). Until decided, instructors see names, the course bought and the
status, not emails or phones; the Red Cross export has what RCLC needs.
"""

from __future__ import annotations

import csv
import io
import re
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text

from . import audit, auth, db

MARKS = {"checked_in": "Checked in", "complete": "Complete", "no_show": "No show", "cleared": "Cleared"}
MARKABLE = ("confirmed", "awaiting_payment", "completed", "no_show")


class AttendanceError(ValueError):
    """Why a mark can't be made, worded for the person marking."""


def session_by_public_id(public_id: str) -> dict | None:
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", public_id or ""):
        return None
    return db.fetch_one("""
        SELECT s.id, s.public_id, s.metro_id, s.status, s.starts_at, s.ends_at, s.time_zone, s.local_date,
               s.delivery_mode, s.roster_exported_at, s.airtable_lead_instructor, s.airtable_co_instructor,
               s.cancelled_at, s.cancel_reason, s.course_family_id,
               s.roster_verified_at, s.class_over_at, s.finalized_at, s.class_notes, s.finalize_review,
               cf.name AS course_name, cf.code AS course_code, si.name AS site_name, si.address_line1,
               si.city AS site_city, si.state_code AS site_state, m.name AS city_name, m.slug AS city_slug,
               av.sold_seats, av.seat_limit, av.seats_left, av.waitlist_count, av.held_seats
          FROM sessions s
          JOIN course_families cf ON cf.id = s.course_family_id
          JOIN sites si ON si.id = s.site_id
          JOIN metros m ON m.id = s.metro_id
          JOIN session_availability av ON av.session_id = s.id
         WHERE s.public_id = CAST(:p AS uuid)
    """, p=public_id)


def access(s: dict) -> dict:
    """What this person may do on this class's roster."""
    user = auth.current_user()
    office = user.can("booking.attendance", s["metro_id"])
    assignment = db.fetch_one("""
        SELECT a.id, a.role FROM assignments a JOIN instructors i ON i.id = a.instructor_id
         WHERE a.session_id = :s AND i.user_account_id = :u AND a.status IN ('assigned', 'completed')
         ORDER BY a.role LIMIT 1
    """, s=s["id"], u=user.id) if user.has_permission("own.attendance") else None
    today = datetime.now(ZoneInfo(s["time_zone"])).date()
    days = db.fetch_value("SELECT value FROM app_settings WHERE key = 'attendance_instructor_days'")
    days = int(days) if isinstance(days, (int, float)) else 7
    class_day = s["local_date"] <= today
    instructor_window = class_day and today <= s["local_date"] + timedelta(days=days) and s["status"] == "scheduled"
    # 0021: a certified helper sees the class but isn't one of its instructors: no class list, attendance or export.
    teaches = assignment is not None and assignment["role"] in ("lead", "co")
    can_mark = s["status"] != "cancelled" and class_day and (office or (teaches and instructor_window))
    return {"office": office, "assignment": assignment, "class_day": class_day, "can_mark": can_mark,
            "teaches": teaches or office, "can_finish": can_mark and s["status"] == "scheduled",
            # 12/30 meeting: the Red Cross CSV is for super admins (bulk certificate upload), not instructors, who
            # might print it and use it as a roster.
            "can_export": user.can("class.roster_export", s["metro_id"]),
            "contacts": user.can("student.view", s["metro_id"]), "opens_on": s["local_date"]}


def roster(session_id: int) -> list[dict]:
    return db.fetch_all("""
        SELECT r.id, r.public_id, r.status, r.attendee_first_name, r.attendee_last_name, r.attendee_email,
               r.attendee_phone_e164, r.checked_in_at, r.completed_at, p.short_name AS product_name,
               o.channel, o.status AS order_status,
               -- 0044: the roster note, and whether it still holds the certificate.
               r.roster_note, r.roster_note_detail, r.roster_note_at, r.roster_note_resolved_at,
               (r.roster_note IS NOT NULL AND r.roster_note_resolved_at IS NULL) AS held,
               (SELECT display_name FROM user_accounts WHERE id = r.roster_note_by_user_id) AS roster_note_by,
               (SELECT display_name FROM user_accounts WHERE id = r.roster_note_resolved_by_user_id) AS roster_note_resolved_by,
               -- Under 18 on the class date: from the birth month and year on the student's account (0043), or an
               -- older seat's full birth date (0026). Born in the class's month 18 years before counts as 18.
               coalesce((SELECT (EXTRACT(YEAR FROM cd.d) * 12 + EXTRACT(MONTH FROM cd.d))
                                 - (ua.birth_year * 12 + ua.birth_month) < 216
                           FROM user_accounts ua,
                                (SELECT (s.starts_at AT TIME ZONE s.time_zone)::date AS d FROM sessions s
                                  WHERE s.id = r.session_id) cd
                          WHERE ua.email = r.attendee_email AND ua.birth_year IS NOT NULL),
                        r.attendee_birth_date > ((SELECT (s.starts_at AT TIME ZONE s.time_zone)::date FROM sessions s
                                                   WHERE s.id = r.session_id) - interval '18 years'),
                        false) AS under_18,
               (SELECT json_build_object('mark', am.mark, 'at', am.marked_at,
                                         'by', COALESCE(ua.display_name, iu.display_name))
                  FROM attendance_marks am
                  LEFT JOIN user_accounts ua ON ua.id = am.marked_by_user_id
                  LEFT JOIN assignments aa ON aa.id = am.marked_by_assignment_id
                  LEFT JOIN instructors ii ON ii.id = aa.instructor_id
                  LEFT JOIN user_accounts iu ON iu.id = ii.user_account_id
                 WHERE am.registration_id = r.id ORDER BY am.marked_at DESC, am.id DESC LIMIT 1) AS last_mark
          FROM registrations r JOIN products p ON p.id = r.product_id JOIN orders o ON o.id = r.order_id
         WHERE r.session_id = :s AND r.status IN ('confirmed', 'awaiting_payment', 'completed', 'no_show', 'displaced')
         ORDER BY lower(r.attendee_last_name), lower(r.attendee_first_name), r.id
    """, s=session_id)


def mark(s: dict, registration_public_id: str, what: str) -> dict:
    """Record one mark. Returns the student's new status."""
    if what not in MARKS:
        raise AttendanceError("Choose Check in, Complete, No show or Clear.")
    can = access(s)
    if not can["can_mark"]:
        if not can["class_day"]:
            raise AttendanceError("Attendance opens on class day.")
        raise AttendanceError("You can't mark attendance for this class.")
    user = auth.current_user()
    with db.transaction() as conn:
        r = conn.execute(text("""
            SELECT r.id, r.status, o.status AS order_status FROM registrations r JOIN orders o ON o.id = r.order_id
             WHERE r.public_id = CAST(:p AS uuid) AND r.session_id = :s FOR NO KEY UPDATE OF r
        """), {"p": registration_public_id, "s": s["id"]}).mappings().first()
        if r is None:
            raise AttendanceError("That student isn't in this class.")
        if r["status"] not in MARKABLE:
            raise AttendanceError("This seat isn't booked, so it can't be marked.")
        late_rule(conn, s, r["id"], what)
        by_assignment = can["assignment"]["id"] if (can["assignment"] and not can["office"]) else None
        conn.execute(text("""
            INSERT INTO attendance_marks (registration_id, mark, marked_by_assignment_id, marked_by_user_id)
            VALUES (:r, :m, :a, :u)
        """), {"r": r["id"], "m": what, "a": by_assignment, "u": None if by_assignment else user.id})
        booked = "awaiting_payment" if r["order_status"] == "awaiting_payment" else "confirmed"
        new = {"checked_in": r["status"], "complete": "completed", "no_show": "no_show", "cleared": booked}[what]
        conn.execute(text("""
            UPDATE registrations SET status = :st,
                   checked_in_at = CASE WHEN :m = 'checked_in' THEN COALESCE(checked_in_at, now())
                                        WHEN :m = 'cleared' THEN NULL ELSE checked_in_at END,
                   completed_at = CASE WHEN :st = 'completed' THEN now() ELSE NULL END,
                   confirmed_at = CASE WHEN :st IN ('completed', 'no_show') THEN COALESCE(confirmed_at, now())
                                       ELSE confirmed_at END
             WHERE id = :r
        """), {"st": new, "m": what, "r": r["id"]})
        if new != r["status"]:
            from .integrations.outbox import enqueue
            enqueue(conn, "ghl", "sync_registration", key=f"ghl-registration-{r['id']}-{what}-{uuid.uuid4().hex[:8]}",
                    entity_type="registration", entity_id=r["id"], payload={"registration_id": r["id"]})
        audit.record(conn, f"attendance.{what}", "registration", r["id"], before={"status": r["status"]},
                     after={"status": new})
    return {"status": new}


# --- The class-day checklist and "Finalize the Class" (0034, build checklist item 8) -----------------------------

REVIEW = {"delivered": "The class was delivered according to American Red Cross guidelines",
          "roster": "All student signatures verified",
          "graded": "Every student is graded"}


def lock_minutes(s: dict) -> int:
    v = db.fetch_value("SELECT value FROM app_settings WHERE key = 'roster_lock_minutes'") or {}
    try:
        return int((v if isinstance(v, dict) else {}).get(s["delivery_mode"], 15))
    except (TypeError, ValueError):
        return 15


def late_rule(conn, s: dict, registration_id: int, what: str) -> None:
    """After the roster is verified, a student who hadn't checked in can only be a No show (Red Cross rule)."""
    verified = conn.execute(text("SELECT roster_verified_at FROM sessions WHERE id = :s"), {"s": s["id"]}).scalar()
    if verified is None or what in ("no_show", "cleared"):
        return
    came = conn.execute(text("""SELECT checked_in_at IS NOT NULL OR EXISTS (SELECT 1 FROM roster_signatures rs
                                   WHERE rs.registration_id = r.id) FROM registrations r WHERE r.id = :r"""),
                        {"r": registration_id}).scalar()
    if not came:
        raise AttendanceError("The roster was verified, so a student who arrives after that can't join the class "
                              "(Red Cross rule on late arrivals). Mark them No show; NBC will help them rebook.")


def checklist(s: dict, students: list[dict]) -> dict:
    """Where the class is in the class-day checklist."""
    now = datetime.now(ZoneInfo(s["time_zone"]))
    booked = [r for r in students if r["status"] in ("confirmed", "awaiting_payment", "completed", "no_show")]
    present = [r for r in booked if r["status"] != "no_show"]
    signs = s["delivery_mode"] != "virtual"
    signed = sum(1 for r in present if r.get("signed"))
    graded = sum(1 for r in booked if r["status"] in ("completed", "no_show"))
    unsigned_complete = [r for r in booked if r["status"] == "completed" and signs and not r.get("signed")]
    opens = s["starts_at"].astimezone(now.tzinfo) + timedelta(minutes=lock_minutes(s))
    steps_done = bool(s["roster_verified_at"]) and bool(s["class_over_at"]) and graded == len(booked) \
        and not unsigned_complete
    return {"signs": signs, "signed": signed, "present": len(present), "booked": len(booked), "graded": graded,
            "checked_in": sum(1 for r in booked if r["checked_in_at"]),
            "complete": sum(1 for r in booked if r["status"] == "completed"),
            "no_show": sum(1 for r in booked if r["status"] == "no_show"),
            "unsigned_complete": unsigned_complete, "verify_opens_at": opens, "can_verify": now >= opens,
            "verified_at": s["roster_verified_at"], "over_at": s["class_over_at"], "ready": steps_done,
            "finalized_at": s["finalized_at"], "review": REVIEW, "lock_minutes": lock_minutes(s)}


def _class_day_step(s: dict, column: str, action: str, *, guard=None) -> None:
    can = access(s)
    if not can["can_finish"]:
        raise AttendanceError("You can't change this class's checklist now.")
    if guard:
        guard()
    with db.transaction() as conn:
        done = conn.execute(text(f"UPDATE sessions SET {column} = coalesce({column}, now()) WHERE id = :s "
                                 f"RETURNING {column}"), {"s": s["id"]}).scalar()
        audit.record(conn, action, "session", s["id"], after={column: done.isoformat() if done else None})


def verify_roster(s: dict) -> None:
    """Step 2: the roster is complete and verified (from the start + the late-arrival minutes)."""
    def guard():
        opens = s["starts_at"] + timedelta(minutes=lock_minutes(s))
        if datetime.now(opens.tzinfo) < opens:
            raise AttendanceError(f"You can verify the roster from {lock_minutes(s)} minutes after the start.")
    _class_day_step(s, "roster_verified_at", "class.roster_verified", guard=guard)


def class_over(s: dict) -> None:
    """Step 3: the class is over."""
    def guard():
        if not s["roster_verified_at"]:
            raise AttendanceError("Verify the roster first.")
    _class_day_step(s, "class_over_at", "class.over", guard=guard)


def finalize(s: dict, notes: str, review: dict) -> dict:
    """Step 7: Finalize the Class. Records the time and who did it, the notes and the review, closes the class and
    makes the pay records (as finishing did). The database refuses it with a grade, signature or review missing."""
    can = access(s)
    if not can["can_finish"]:
        raise AttendanceError("You can't finalize this class.")
    if not all(review.get(k) for k in REVIEW):
        raise AttendanceError("Tick all three review boxes to finalize.")
    user = auth.current_user()
    try:
        with db.transaction() as conn:
            conn.execute(text("""
                UPDATE sessions SET class_notes = nullif(:n, ''), finalize_review = CAST(:r AS jsonb),
                       finalized_at = now(), finalized_by_user_id = :u
                 WHERE id = :s AND finalized_at IS NULL
            """), {"s": s["id"], "n": (notes or "").strip()[:2000], "u": user.id,
                   "r": __import__("json").dumps({k: True for k in REVIEW})})
            done = _close(conn, s)
            audit.record(conn, "class.finalize", "session", s["id"],
                         after={**done, "notes": bool((notes or "").strip())})
    except Exception as exc:                                    # noqa: BLE001 - the database's reason, plainly
        detail = str(getattr(exc, "orig", exc)).splitlines()[0]
        if "can't be finalized" in detail:
            raise AttendanceError("Not yet: " + detail.split("finalized: ", 1)[-1] + ".") from exc
        raise
    return done


def finish(s: dict) -> dict:
    """Close the class once every student has a result; one pay record per instructor at their rate."""
    can = access(s)
    if not can["can_finish"]:
        raise AttendanceError("You can't finish this class.")
    with db.transaction() as conn:
        done = _close(conn, s)
        audit.record(conn, "class.finish", "session", s["id"], after=done)
    return done


def _close(conn, s: dict) -> dict:
    """Close the class once every student has a result; one pay record per instructor at their rate."""
    conn.execute(text("SELECT 1 FROM sessions WHERE id = :s FOR NO KEY UPDATE"), {"s": s["id"]})
    left = conn.execute(text("""
        SELECT count(*) FROM registrations WHERE session_id = :s AND status IN ('confirmed', 'awaiting_payment')
    """), {"s": s["id"]}).scalar()
    if left:
        raise AttendanceError(f"{left} student{'s' if left != 1 else ''} still need{'' if left != 1 else 's'} "
                              "Complete or No show.")
    conn.execute(text("UPDATE sessions SET status = 'completed' WHERE id = :s"), {"s": s["id"]})
    made, missing = 0, []
    for a in conn.execute(text("""
        UPDATE assignments SET status = 'completed' WHERE session_id = :s AND status = 'assigned'
        RETURNING id, instructor_id, role, rate_cents
    """), {"s": s["id"]}).mappings().all():
        rate = a["rate_cents"]
        if rate is None:
            rate = conn.execute(text("""
                SELECT rate_cents FROM rate_card WHERE course_family_id = :f AND role = :r AND effective @> :d
            """), {"f": s["course_family_id"], "r": a["role"], "d": s["local_date"]}).scalar()
        if rate is None:
            missing.append(a["role"])
            continue
        conn.execute(text("""
            INSERT INTO pay_records (assignment_id, instructor_id, session_id, role, amount_cents)
            VALUES (:a, :i, :s, :r, :amt) ON CONFLICT (assignment_id) DO NOTHING
        """), {"a": a["id"], "i": a["instructor_id"], "s": s["id"], "r": a["role"], "amt": rate})
        made += 1
    return {"pay_records": made, "missing_rates": missing}


def export_csv(s: dict) -> str:
    """The class list for the Red Cross Learning Center: everyone with a result, and what it was. A student with a
    roster note the office hasn't resolved is left out (held for a person to check, 0044); the rest still process."""
    if not access(s)["can_export"]:
        raise AttendanceError("You can't export this class list.")
    rows = db.fetch_all("""
        SELECT r.attendee_first_name, r.attendee_last_name, r.attendee_email, r.attendee_phone_e164, r.status,
               p.name AS product_name
          FROM registrations r JOIN products p ON p.id = r.product_id
         WHERE r.session_id = :s AND r.status IN ('completed', 'no_show', 'confirmed', 'awaiting_payment')
           AND (r.roster_note IS NULL OR r.roster_note_resolved_at IS NOT NULL)
         ORDER BY lower(r.attendee_last_name), lower(r.attendee_first_name)
    """, s=s["id"])
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["First Name", "Last Name", "Email", "Phone", "Course", "Result", "Class Date"])
    result = {"completed": "Successful", "no_show": "No Show", "confirmed": "Not marked",
              "awaiting_payment": "Not marked"}
    for r in rows:
        w.writerow([r["attendee_first_name"], r["attendee_last_name"], r["attendee_email"],
                    r["attendee_phone_e164"] or "", r["product_name"], result[r["status"]],
                    s["local_date"].strftime("%m/%d/%Y")])
    with db.transaction() as conn:
        conn.execute(text("UPDATE sessions SET roster_exported_at = now() WHERE id = :s"), {"s": s["id"]})
        audit.record(conn, "class.roster_export", "session", s["id"], after={"rows": len(rows)})
    return out.getvalue()


# --- Roster notes (12/30 meeting, 0044) ----------------------------------------------------------------------------

def note_options() -> list[str]:
    """The notes an instructor can pick, from Business settings (roster_note_options)."""
    v = db.fetch_value("SELECT value FROM app_settings WHERE key = 'roster_note_options'")
    return [str(x).strip() for x in (v if isinstance(v, list) else []) if str(x).strip()]


def set_note(s: dict, registration_public_id: str, note: str, detail: str = "") -> dict:
    """Pick (or clear) a student's roster note. A note holds the student's certificate until the office resolves
    it, and tells class processing; an empty note clears it (only while it isn't resolved yet)."""
    can = access(s)
    if not (can["can_mark"] or can["office"]):
        raise AttendanceError("You can't add notes to this class's roster.")
    note, detail = (note or "").strip(), (detail or "").strip()[:1000]
    if note and note not in note_options():
        raise AttendanceError("Pick a note from the list.")
    user = auth.current_user()
    with db.transaction() as conn:
        r = conn.execute(text("""
            SELECT r.id, r.attendee_first_name, r.attendee_last_name, r.roster_note, r.roster_note_detail,
                   r.roster_note_resolved_at
              FROM registrations r
             WHERE r.public_id = CAST(:p AS uuid) AND r.session_id = :s FOR NO KEY UPDATE OF r
        """), {"p": registration_public_id, "s": s["id"]}).mappings().first()
        if r is None:
            raise AttendanceError("That student isn't in this class.")
        if not note and r["roster_note_resolved_at"] is not None:
            raise AttendanceError("The office already resolved this note, so it stays on the record.")
        if (note or None) == r["roster_note"] and (detail or None) == r["roster_note_detail"]:
            return {"note": r["roster_note"]}
        conn.execute(text("""
            UPDATE registrations
               SET roster_note = nullif(:n, ''), roster_note_detail = CASE WHEN :n = '' THEN NULL ELSE nullif(:d, '') END,
                   roster_note_at = CASE WHEN :n = '' THEN NULL ELSE now() END,
                   roster_note_by_user_id = CASE WHEN :n = '' THEN NULL ELSE :u END,
                   roster_note_resolved_at = NULL, roster_note_resolved_by_user_id = NULL
             WHERE id = :r
        """), {"n": note, "d": detail, "u": user.id, "r": r["id"]})
        if note:
            from .alerts import raise_alert
            from .filters import class_date
            raise_alert(conn, "roster_note", f"roster_note:{r['id']}:{uuid.uuid4().hex[:8]}",
                        f"Roster note for {r['attendee_first_name']} {r['attendee_last_name']}: {note}",
                        detail=(f"{s.get('course_name') or 'Class'} · {class_date(s['starts_at'], s['time_zone'])}. "
                                + (f"Details: {detail}. " if detail else "")
                                + "The certificate is held until someone checks it and presses Resolve on the class page."),
                        metro_id=s["metro_id"], session_id=s["id"], registration_id=r["id"],
                        link_path=f"/console/classes/{s['public_id']}#roster")
        audit.record(conn, "attendance.roster_note", "registration", r["id"],
                     before={"note": r["roster_note"], "detail": r["roster_note_detail"]},
                     after={"note": note or None, "detail": detail or None})
    return {"note": note or None}


def resolve_note(s: dict, registration_public_id: str) -> None:
    """The office checked a noted student: the certificate is no longer held (the note stays on the record)."""
    user = auth.current_user()
    if not user.can("booking.attendance", s["metro_id"]):
        raise AttendanceError("Only the office can resolve a roster note.")
    with db.transaction() as conn:
        r = conn.execute(text("""
            SELECT id, roster_note, roster_note_resolved_at FROM registrations
             WHERE public_id = CAST(:p AS uuid) AND session_id = :s FOR NO KEY UPDATE
        """), {"p": registration_public_id, "s": s["id"]}).mappings().first()
        if r is None or r["roster_note"] is None:
            raise AttendanceError("That student has no roster note.")
        if r["roster_note_resolved_at"] is not None:
            return
        conn.execute(text("""
            UPDATE registrations SET roster_note_resolved_at = now(), roster_note_resolved_by_user_id = :u WHERE id = :r
        """), {"u": user.id, "r": r["id"]})
        conn.execute(text("""
            UPDATE team_alerts SET handled_at = now(), handled_by_user_id = :u, handled_note = 'Roster note resolved'
             WHERE kind = 'roster_note' AND registration_id = :r AND handled_at IS NULL
        """), {"u": user.id, "r": r["id"]})
        audit.record(conn, "attendance.roster_note_resolved", "registration", r["id"], after={"note": r["roster_note"]})


def unfinished_for_instructor(instructor_id: int) -> list[dict]:
    """12/30 meeting: past classes this instructor leads that aren't finished yet (no pay until they are), oldest
    first. A co-instructor's classes are the lead's to finish."""
    return db.fetch_all("""
        SELECT a.role, s.public_id, s.starts_at, s.ends_at, s.time_zone, s.local_date, cf.name AS course_name,
               si.name AS site_name, m.name AS city_name,
               (SELECT count(*) FROM registrations r WHERE r.session_id = s.id
                   AND r.status IN ('confirmed', 'awaiting_payment')) AS unmarked
          FROM assignments a
          JOIN sessions s ON s.id = a.session_id
          JOIN sites si ON si.id = s.site_id
          JOIN metros m ON m.id = s.metro_id
          JOIN course_families cf ON cf.id = s.course_family_id
         WHERE a.instructor_id = :iid AND a.status = 'assigned' AND a.role = 'lead'
           AND s.status = 'scheduled' AND s.ends_at < now() AND s.starts_at > now() - interval '120 days'
         ORDER BY s.starts_at
    """, iid=instructor_id)


def recent_for_instructor(instructor_id: int) -> list[dict]:
    """This instructor's classes from a week ago onwards, with whether attendance is open."""
    rows = db.fetch_all("""
        SELECT a.role, a.status AS assignment_status, a.confirmed_at,
               (SELECT r.id FROM instructor_requests r WHERE r.assignment_id = a.id AND r.kind = 'cant_teach'
                   AND r.status = 'open' LIMIT 1) AS notice,
               s.public_id, s.starts_at, s.ends_at, s.time_zone, s.local_date, s.status, cf.name AS course_name,
               si.name AS site_name, m.name AS city_name, av.sold_seats, av.seat_limit, av.waitlist_count,
               (SELECT count(*) FROM registrations r WHERE r.session_id = s.id
                   AND r.status IN ('confirmed', 'awaiting_payment')) AS unmarked
          FROM assignments a
          JOIN sessions s ON s.id = a.session_id
          JOIN sites si ON si.id = s.site_id
          JOIN metros m ON m.id = s.metro_id
          JOIN course_families cf ON cf.id = s.course_family_id
          JOIN session_availability av ON av.session_id = s.id
         WHERE a.instructor_id = :iid AND a.status IN ('assigned', 'completed')
           AND s.status <> 'cancelled' AND s.starts_at > now() - interval '8 days'
         ORDER BY s.starts_at
    """, iid=instructor_id)
    for r in rows:
        today = datetime.now(ZoneInfo(r["time_zone"])).date()
        r["today"] = r["local_date"] == today
        r["past"] = r["local_date"] < today
        r["days_away"] = (r["local_date"] - today).days
    return rows
