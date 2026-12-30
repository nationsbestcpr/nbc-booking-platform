"""The instructor portal's own actions (migration 0012): confirming a class, telling NBC you can't teach one,
asking for an availability change, and students signing the roster on class day.

Airtable keeps who teaches each class and each instructor's availability; the booking app never changes them
by itself. An instructor's "can't teach" notice and availability change are requests the NBC Ops Hub reads
through the API (/api/v1/instructor-requests), applies in Airtable, and closes. An availability change that
would rule out a class the instructor is already assigned to can't be sent until they say, for each such
class, whether they'll still teach it or can't (the database checks this: instructor_requests_rules).
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from . import attendance, audit, auth, db

DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
TIMES = ("Morning", "Afternoon", "Evening")
NOTICE = ("Same week", "1 week", "2+ weeks")
WHY = {"away": "you'll be away that day", "day": "you no longer give that day of the week",
       "time": "you no longer give that time of day"}


class PortalError(ValueError):
    """Why an instructor's action can't be done, worded for them."""


def _db_message(exc: DBAPIError) -> str:
    return str(getattr(exc, "orig", exc)).split("\n")[0]


def my_instructor() -> dict | None:
    user = auth.current_user()
    return db.fetch_one("""
        SELECT i.id, i.first_name, i.full_name, i.status, i.available_days, i.available_times, i.classes_per_month,
               i.notice_needed, i.locations_to_avoid, i.availability_notes, i.availability_updated_on,
               i.travel_radius_miles, i.weekly_hours
          FROM instructors i WHERE i.user_account_id = :u
    """, u=user.id)


def pay_period(class_day: date) -> dict:
    """12/30 meeting: when a class is paid. Pay goes out on the 1st and the 15th for the month before: the 1st pays
    classes from the 1st to the 15th of the month before, the 15th pays the 16th to the end of that month."""
    import calendar
    y, m = (class_day.year + 1, 1) if class_day.month == 12 else (class_day.year, class_day.month + 1)
    if class_day.day <= 15:
        paid, start, end = date(y, m, 1), date(class_day.year, class_day.month, 1), date(class_day.year,
                                                                                          class_day.month, 15)
    else:
        last = calendar.monthrange(class_day.year, class_day.month)[1]
        paid, start, end = date(y, m, 15), date(class_day.year, class_day.month, 16), date(class_day.year,
                                                                                            class_day.month, last)
    return {"paid_on": paid, "start": start, "end": end,
            "label": f"Paid {paid:%b} {paid.day} (for classes {start:%b} {start.day} to {end.day})"}


def confirm_days() -> int:
    v = db.fetch_value("SELECT value FROM app_settings WHERE key = 'confirm_days_before'")
    return int(v) if isinstance(v, (int, float)) else 5


def assignment_for(s: dict) -> dict | None:
    """This instructor's live assignment on the class, with its confirmation and any open notice."""
    return db.fetch_one("""
        SELECT a.id, a.role, a.status, a.confirmed_at, a.instructor_id,
               (SELECT json_build_object('id', r.id, 'reason', r.reason, 'created_at', r.created_at)
                  FROM instructor_requests r WHERE r.assignment_id = a.id AND r.kind = 'cant_teach'
                   AND r.status = 'open' ORDER BY r.id DESC LIMIT 1) AS notice
          FROM assignments a JOIN instructors i ON i.id = a.instructor_id
         WHERE a.session_id = :s AND i.user_account_id = :u AND a.status IN ('assigned', 'completed')
         ORDER BY a.role LIMIT 1
    """, s=s["id"], u=auth.current_user().id)


# --- Confirming a class ----------------------------------------------------------------------

def confirm(s: dict) -> None:
    a = assignment_for(s)
    if not a or a["status"] != "assigned" or s["status"] != "scheduled":
        raise PortalError("You can only confirm a class you're assigned to that is still on.")
    if s["starts_at"] <= datetime.now(s["starts_at"].tzinfo):
        raise PortalError("This class has started.")
    if a["notice"]:
        raise PortalError("You told NBC you can't teach this class. Withdraw that first if you can teach it after all.")
    with db.transaction() as conn:
        conn.execute(text("""UPDATE assignments SET confirmed_at = now(), confirmed_by_user_id = :u
                              WHERE id = :a AND confirmed_at IS NULL"""), {"a": a["id"], "u": auth.current_user().id})
        audit.record(conn, "assignment.confirm", "assignment", a["id"], after={"session_id": s["id"]})


# --- "I can't teach this class" ----------------------------------------------------------------

