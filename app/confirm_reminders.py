"""Reminding instructors to confirm their classes (p-confirm-cadence, 12/16; 0025).

An instructor assigned to a class confirms it in the portal (app/instructor_portal.py). Until they do:

  * from confirm_days_before (5) days out, a reminder every confirm_reminder_hours (20): GHL emails them the
    class and a link straight to it (tag nbc-instructor-confirm-reminder);
  * unconfirmed_alert_hours (36) before class, vendor relations gets a team alert (app/alerts.py), once per class
    date, so Kim can call them. The DialMyCalls list at 3 days is the Ops Hub's.

A class with an open "can't teach" notice is left alone: NBC is already finding someone else.
The worker runs tick() on every pass.
"""

from __future__ import annotations

from sqlalchemy import text

from . import alerts, db


def _setting(conn, key: str, default: int) -> int:
    v = conn.execute(text("SELECT value FROM app_settings WHERE key = :k"), {"k": key}).scalar()
    return int(v) if isinstance(v, (int, float)) else default


def tick(limit: int = 300) -> dict:
    sent = alerted = 0
    with db.transaction() as conn:
        days = _setting(conn, "confirm_days_before", 5)
        every = _setting(conn, "confirm_reminder_hours", 20)
        alert_at = _setting(conn, "unconfirmed_alert_hours", 36)
        rows = conn.execute(text("""
            SELECT a.id, a.role, a.last_confirm_reminder_at, a.confirm_reminders_sent, s.id AS session_id,
                   s.metro_id, s.starts_at, s.time_zone, cf.name AS course_name, si.name AS site_name,
                   coalesce(i.full_name, i.first_name || ' ' || i.last_name) AS who, i.email, i.phone_e164,
                   i.status AS instructor_status,
                   s.starts_at < now() + make_interval(hours => :alert_at) AS inside_alert,
                   (a.last_confirm_reminder_at IS NULL
                    OR a.last_confirm_reminder_at < now() - make_interval(hours => :every)) AS due
              FROM assignments a
              JOIN sessions s ON s.id = a.session_id
              JOIN instructors i ON i.id = a.instructor_id
              JOIN course_families cf ON cf.id = s.course_family_id
              JOIN sites si ON si.id = s.site_id
             WHERE a.status = 'assigned' AND a.confirmed_at IS NULL AND s.status = 'scheduled'
               AND s.starts_at > now() AND s.starts_at < now() + make_interval(days => :days)
               AND NOT EXISTS (SELECT 1 FROM instructor_requests r WHERE r.assignment_id = a.id
                                  AND r.kind = 'cant_teach' AND r.status = 'open')
             ORDER BY s.starts_at
             LIMIT :n
             FOR NO KEY UPDATE OF a SKIP LOCKED
        """), {"days": days, "every": every, "alert_at": alert_at, "n": limit}).mappings().all()
        from .filters import class_date, local_dt
        from .integrations.outbox import enqueue
        for r in rows:
            if r["due"] and r["email"] and r["instructor_status"] == "active":
                n = r["confirm_reminders_sent"] + 1
                conn.execute(text("""UPDATE assignments SET confirm_reminders_sent = :n, last_confirm_reminder_at = now()
                                      WHERE id = :a"""), {"n": n, "a": r["id"]})
                enqueue(conn, "ghl", "instructor_confirm_reminder", key=f"ghl-confirm-reminder-{r['id']}-{n}",
                        entity_type="assignment", entity_id=r["id"], payload={"assignment_id": r["id"]})
                sent += 1
            if r["inside_alert"]:
                start = local_dt(r["starts_at"], r["time_zone"]).strftime("%-I:%M %p").replace(":00 ", " ").lower()
                when = f"{class_date(r['starts_at'], r['time_zone'])}, {start}"
                made = alerts.raise_alert(
                    conn, "instructor_unconfirmed",
                    f"instructor_unconfirmed:{r['id']}:{r['starts_at'].isoformat()}",
                    f"{r['who']} hasn't confirmed {r['course_name']}",
                    detail=f"{when} · {r['site_name']}. {r['confirm_reminders_sent']} reminder"
                           f"{'s' if r['confirm_reminders_sent'] != 1 else ''} sent. "
                           f"Call {r['phone_e164'] or 'them'} ({r['email'] or 'no email'}).",
                    metro_id=r["metro_id"], session_id=r["session_id"])
                alerted += bool(made)
    return {"reminders": sent, "alerts": alerted}
