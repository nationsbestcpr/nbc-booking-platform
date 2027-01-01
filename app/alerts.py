"""Team alerts: what a desk must act on (b-chris-alerts, 0025), who gets each and how (0026, Build checklist e30, e31).

The engine raises each alert once (its dedupe_key) and sends it: on the group's Ops Hub desk (GET /api/v1/alerts),
posted to Microsoft Teams when the kind is urgent (TEAMS_WEBHOOK_URL), and emailed to each member of the group
through GHL (the "NBC Team | Alert" workflow on the nbc-team-alert tag). Which group gets each kind, and whether
it is urgent or emailed, is alert_routes, set from the Ops Hub's settings page (GET/PUT /api/v1/alert-settings).
Staff groups (staff_groups, staff_group_members) are not roles: Class processing is Ella's group inside Customer
service, and Refund approvers decides who approves refunds (app/refunds.py).

    raise_alert(conn, kind, ...)   Raise one, in the same transaction as what caused it. Never raised twice.
    scan()                         The worker's regular pass: late certificates, rosters still open after class.
    after_hours(...)               Whether a moment is outside business hours in a time zone.
    open_counts(user)              Open alerts per desk, for a badge.
    handle(alert_id, note)         Mark one handled (who and when are recorded).
    settings() / save_settings()   The routes and the groups with their members.

Kinds (and the group each goes to by default):
    instructor_unconfirmed       vendor_relations  an assigned instructor hasn't confirmed, unconfirmed_alert_hours out
    instructor_cant_teach        vendor_relations  an instructor said they can't teach an assigned class
    paid_without_seat            customer_service  a payment came in after the seat was gone (refunded automatically)
    certificate_late             class_processing  no certificate link certificate_delay_hours after class
    roster_note                  class_processing  an instructor noted a student on the roster (0044): held until resolved
    waitlist_skipped             customer_service  a waiting-list place was skipped (the 18-month same-course rule)
    roster_missing               class_processing  a class still not finished roster_missing_hours after it ended
    instructor_drop_after_hours  class_processing  an instructor dropped a class outside business hours
    class_cancelled_location     customer_service  a cancelled class: email the location (handled = emailed)
    co_instructor_released       vendor_relations  a co-instructor released at the cutoff (low enrollment)
    class_change_low_moves       customer_service  too few students moved to a time/date change's new class: cancel it
"""

from __future__ import annotations

import re

import os
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.engine import Connection

from . import audit, auth, db

DESKS = {"vendor_relations": "Vendor relations", "customer_service": "Customer service",
         "va_manager": "VA manager", "class_processing": "Class processing"}
KINDS = {
    "instructor_unconfirmed": ("vendor_relations", "Instructor hasn't confirmed"),
    "instructor_cant_teach": ("vendor_relations", "Instructor can't teach"),
    "paid_without_seat": ("customer_service", "Paid, but no seat left"),
    "certificate_late": ("class_processing", "Certificate link missing"),
    "waitlist_skipped": ("customer_service", "Waiting-list place skipped"),
    "roster_missing": ("class_processing", "Roster not closed"),
    "instructor_drop_after_hours": ("class_processing", "Instructor dropped a class after hours"),
    "class_cancelled_location": ("customer_service", "Class cancelled: tell the location"),
    "co_instructor_released": ("vendor_relations", "Co-instructor released"),
    "class_change_low_moves": ("customer_service", "Too few students moved: cancel the new class"),
    "roster_note": ("class_processing", "Roster note: certificate held for a check"),
}


class AlertError(ValueError):
    pass


def engine_sends() -> bool:
    """0032: does the engine itself send staff alerts (Teams, email)? Off: the Ops Hub does; the engine records them."""
    return db.fetch_value("SELECT value FROM app_settings WHERE key = 'engine_staff_alerts'") is True


def _route(conn: Connection, kind: str) -> dict:
    row = conn.execute(text("SELECT group_code, urgent, email FROM alert_routes WHERE kind = :k"),
                       {"k": kind}).mappings().first()
    return dict(row) if row else {"group_code": KINDS[kind][0], "urgent": False, "email": False}


