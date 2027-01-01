"""History trails (12/29 testing notes): what happened to a booking and to a class, in plain words, newest first.

    booking_trail(reg_id, audience)    a seat: booked, paid, moved, class cancelled or changed by NBC, cancelled,
                                       refunds, extras, checked in, completed, certificate.
    class_trail(session_id, audience)  a class: time changed, cancelled, replaced, instructors assigned or released,
                                       students booked, moved in or out, cancelled, roster verified, finalized.

audience: 'student' (their own seat: no staff names, nothing internal), 'instructor' (their class: students' names,
no money), 'staff' (customer service in the Ops Hub: everything, with who did it).
Each event: {at, text, who}. Built from the records themselves (seats, payments, refunds, moves, class changes) and
the action log, so nothing new has to be written for it.
"""

from __future__ import annotations

from . import db
from .filters import local_dt

REASONS = {"customer_request": "at the student's request", "class_cancelled": "because NBC cancelled the class",
           "class_rescheduled": "because the class was rescheduled", "admin_correction": "by NBC (a correction)"}
CHANGE_ANSWERS = {"accepted": "accepted the new class", "declined": "kept the original class",
                  "moved_by_staff": "was moved to the new class by NBC", "closed": "class change closed"}
AUDIT = {   # action -> (words, shown to students?)
    "booking.addons_after": ("Extras added", True),
    "booking.credit": ("Seat turned into a credit", True),
    "booking.confirmation_resend": ("Confirmation sent again", True),
    "booking.receipt_send": ("Receipt sent", True),
    "booking.payment_link_send": ("Payment link sent", True),
    "booking.review_link_send": ("Review link sent", False),
    "booking.note_add": ("Note added", False),
    "booking.attendance": ("Attendance updated", False),
    "refund.approve": ("Refund approved", False),
    "refund.turn_down": ("Refund turned down", False),
    "roster.sign": ("Signed the roster", True),
    "certificate.record": ("Certificate added", True),
    "class.join_link": ("Zoom link updated", False),
    "class.roster_export": ("Red Cross class list downloaded", False),
    "attendance.roster_note": ("Roster note", False),
    "attendance.roster_note_resolved": ("Roster note resolved", False),
    "class.red_cross_numbers": ("Red Cross class numbers saved", False),
    "class.capacity_override": ("Seat limit changed", False),
    "class.change": ("Class details changed", False),
    "class.finish": ("Class closed out by NBC", False),
}


def _when(at, tz: str | None) -> str:
    return local_dt(at, tz or "America/New_York").strftime("%b %-d, %Y %-I:%M %p")


def _class_label(row: dict, prefix: str = "") -> str:
    d = local_dt(row[prefix + "starts_at"], row[prefix + "time_zone"])
    return f"{d.strftime('%b %-d')} at {row[prefix + 'site_name']}"