CANT_TEACH_REASONS = ("Illness or emergency", "Schedule conflict", "Travel or distance", "Personal reasons", "Other")


def cant_teach(s: dict, reason: str) -> int:
    """12/30 meeting: "I can't teach it" takes the instructor off the class at once (their assignment is released by
    them) and tells the team, who find someone else and update Airtable. Until Airtable names someone else, the
    sync doesn't put them back (app/integrations/airtable_instructors.py). They can take it back with
    reinstate() while nobody else has the class."""
    a = assignment_for(s)
    reason = (reason or "").strip()
    if not a or a["status"] != "assigned":
        raise PortalError("You can only do this for a class you're assigned to.")
    if a["notice"]:
        raise PortalError("You've already been unassigned from this class.")
    if len(reason) < 3:
        raise PortalError("Please give a reason.")
    try:
        with db.transaction() as conn:
            rid = conn.execute(text("""
                INSERT INTO instructor_requests (instructor_id, kind, assignment_id, reason, created_by_user_id)
                VALUES (:i, 'cant_teach', :a, :why, :u) RETURNING id
            """), {"i": a["instructor_id"], "a": a["id"], "why": reason[:2000], "u": auth.current_user().id}).scalar_one()
            conn.execute(text("""UPDATE assignments SET status = 'released', released_at = now(), released_by = 'instructor',
                                        release_reason = :why, confirmed_at = NULL, confirmed_by_user_id = NULL
                                  WHERE id = :a"""), {"a": a["id"], "why": "Unassigned themselves: " + reason[:300]})
            audit.record(conn, "instructor_request.cant_teach", "instructor_request", rid,
                         after={"session_id": s["id"], "reason": reason[:200], "unassigned": True})
            _cant_teach_alert(conn, rid)
    except DBAPIError as exc:
        raise PortalError(_db_message(exc)) from None
    return rid


def reinstate(request_id: int) -> dict:
    """Take back "I can't teach it": the instructor is the class's instructor again, if the class is still on and
    nobody else has taken their place. Returns the class's public id."""
    user = auth.current_user()
    try:
        with db.transaction() as conn:
            r = conn.execute(text("""
                SELECT r.id, r.assignment_id, a.session_id, a.role, a.status, a.released_by, s.public_id,
                       s.status AS class_status, s.starts_at
                  FROM instructor_requests r JOIN instructors i ON i.id = r.instructor_id
                  JOIN assignments a ON a.id = r.assignment_id JOIN sessions s ON s.id = a.session_id
                 WHERE r.id = :r AND i.user_account_id = :u AND r.kind = 'cant_teach' AND r.status = 'open'
                 FOR NO KEY UPDATE OF r, a
            """), {"r": request_id, "u": user.id}).mappings().first()
            if r is None:
                raise PortalError("That can't be taken back any more.")
            if r["class_status"] != "scheduled" or r["starts_at"] <= datetime.now(r["starts_at"].tzinfo):
                raise PortalError("The class isn't on any more, so you can't be put back on it.")
            if r["status"] == "released" and r["released_by"] == "instructor":
                if conn.execute(text("""SELECT 1 FROM assignments WHERE session_id = :s AND role = :role
                                          AND status = 'assigned'"""), {"s": r["session_id"], "role": r["role"]}).first():
                    raise PortalError("Another instructor has this class now. Call vendor relations at 434-200-8442.")
                conn.execute(text("""UPDATE assignments SET status = 'assigned', released_at = NULL, released_by = NULL,
                                            release_reason = NULL WHERE id = :a"""), {"a": r["assignment_id"]})
            conn.execute(text("UPDATE instructor_requests SET status = 'withdrawn' WHERE id = :r"), {"r": r["id"]})
            audit.record(conn, "instructor_request.reinstate", "instructor_request", r["id"],
                         after={"session_id": r["session_id"]})
            from . import alerts
            alerts.raise_alert(conn, "instructor_cant_teach", f"instructor_reinstated:{r['id']}",
                               "An instructor took back their unassignment",
                               detail="They're the class's instructor again; nothing to find.",
                               session_id=r["session_id"])
    except DBAPIError as exc:
        raise PortalError(_db_message(exc)) from None
    return {"public_id": str(r["public_id"])}