def raise_alert(conn: Connection, kind: str, dedupe_key: str, title: str, *, detail: str | None = None,
                metro_id: int | None = None, session_id: int | None = None, registration_id: int | None = None,
                link_path: str | None = None) -> int | None:
    """Raise an alert and send it (Teams when urgent, email to the group's members); returns its id, or None when it
    was raised before (same dedupe_key)."""
    route = _route(conn, kind)
    desk = route["group_code"] if route["group_code"] in DESKS else KINDS[kind][0]
    alert_id = conn.execute(text("""
        INSERT INTO team_alerts (kind, desk, title, detail, metro_id, session_id, registration_id, link_path,
                                 dedupe_key)
        VALUES (:k, :d, :t, :detail, :m, :s, :r, :link, :key)
        ON CONFLICT (dedupe_key) DO NOTHING
        RETURNING id
    """), {"k": kind, "d": desk, "t": title[:300], "detail": (detail or "")[:2000] or None, "m": metro_id,
           "s": session_id, "r": registration_id, "link": link_path, "key": dedupe_key[:200]}).scalar()
    if alert_id is None:
        return None
    # 0032 (12/29): the Ops Hub sends staff alerts; while engine_staff_alerts is off the engine only records them.
    sends = conn.execute(text("SELECT value FROM app_settings WHERE key = 'engine_staff_alerts'")).scalar()
    if sends is not True:
        return alert_id
    from .integrations.outbox import enqueue
    if route["urgent"]:
        enqueue(conn, "internal", "teams_alert", key=f"teams-alert-{alert_id}", entity_type="team_alert",
                entity_id=alert_id, payload={"alert_id": alert_id})
    if route["email"]:
        members = conn.execute(text("""
            SELECT a.id FROM staff_group_members g JOIN user_accounts a ON a.id = g.user_account_id
             WHERE g.group_code = :g
               AND ((a.status = 'active'
                     AND (CAST(:m AS bigint) IS NULL OR user_has_permission(a.id, 'alerts.view', CAST(:m AS bigint))))
                    OR a.deactivated_reason = 'ops_hub_staff')     -- 0031: Ops Hub staff, set by the hub
        """), {"g": route["group_code"], "m": metro_id}).scalars().all()
        for uid in members:
            enqueue(conn, "ghl", "team_alert_email", key=f"alert-email-{alert_id}-{uid}", entity_type="team_alert",
                    entity_id=alert_id, payload={"alert_id": alert_id, "user_id": uid})
    return alert_id


def after_hours(moment: datetime, tz: str) -> bool:
    """Outside the business_hours setting (start, end, days with 1 = Monday) in this time zone."""
    cfg = db.fetch_value("SELECT value FROM app_settings WHERE key = 'business_hours'") or {}
    try:
        start = dtime.fromisoformat(cfg.get("start", "08:00"))
        end = dtime.fromisoformat(cfg.get("end", "17:00"))
        days = {int(d) for d in cfg.get("days", [1, 2, 3, 4, 5])}
    except (TypeError, ValueError, AttributeError):
        start, end, days = dtime(8), dtime(17), {1, 2, 3, 4, 5}
    local = moment.astimezone(ZoneInfo(tz))
    return local.isoweekday() not in days or not (start <= local.time() < end)


def _setting_int(conn: Connection, key: str, default: int) -> int:
    v = conn.execute(text("SELECT value FROM app_settings WHERE key = :k"), {"k": key}).scalar()
    return int(v) if isinstance(v, (int, float)) else default