def booking_trail(reg_id: int, audience: str = "student") -> list[dict]:
    staff = audience == "staff"
    r = db.fetch_one("""
        SELECT r.id, r.order_id, r.status, r.created_at, r.confirmed_at, r.cancelled_at, r.cancel_reason,
               r.checked_in_at, r.completed_at, r.certificate_recorded_at, r.session_id,
               r.attendee_first_name, r.attendee_email, o.buyer_first_name, o.buyer_last_name, o.buyer_email,
               o.channel, s.time_zone
          FROM registrations r JOIN orders o ON o.id = r.order_id JOIN sessions s ON s.id = r.session_id
         WHERE r.id = :r""", r=reg_id)
    if r is None:
        return []
    tz = r["time_zone"]
    ev: list[dict] = []

    def add(at, words, who=None):
        if at:
            ev.append({"at": at, "text": words, "who": who if staff else None, "when": _when(at, tz)})

    by_other = r["buyer_email"].lower() != r["attendee_email"].lower()
    add(r["confirmed_at"] or (r["created_at"] if r["status"] == "awaiting_payment" else None),
        ("Booked by " + f"{r['buyer_first_name']} {r['buyer_last_name']}" if by_other else "Booked")
        + {"phone": " by phone", "invoice": " on an invoice"}.get(r["channel"], ""))
    for p in db.fetch_all("""SELECT amount_cents, method, coalesce(received_at, created_at) AS at FROM payments
                              WHERE order_id = :o AND status = 'succeeded'""", o=r["order_id"]):
        add(p["at"], f"Paid ${p['amount_cents'] / 100:,.2f}" + {"card": " by card", "invoice": " (invoice)"}.get(
            p["method"], ""))
    for f in db.fetch_all("""SELECT amount_cents, status, coalesce(processed_at, created_at) AS at FROM refunds
                              WHERE registration_id = :r OR (registration_id IS NULL AND order_id = :o)""",
                          r=reg_id, o=r["order_id"]):
        add(f["at"], f"Refund of ${f['amount_cents'] / 100:,.2f}"
            + {"succeeded": "", "requested": " asked for (waiting for approval)", "failed": " failed"}.get(
                f["status"], f" ({f['status']})"))
    for t in db.fetch_all("""
            SELECT t.created_at, t.reason, t.via, a.display_name AS actor,
                   fs.starts_at AS f_starts_at, fs.time_zone AS f_time_zone, fsi.name AS f_site_name,
                   ts.starts_at AS t_starts_at, ts.time_zone AS t_time_zone, tsi.name AS t_site_name
              FROM registration_transfers t
              JOIN sessions fs ON fs.id = t.from_session_id JOIN sites fsi ON fsi.id = fs.site_id
              JOIN sessions ts ON ts.id = t.to_session_id JOIN sites tsi ON tsi.id = ts.site_id
              LEFT JOIN user_accounts a ON a.id = t.performed_by_user_id
             WHERE t.registration_id = :r""", r=reg_id):
        add(t["created_at"], f"Moved from the {_class_label(t, 'f_')} class to the {_class_label(t, 't_')} class "
            + REASONS.get(t["reason"], ""), t["actor"])
    # NBC cancelled or rescheduled a class this seat was in (now or before a move).
    for s in db.fetch_all("""
            SELECT DISTINCT s.id, s.cancelled_at, s.rescheduled_at, s.previous_starts_at, s.starts_at, s.time_zone,
                   si.name AS site_name
              FROM sessions s JOIN sites si ON si.id = s.site_id
             WHERE s.id = :cur OR s.id IN (SELECT from_session_id FROM registration_transfers WHERE registration_id = :r)
            """, cur=r["session_id"], r=reg_id):
        if s["cancelled_at"]:
            add(s["cancelled_at"], f"NBC cancelled the {_class_label(s)} class")
        if s["rescheduled_at"] and s["previous_starts_at"]:
            old = local_dt(s["previous_starts_at"], s["time_zone"]).strftime("%b %-d %-I:%M %p")
            add(s["rescheduled_at"], f"Class time changed (it was {old})")
    for c in db.fetch_all("""
            SELECT cs.created_at, cs.status, cs.responded_at, ts.starts_at, ts.time_zone, tsi.name AS site_name
              FROM class_change_seats cs JOIN class_changes cc ON cc.id = cs.class_change_id
              JOIN sessions ts ON ts.id = cc.to_session_id JOIN sites tsi ON tsi.id = ts.site_id
             WHERE cs.registration_id = :r""", r=reg_id):
        add(c["created_at"], f"NBC offered a new class: {_class_label(c)}")
        if c["responded_at"] and c["status"] in CHANGE_ANSWERS:
            add(c["responded_at"], ("Student " if staff else "You ") + CHANGE_ANSWERS[c["status"]])
    add(r["cancelled_at"], "Booking cancelled" + (f" ({r['cancel_reason']})" if staff and r["cancel_reason"] else ""))
    add(r["checked_in_at"], "Checked in at class")
    add(r["completed_at"], "Completed the class")
    for a in db.fetch_all("""
            SELECT l.occurred_at, l.action, u.display_name AS actor, l.after->>'for' AS for_name
              FROM audit_log l LEFT JOIN user_accounts u ON u.id = l.user_account_id
             WHERE ((l.entity_type = 'registration' AND l.entity_id = :r) OR (l.entity_type = 'order' AND l.entity_id = :o))
               AND l.action = ANY(:acts)""", r=reg_id, o=r["order_id"], acts=list(AUDIT)):
        words, public = AUDIT[a["action"]]
        if staff or public:
            add(a["occurred_at"], words, a["for_name"] or a["actor"])
    ev.sort(key=lambda e: e["at"], reverse=True)
    return ev