def _cant_teach_alert(conn, request_id: int) -> None:
    """Vendor relations finds another instructor: a team alert with the class and the reason."""
    from . import alerts
    from .filters import class_date
    r = conn.execute(text("""
        SELECT r.reason, coalesce(i.full_name, i.first_name || ' ' || i.last_name) AS who, s.id AS session_id,
               s.metro_id, s.starts_at, s.time_zone, cf.name AS course_name, si.name AS site_name
          FROM instructor_requests r
          JOIN instructors i ON i.id = r.instructor_id
          JOIN assignments a ON a.id = r.assignment_id
          JOIN sessions s ON s.id = a.session_id
          JOIN course_families cf ON cf.id = s.course_family_id
          JOIN sites si ON si.id = s.site_id
         WHERE r.id = :r"""), {"r": request_id}).mappings().first()
    if r is None:
        return
    alerts.raise_alert(conn, "instructor_cant_teach", f"instructor_cant_teach:{request_id}",
                       f"{r['who']} can't teach {r['course_name']}",
                       detail=f"{class_date(r['starts_at'], r['time_zone'])} · {r['site_name']}. Reason: "
                              f"{(r['reason'] or '')[:500]}",
                       metro_id=r["metro_id"], session_id=r["session_id"])
    from datetime import datetime, timezone
    if alerts.after_hours(datetime.now(timezone.utc), r["time_zone"]):
        alerts.raise_alert(conn, "instructor_drop_after_hours", f"instructor_drop_after_hours:{request_id}",
                           f"After hours: {r['who']} dropped {r['course_name']}",
                           detail=f"{class_date(r['starts_at'], r['time_zone'])} · {r['site_name']}. Sent outside "
                                  f"business hours. Reason: {(r['reason'] or '')[:500]}",
                           metro_id=r["metro_id"], session_id=r["session_id"])


def withdraw(request_id: int) -> None:
    """The instructor takes back an open request (they can teach after all, or the change is no longer needed)."""
    with db.transaction() as conn:
        row = conn.execute(text("""
            UPDATE instructor_requests r SET status = 'withdrawn'
              FROM instructors i
             WHERE r.id = :r AND i.id = r.instructor_id AND i.user_account_id = :u AND r.status = 'open'
            RETURNING r.id, r.kind
        """), {"r": request_id, "u": auth.current_user().id}).mappings().first()
        if row is None:
            raise PortalError("That request is no longer open.")
        if row["kind"] == "availability":     # its "can't teach" notices go with it
            conn.execute(text("""UPDATE instructor_requests SET status = 'withdrawn'
                                  WHERE availability_request_id = :r AND status = 'open'"""), {"r": request_id})
        audit.record(conn, "instructor_request.withdraw", "instructor_request", request_id)


def my_requests(instructor_id: int) -> list[dict]:
    return db.fetch_all("""
        SELECT r.id, r.kind, r.status, r.reason, r.details, r.created_at, r.handled_at, r.handled_note,
               r.availability_request_id, s.public_id AS class_id, s.starts_at, s.time_zone, cf.name AS course_name,
               si.name AS site_name
          FROM instructor_requests r
          LEFT JOIN assignments a ON a.id = r.assignment_id
          LEFT JOIN sessions s ON s.id = a.session_id
          LEFT JOIN course_families cf ON cf.id = s.course_family_id
          LEFT JOIN sites si ON si.id = s.site_id
         WHERE r.instructor_id = :i AND (r.status = 'open' OR r.updated_at > now() - interval '30 days')
         ORDER BY (r.status <> 'open'), r.created_at DESC
    """, i=instructor_id)


# --- Availability ------------------------------------------------------------------------------

def hour_choices() -> list[str]:
    """Half-hour steps from 6:00 AM to 10:00 PM, as Airtable's Mon Start .. Sun End hold them ("8:00 AM")."""
    out = []
    for minutes in range(6 * 60, 22 * 60 + 1, 30):
        h, m = divmod(minutes, 60)
        out.append(f"{(h - 1) % 12 + 1}:{m:02d} {'AM' if h < 12 else 'PM'}")
    return out


def _minutes(label: str) -> int:
    t = datetime.strptime(label.strip().upper(), "%I:%M %p")
    return t.hour * 60 + t.minute