def scan() -> int:
    """Late certificates (a completed seat with no certificate link certificate_delay_hours after class) and rosters
    still open (a class with students not finished roster_missing_hours after it ended). Classes from the last 14
    days only, so old ones never flood the desk."""
    from .filters import class_date
    made = 0
    with db.transaction() as conn:
        hours = _setting_int(conn, "certificate_delay_hours", 24)
        rows = conn.execute(text("""
            SELECT r.id, r.public_id, r.attendee_first_name, r.attendee_last_name, r.attendee_email,
                   s.id AS session_id, s.metro_id, s.starts_at, s.time_zone, cf.name AS course_name, si.name AS site_name
              FROM registrations r
              JOIN sessions s ON s.id = r.session_id
              JOIN course_families cf ON cf.id = s.course_family_id
              JOIN sites si ON si.id = s.site_id
             WHERE r.status = 'completed' AND r.certificate_url IS NULL
               AND (r.roster_note IS NULL OR r.roster_note_resolved_at IS NOT NULL)   -- 0044: held ones have their own alert
               AND s.ends_at < now() - make_interval(hours => :h)
               AND s.ends_at > now() - interval '14 days'
               AND NOT EXISTS (SELECT 1 FROM team_alerts t WHERE t.dedupe_key = 'certificate_late:' || r.id)
             LIMIT 500
        """), {"h": hours}).mappings().all()
        for r in rows:
            made += bool(raise_alert(
                conn, "certificate_late", f"certificate_late:{r['id']}",
                f"No certificate link for {r['attendee_first_name']} {r['attendee_last_name']}",
                detail=f"{r['course_name']} · {class_date(r['starts_at'], r['time_zone'])} · {r['site_name']}. "
                       f"The student's page shows the delay notice. Email: {r['attendee_email']}.",
                metro_id=r["metro_id"], session_id=r["session_id"], registration_id=r["id"]))
        roster_hours = _setting_int(conn, "roster_missing_hours", 24)
        classes = conn.execute(text("""
            SELECT s.id, s.public_id, s.metro_id, s.starts_at, s.time_zone, cf.name AS course_name,
                   si.name AS site_name,
                   (SELECT concat_ws(' ', i.first_name, i.last_name) FROM assignments a
                      JOIN instructors i ON i.id = a.instructor_id
                     WHERE a.session_id = s.id AND a.role = 'lead' AND a.status IN ('assigned', 'completed')
                     LIMIT 1) AS instructor,
                   (SELECT count(*) FROM registrations r WHERE r.session_id = s.id
                       AND r.status IN ('confirmed', 'awaiting_payment')) AS open_seats
              FROM sessions s
              JOIN course_families cf ON cf.id = s.course_family_id
              JOIN sites si ON si.id = s.site_id
             WHERE s.status = 'scheduled'
               AND s.ends_at < now() - make_interval(hours => :h)
               AND s.ends_at > now() - interval '14 days'
               AND EXISTS (SELECT 1 FROM registrations r WHERE r.session_id = s.id
                              AND r.status IN ('confirmed', 'awaiting_payment'))
               AND NOT EXISTS (SELECT 1 FROM team_alerts t WHERE t.dedupe_key = 'roster_missing:' || s.id)
             LIMIT 200
        """), {"h": roster_hours}).mappings().all()
        for c in classes:
            made += bool(raise_alert(
                conn, "roster_missing", f"roster_missing:{c['id']}",
                f"Roster not closed: {c['course_name']} at {c['site_name']}",
                detail=f"{class_date(c['starts_at'], c['time_zone'])} · {c['instructor'] or 'no instructor recorded'}. "
                       f"{c['open_seats']} student{'s' if c['open_seats'] != 1 else ''} still not marked "
                       "complete or no-show, and the class isn't finished.",
                metro_id=c["metro_id"], session_id=c["id"]))
    return made


def listing(user, *, status: str = "open", desk: str = "", limit: int = 300) -> list[dict]:
    return db.fetch_all("""
        SELECT t.id, t.public_id, t.kind, t.desk, t.title, t.detail, t.link_path, t.created_at, t.handled_at,
               t.handled_note, h.display_name AS handled_by, m.name AS city_name,
               s.public_id AS session_public_id, r.public_id AS registration_public_id
          FROM team_alerts t
          LEFT JOIN user_accounts h ON h.id = t.handled_by_user_id
          LEFT JOIN metros m ON m.id = t.metro_id
          LEFT JOIN sessions s ON s.id = t.session_id
          LEFT JOIN registrations r ON r.id = t.registration_id
         WHERE (:st = 'all' OR (:st = 'open' AND t.handled_at IS NULL) OR (:st = 'handled' AND t.handled_at IS NOT NULL))
           AND (:desk = '' OR t.desk = :desk)
           AND user_has_permission(:uid, 'alerts.view', t.metro_id)
         ORDER BY (t.handled_at IS NULL) DESC, t.created_at DESC
         LIMIT :n
    """, st=status, desk=desk, uid=user.id, n=limit)