def class_trail(session_id: int, audience: str = "instructor") -> list[dict]:
    staff = audience == "staff"
    s = db.fetch_one("""SELECT s.id, s.created_at, s.cancelled_at, s.cancel_reason, s.rescheduled_at,
                               s.previous_starts_at, s.time_zone, s.roster_verified_at, s.class_over_at,
                               s.finalized_at, fu.display_name AS finalized_by
                          FROM sessions s LEFT JOIN user_accounts fu ON fu.id = s.finalized_by_user_id
                         WHERE s.id = :s""", s=session_id)
    if s is None:
        return []
    tz = s["time_zone"]
    ev: list[dict] = []

    def add(at, words, who=None):
        if at:
            ev.append({"at": at, "text": words, "who": who if staff else None, "when": _when(at, tz)})

    add(s["created_at"], "Class added to the schedule")
    if s["rescheduled_at"] and s["previous_starts_at"]:
        add(s["rescheduled_at"], "Class time changed (it was "
            + local_dt(s["previous_starts_at"], tz).strftime("%b %-d %-I:%M %p") + ")")
    add(s["cancelled_at"], "NBC cancelled the class" + (f": {s['cancel_reason']}" if s["cancel_reason"] else ""))
    for c in db.fetch_all("""
            SELECT cc.created_at, cc.from_session_id = :s AS outgoing, o.starts_at, o.time_zone, osi.name AS site_name
              FROM class_changes cc
              JOIN sessions o ON o.id = CASE WHEN cc.from_session_id = :s THEN cc.to_session_id ELSE cc.from_session_id END
              JOIN sites osi ON osi.id = o.site_id
             WHERE cc.from_session_id = :s OR cc.to_session_id = :s""", s=session_id):
        add(c["created_at"], ("Replaced by the " if c["outgoing"] else "Replaces the ") + _class_label(c) + " class")
    for a in db.fetch_all("""
            SELECT a.awarded_at, a.created_at, a.released_at, a.role, a.confirmed_at,
                   i.first_name || ' ' || i.last_name AS name
              FROM assignments a JOIN instructors i ON i.id = a.instructor_id WHERE a.session_id = :s""", s=session_id):
        role = "co-instructor" if a["role"] != "lead" else "instructor"
        add(a["awarded_at"] or a["created_at"], f"{a['name']} assigned as {role}")
        add(a["confirmed_at"], f"{a['name']} confirmed")
        add(a["released_at"], f"{a['name']} released")
    for r in db.fetch_all("""
            SELECT r.attendee_first_name || ' ' || r.attendee_last_name AS name, r.confirmed_at, r.cancelled_at
              FROM registrations r WHERE r.session_id = :s AND r.confirmed_at IS NOT NULL""", s=session_id):
        add(r["confirmed_at"], f"{r['name']} booked")
        add(r["cancelled_at"], f"{r['name']} cancelled")
    for t in db.fetch_all("""
            SELECT t.created_at, t.from_session_id = :s AS outgoing, t.reason, u.display_name AS actor,
                   r.attendee_first_name || ' ' || r.attendee_last_name AS name
              FROM registration_transfers t JOIN registrations r ON r.id = t.registration_id
              LEFT JOIN user_accounts u ON u.id = t.performed_by_user_id
             WHERE t.from_session_id = :s OR t.to_session_id = :s""", s=session_id):
        add(t["created_at"], f"{t['name']} " + ("moved to another class" if t["outgoing"] else "moved in from another class"),
            t["actor"])
    add(s["roster_verified_at"], "Roster verified")
    add(s["class_over_at"], "Class marked over")
    add(s["finalized_at"], "Class finalized", s["finalized_by"])
    for a in db.fetch_all("""
            SELECT l.occurred_at, l.action, u.display_name AS actor, l.after->>'for' AS for_name
              FROM audit_log l LEFT JOIN user_accounts u ON u.id = l.user_account_id
             WHERE l.entity_type = 'session' AND l.entity_id = :s AND l.action = ANY(:acts)""",
                          s=session_id, acts=list(AUDIT)):
        add(a["occurred_at"], AUDIT[a["action"]][0], a["for_name"] or a["actor"])
    ev.sort(key=lambda e: e["at"], reverse=True)
    return ev