def _clean(form: dict) -> dict:
    """12/30 meeting: availability is a start and end time for each day of the week, as in Airtable's instructor
    table (Mon Start .. Sun End), not morning / afternoon / evening; no locations to avoid. The days and times of
    day are worked out from the hours, for the database's check against assigned classes."""
    choices = set(hour_choices())
    weekly, days, times = {}, [], set()
    for d in DAYS:
        start, end = (form.get(f"{d}_start") or "").strip(), (form.get(f"{d}_end") or "").strip()
        if form.get(f"{d}_off") == "yes" or not (start or end):
            weekly[d] = "NOT AVAILABLE"
            continue
        if start not in choices or end not in choices:
            raise PortalError(f"{d}: choose a start and an end time, or tick Not available.")
        a, b = _minutes(start), _minutes(end)
        if b <= a:
            raise PortalError(f"{d}: the end time must be after the start time.")
        weekly[d] = [start, end]
        days.append(d)
        if a < 12 * 60:
            times.add("Morning")
        if a < 17 * 60 and b > 12 * 60:
            times.add("Afternoon")
        if b > 17 * 60:
            times.add("Evening")
    if not days:
        raise PortalError("Give at least one day with a start and an end time.")
    per_month = (form.get("classes_per_month") or "").strip()
    if per_month and not re.fullmatch(r"\d{1,2}", per_month):
        raise PortalError("Classes per month is a number, like 4.")
    notice = form.get("notice_needed") or ""
    if notice and notice not in NOTICE:
        raise PortalError("Choose how much notice you need.")
    away_from, away_to = form.get("away_from") or "", form.get("away_to") or ""
    try:
        f = date.fromisoformat(away_from) if away_from else None
        t = date.fromisoformat(away_to) if away_to else None
    except ValueError:
        raise PortalError("Enter the dates you're away as dates.") from None
    if t and not f:
        raise PortalError("Enter the first day you're away.")
    if f and t and t < f:
        raise PortalError("The last day away is before the first.")
    return {"weekly_hours": weekly, "available_days": days, "available_times": [x for x in TIMES if x in times],
            "classes_per_month": int(per_month) if per_month else None, "notice_needed": notice or None,
            "away_from": f.isoformat() if f else None, "away_to": (t or f).isoformat() if f else None,
            "note": (form.get("note") or "").strip()[:2000] or None}


def conflicts(instructor_id: int, change: dict) -> list[dict]:
    """The assigned upcoming classes this change would rule out (the database's own rule)."""
    rows = db.fetch_all("""
        SELECT c.assignment_id, c.why, s.public_id, s.starts_at, s.ends_at, s.time_zone, cf.name AS course_name,
               si.name AS site_name, a.role
          FROM instructor_availability_conflicts(:i, CAST(:d AS text[]), CAST(:t AS text[]),
                                                 CAST(:f AS date), CAST(:to AS date)) c
          JOIN sessions s ON s.id = c.session_id
          JOIN assignments a ON a.id = c.assignment_id
          JOIN course_families cf ON cf.id = s.course_family_id
          JOIN sites si ON si.id = s.site_id
         ORDER BY s.starts_at
    """, i=instructor_id, d=change["available_days"], t=change["available_times"], f=change["away_from"],
                       to=change["away_to"])
    for r in rows:
        r["why_text"] = WHY.get(r["why"], r["why"])
    return rows


def request_availability(instructor_id: int, form: dict, decisions: dict[str, str], reasons: dict[str, str]
                         ) -> tuple[int | None, list[dict]]:
    """Send the change. Returns (request id, []) when sent, or (None, clashing classes) when the instructor must
    first say, for each clashing class, whether they'll still teach it."""
    change = _clean(form)
    clashing = conflicts(instructor_id, change)
    pending = [c for c in clashing if decisions.get(str(c["assignment_id"])) not in ("keep", "cant_teach")]
    if pending:
        return None, clashing
    for c in clashing:
        key = str(c["assignment_id"])
        if decisions[key] == "cant_teach" and len((reasons.get(key) or "").strip()) < 3:
            raise PortalError(f"Say why you can't teach {c['course_name']} at {c['site_name']}, in a few words.")
    details = {**change, "classes": {str(c["assignment_id"]): decisions[str(c["assignment_id"])] for c in clashing}}
    user = auth.current_user()
    try:
        with db.transaction() as conn:
            rid = conn.execute(text("""
                INSERT INTO instructor_requests (instructor_id, kind, details, created_by_user_id)
                VALUES (:i, 'availability', CAST(:d AS jsonb), :u) RETURNING id
            """), {"i": instructor_id, "d": json.dumps(details), "u": user.id}).scalar_one()
            for c in clashing:
                key = str(c["assignment_id"])
                if decisions[key] != "cant_teach":
                    continue
                if conn.execute(text("""SELECT 1 FROM instructor_requests WHERE assignment_id = :a
                                          AND kind = 'cant_teach' AND status = 'open'"""), {"a": c["assignment_id"]}).first():
                    continue
                notice = conn.execute(text("""
                    INSERT INTO instructor_requests (instructor_id, kind, assignment_id, availability_request_id,
                                                     reason, created_by_user_id)
                    VALUES (:i, 'cant_teach', :a, :r, :why, :u) RETURNING id
                """), {"i": instructor_id, "a": c["assignment_id"], "r": rid, "why": reasons[key].strip()[:2000],
                       "u": user.id}).scalar_one()
                _cant_teach_alert(conn, notice)
                conn.execute(text("UPDATE assignments SET confirmed_at = NULL, confirmed_by_user_id = NULL WHERE id = :a"),
                             {"a": c["assignment_id"]})
            audit.record(conn, "instructor_request.availability", "instructor_request", rid,
                         after={"clashing_classes": len(clashing),
                                "cant_teach": sum(1 for c in clashing if decisions[str(c["assignment_id"])] == "cant_teach")})
    except DBAPIError as exc:
        raise PortalError(_db_message(exc)) from None
    return rid, []


