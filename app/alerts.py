"""Team alerts: what a desk must act on (b-chris-alerts, 0025).

The engine raises each alert once (its dedupe_key); the Ops Hub shows them on each desk through the API
(GET /api/v1/alerts, POST /api/v1/alerts/<id>/handled) and, until its screens are live, staff see them on the
Team alerts page here. Who on a desk gets which alert is the Ops Hub's to decide (its notification settings).

    raise_alert(conn, kind, ...)   Raise one, in the same transaction as what caused it. Never raised twice.
    scan()                         The worker's regular pass: late certificates.
    open_counts(user)              Open alerts per desk, for a badge.
    handle(alert_id, note)         Mark one handled (who and when are recorded).

Kinds and the desk each goes to:
    instructor_unconfirmed  vendor_relations  an assigned instructor hasn't confirmed, unconfirmed_alert_hours out
    instructor_cant_teach   vendor_relations  an instructor said they can't teach an assigned class
    paid_without_seat       customer_service  a payment came in after the seat was gone (refunded automatically)
    certificate_late        customer_service  no certificate link certificate_delay_hours after class
    waitlist_skipped        customer_service  a waiting-list place was skipped (the 18-month same-course rule)
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.engine import Connection

from . import audit, auth, db

DESKS = {"vendor_relations": "Vendor relations", "customer_service": "Customer service",
         "va_manager": "VA manager"}
KINDS = {
    "instructor_unconfirmed": ("vendor_relations", "Instructor hasn't confirmed"),
    "instructor_cant_teach": ("vendor_relations", "Instructor can't teach"),
    "paid_without_seat": ("customer_service", "Paid, but no seat left"),
    "certificate_late": ("customer_service", "Certificate link missing"),
    "waitlist_skipped": ("customer_service", "Waiting-list place skipped"),
}


def raise_alert(conn: Connection, kind: str, dedupe_key: str, title: str, *, detail: str | None = None,
                metro_id: int | None = None, session_id: int | None = None, registration_id: int | None = None,
                link_path: str | None = None) -> int | None:
    """Raise an alert; returns its id, or None when it was raised before (same dedupe_key)."""
    desk = KINDS[kind][0]
    return conn.execute(text("""
        INSERT INTO team_alerts (kind, desk, title, detail, metro_id, session_id, registration_id, link_path,
                                 dedupe_key)
        VALUES (:k, :d, :t, :detail, :m, :s, :r, :link, :key)
        ON CONFLICT (dedupe_key) DO NOTHING
        RETURNING id
    """), {"k": kind, "d": desk, "t": title[:300], "detail": (detail or "")[:2000] or None, "m": metro_id,
           "s": session_id, "r": registration_id, "link": link_path, "key": dedupe_key[:200]}).scalar()


def scan() -> int:
    """Late certificates: a completed seat with no certificate link certificate_delay_hours after its class ended
    (classes from the last 14 days, so old ones never flood the desk)."""
    with db.transaction() as conn:
        hours = conn.execute(text("SELECT value FROM app_settings WHERE key = 'certificate_delay_hours'")).scalar()
        hours = int(hours) if isinstance(hours, (int, float)) else 24
        rows = conn.execute(text("""
            SELECT r.id, r.public_id, r.attendee_first_name, r.attendee_last_name, r.attendee_email,
                   s.id AS session_id, s.metro_id, s.starts_at, s.time_zone, cf.name AS course_name, si.name AS site_name
              FROM registrations r
              JOIN sessions s ON s.id = r.session_id
              JOIN course_families cf ON cf.id = s.course_family_id
              JOIN sites si ON si.id = s.site_id
             WHERE r.status = 'completed' AND r.certificate_url IS NULL
               AND s.ends_at < now() - make_interval(hours => :h)
               AND s.ends_at > now() - interval '14 days'
               AND NOT EXISTS (SELECT 1 FROM team_alerts t WHERE t.dedupe_key = 'certificate_late:' || r.id)
             LIMIT 500
        """), {"h": hours}).mappings().all()
        from .filters import class_date
        made = 0
        for r in rows:
            made += bool(raise_alert(
                conn, "certificate_late", f"certificate_late:{r['id']}",
                f"No certificate link for {r['attendee_first_name']} {r['attendee_last_name']}",
                detail=f"{r['course_name']} · {class_date(r['starts_at'], r['time_zone'])} · {r['site_name']}. "
                       f"The student's page shows the delay notice. Email: {r['attendee_email']}.",
                metro_id=r["metro_id"], session_id=r["session_id"], registration_id=r["id"]))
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


class AlertError(ValueError):
    pass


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