def open_counts(user) -> dict[str, int]:
    rows = db.fetch_all("""SELECT desk, count(*) AS n FROM team_alerts
                            WHERE handled_at IS NULL AND user_has_permission(:uid, 'alerts.view', metro_id)
                            GROUP BY desk""", uid=user.id)
    return {r["desk"]: r["n"] for r in rows}


def handle(alert_id: int, note: str = "") -> dict:
    user = auth.current_user()
    with db.transaction() as conn:
        row = conn.execute(text("SELECT id, metro_id, handled_at FROM team_alerts WHERE id = :i FOR NO KEY UPDATE"),
                           {"i": alert_id}).mappings().first()
        if row is None or not user.can("alerts.view", row["metro_id"]):
            raise AlertError("No such alert.")
        if row["handled_at"] is not None:
            raise AlertError("Someone already marked this handled.")
        conn.execute(text("""UPDATE team_alerts SET handled_at = now(), handled_by_user_id = :u, handled_note = :n
                              WHERE id = :i"""), {"u": user.id, "n": (note or "").strip()[:1000] or None, "i": alert_id})
        audit.record(conn, "alert.handled", "team_alert", alert_id, after={"note": (note or "").strip()[:200]})
    return {"id": alert_id, "handled": True}


# --- Who gets what (the Ops Hub's settings page) ----------------------------------------------------------------

def settings() -> dict:
    """{routes: [{kind, label, group, urgent, email}], groups: [{code, name, description, members: [...]}],
    teams_connected}."""
    routes = db.fetch_all("SELECT kind, group_code, urgent, email, updated_at FROM alert_routes ORDER BY kind")
    for r in routes:
        r["group"] = r.pop("group_code")
        r["label"] = KINDS.get(r["kind"], (None, r["kind"]))[1]
    groups = db.fetch_all("SELECT code, name, description FROM staff_groups ORDER BY sort_order, code")
    members = db.fetch_all("""
        SELECT g.group_code, a.id AS user_id, a.public_id, a.email, a.display_name, a.status
          FROM staff_group_members g JOIN user_accounts a ON a.id = g.user_account_id
         ORDER BY a.display_name""")
    for g in groups:
        g["members"] = [{k: m[k] for k in ("user_id", "public_id", "email", "display_name", "status")}
                        for m in members if m["group_code"] == g["code"]]
    return {"routes": routes, "groups": groups, "teams_connected": bool(os.environ.get("TEAMS_WEBHOOK_URL"))}