# --- Students sign the roster ---------------------------------------------------------------------

PATH = re.compile(r"^M[0-9MLml .,-]+$")


def signatures(session_id: int) -> dict[int, dict]:
    return {r["registration_id"]: r for r in db.fetch_all("""
        SELECT registration_id, signed_name, signature_path, signed_at FROM roster_signatures WHERE session_id = :s
    """, s=session_id)}


def sign(s: dict, registration_public_id: str, signed_name: str, path: str, ip: str | None, agent: str | None) -> None:
    """A student signs the roster on the instructor's device. Signing also checks them in."""
    can = attendance.access(s)
    if not can["class_day"]:
        raise PortalError("Students sign the roster on class day.")
    if not can["can_mark"]:
        raise PortalError("The roster is closed for this class.")
    signed_name = " ".join((signed_name or "").split())
    if len(signed_name) < 2:
        raise PortalError("Type your full name.")
    path = (path or "").strip()
    if not PATH.match(path) or len(path) > 100_000 or path.count("L") + path.count("l") < 3:
        raise PortalError("Sign in the box with your finger or a stylus.")
    by_assignment = can["assignment"]["id"] if (can["assignment"] and not can["office"]) else None
    with db.transaction() as conn:
        reg = conn.execute(text("""
            SELECT id, status, checked_in_at FROM registrations WHERE public_id = CAST(:p AS uuid) AND session_id = :s
        """), {"p": registration_public_id, "s": s["id"]}).mappings().first()
        if reg is None:
            raise PortalError("That student isn't in this class.")
        try:
            attendance.late_rule(conn, s, reg["id"], "checked_in")       # 0034: Red Cross rule on late arrivals
        except attendance.AttendanceError as exc:
            raise PortalError(str(exc)) from exc
        try:
            with conn.begin_nested():
                conn.execute(text("""
                    INSERT INTO roster_signatures (registration_id, session_id, signed_name, signature_path,
                                                   collected_by_assignment_id, collected_by_user_id, ip, user_agent)
                    VALUES (:r, :s, :n, :p, :a, :u, CAST(:ip AS inet), :ua)
                    ON CONFLICT (registration_id) DO UPDATE SET signed_name = EXCLUDED.signed_name,
                           signature_path = EXCLUDED.signature_path, signed_at = now(),
                           collected_by_assignment_id = EXCLUDED.collected_by_assignment_id,
                           collected_by_user_id = EXCLUDED.collected_by_user_id, ip = EXCLUDED.ip,
                           user_agent = EXCLUDED.user_agent
                """), {"r": reg["id"], "s": s["id"], "n": signed_name[:200], "p": path, "a": by_assignment,
                       "u": None if by_assignment else auth.current_user().id, "ip": ip, "ua": (agent or "")[:300]})
        except DBAPIError as exc:
            raise PortalError(_db_message(exc)) from None
        if reg["checked_in_at"] is None:
            conn.execute(text("""
                INSERT INTO attendance_marks (registration_id, mark, marked_by_assignment_id, marked_by_user_id)
                VALUES (:r, 'checked_in', :a, :u)
            """), {"r": reg["id"], "a": by_assignment, "u": None if by_assignment else auth.current_user().id})
            conn.execute(text("UPDATE registrations SET checked_in_at = now() WHERE id = :r"), {"r": reg["id"]})
        audit.record(conn, "roster.sign", "registration", reg["id"], after={"session_id": s["id"]})


def today_in(tz: str) -> date:
    return datetime.now(ZoneInfo(tz)).date()