def save_settings(*, routes: list | None = None, groups: dict | None = None) -> dict:
    """routes: [{kind, group, urgent, email}]; groups: {code: [emails]} (the whole member list of each group named).
    Members are active Superadmins or Ops Hub staff (0031: customer service has no booking-app sign-in; an email the
    booking app doesn't know is recorded as Ops Hub staff, switched off, for the alert emails and the action log).
    Raises AlertError."""
    user = auth.current_user()
    with db.transaction() as conn:
        codes = set(conn.execute(text("SELECT code FROM staff_groups")).scalars())
        for r in routes or []:
            if not isinstance(r, dict) or r.get("kind") not in KINDS:
                raise AlertError(f"Unknown alert kind: {r.get('kind') if isinstance(r, dict) else r!r}.")
            if r.get("group") not in codes:
                raise AlertError(f"Unknown group for {r['kind']}: {r.get('group')!r}.")
            conn.execute(text("""
                INSERT INTO alert_routes (kind, group_code, urgent, email, updated_by_user_id)
                VALUES (:k, :g, :u, :e, :by)
                ON CONFLICT (kind) DO UPDATE SET group_code = EXCLUDED.group_code, urgent = EXCLUDED.urgent,
                       email = EXCLUDED.email, updated_by_user_id = EXCLUDED.updated_by_user_id
            """), {"k": r["kind"], "g": r["group"], "u": bool(r.get("urgent")), "e": bool(r.get("email", True)),
                   "by": user.id})
        for code, emails in (groups or {}).items():
            if code not in codes:
                raise AlertError(f"Unknown group: {code!r}.")
            if not isinstance(emails, list) or not all(isinstance(e, str) for e in emails):
                raise AlertError(f"{code}: send a list of staff emails.")
            ids = []
            for e in emails:
                e = e.strip().lower()
                if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", e):
                    raise AlertError(f"{e!r} isn't an email address.")
                row = conn.execute(text("""
                    SELECT a.id, a.status, a.deactivated_reason,
                           EXISTS (SELECT 1 FROM user_roles ur JOIN roles ro ON ro.code = ur.role_code
                                    WHERE ur.user_account_id = a.id AND ur.revoked_at IS NULL AND ro.grants_all) AS admin,
                           EXISTS (SELECT 1 FROM user_roles ur WHERE ur.user_account_id = a.id
                                      AND ur.revoked_at IS NULL) AS has_role
                      FROM user_accounts a WHERE lower(a.email) = :e"""), {"e": e}).mappings().first()
                if row is None:
                    uid = conn.execute(text("""
                        INSERT INTO user_accounts (email, display_name, status, deactivated_reason)
                        VALUES (:e, :n, 'deactivated', 'ops_hub_staff') RETURNING id"""),
                                       {"e": e, "n": e.split("@")[0].replace(".", " ").title()}).scalar_one()
                elif (row["admin"] and row["status"] == "active") or row["deactivated_reason"] == "ops_hub_staff":
                    uid = row["id"]
                else:
                    raise AlertError(f"{e} is a student or instructor account: staff groups are Superadmins and "
                                     "Ops Hub staff.")
                ids.append(uid)
            conn.execute(text("DELETE FROM staff_group_members WHERE group_code = :g AND NOT (user_account_id = ANY(:ids))"),
                         {"g": code, "ids": ids})
            for uid in ids:
                conn.execute(text("""INSERT INTO staff_group_members (group_code, user_account_id, added_by_user_id)
                                     VALUES (:g, :u, :by) ON CONFLICT DO NOTHING"""),
                             {"g": code, "u": uid, "by": user.id})
        audit.record(conn, "alerts.settings_save", "alert_routes", None,
                     after={"routes": len(routes or []), "groups": sorted((groups or {}).keys())})
    return settings()


def unconfirmed(user, days: int) -> list[dict]:
    """Classes in the next `days` days (local dates) with an assigned instructor who hasn't confirmed: the daily
    not-confirmed list for Kim's call (DialMyCalls), with each instructor's phone."""
    return db.fetch_all("""
        SELECT s.public_id AS class_id, s.starts_at, s.ends_at, s.time_zone, cf.name AS course, si.name AS location,
               m.name AS city, a.role, a.confirm_reminders_sent, a.last_confirm_reminder_at,
               i.public_id AS instructor_id, i.first_name, i.last_name, i.phone_e164 AS phone, i.email
          FROM assignments a
          JOIN sessions s ON s.id = a.session_id
          JOIN instructors i ON i.id = a.instructor_id
          JOIN course_families cf ON cf.id = s.course_family_id
          JOIN sites si ON si.id = s.site_id
          JOIN metros m ON m.id = s.metro_id
         WHERE a.status = 'assigned' AND a.confirmed_at IS NULL AND a.role IN ('lead', 'co')
           AND s.status = 'scheduled' AND s.starts_at > now()
           AND (s.starts_at AT TIME ZONE s.time_zone)::date <= ((now() AT TIME ZONE s.time_zone)::date + :d)
           AND user_has_permission(:uid, 'teaching.coverage_view', s.metro_id)
         ORDER BY s.starts_at, i.last_name
    """, d=days, uid=user.id)
