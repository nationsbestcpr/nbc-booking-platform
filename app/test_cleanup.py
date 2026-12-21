"""Clear every test data set off the test site (12/17 clean-up). Never the live site.

The test site used to reload practice bookings, sample bids and the demo sign-ins on every start
(scripts/replit-start.sh). Since 12/17 it doesn't; instead this runs once and removes:

  * the demo sign-ins (app/demo.py), including the ones for the roles retired on 12/17, and the "can't teach"
    notices and availability changes the demo made for test instructors;
  * the practice students, bookings, payments, refunds, disputes, kits and extra pay (app/practice.py), which
    includes the demo student's bookings and the practice students on the demo instructor's classes;
  * the double-booking practice set (app/double_booking_practice.py) and the waiting-list one (app/waitlist_practice.py);
  * the test classes and everything booked in them (app/testdata.py);
  * the sample requests for open classes from test instructors, with the helper classes they won and the lead
    choices waiting for Airtable (the classes go back to open);
  * the test instructor accounts (the instructor records stay: they're Airtable's).

The loaders are still there (Superadmin > Test data, or `flask testdata ...`) for anyone who wants a set back.
`--once` (what the start script uses) does nothing after the first full clean-up, so a set loaded by hand later
stays until someone removes it.
"""

from __future__ import annotations

import json

from sqlalchemy import text

from . import db
from .testdata import INSTRUCTOR_DOMAIN, TestDataError, _audit, refused

DONE_ACTION = "test_data.clear_all"


def already_done() -> bool:
    return bool(db.fetch_value("SELECT 1 FROM audit_log WHERE action = :a LIMIT 1", a=DONE_ACTION))


def remove_demo_requests(user_id: int) -> int:
    """The demo's "can't teach" notices and availability changes from test instructors (app/demo.py)."""
    from .demo import AVAILABILITY, CANT_TEACH
    with db.transaction() as conn:
        ids = conn.execute(text("""
            SELECT r.id FROM instructor_requests r JOIN instructors i ON i.id = r.instructor_id
              JOIN user_accounts a ON a.id = i.user_account_id
             WHERE a.email LIKE :d AND (r.reason = ANY(:why) OR r.details->>'note' = ANY(:notes)
                                        OR (r.kind = 'availability' AND r.details->>'note' IS NULL
                                            AND r.details->'available_days' = ANY(CAST(:days AS jsonb[]))))
        """), {"d": "%@" + INSTRUCTOR_DOMAIN, "why": CANT_TEACH,
               "notes": [a["note"] for a in AVAILABILITY if a.get("note")],
               "days": [json.dumps(a["available_days"]) for a in AVAILABILITY]}).scalars().all()
        if ids:
            conn.execute(text("UPDATE instructor_requests SET availability_request_id = NULL "
                              "WHERE availability_request_id = ANY(:ids)"), {"ids": ids})
            conn.execute(text("DELETE FROM instructor_requests WHERE id = ANY(:ids)"), {"ids": ids})
        _audit(conn, "test_data.demo_requests_remove", {"requests": len(ids)})
    return len(ids)


def remove_bids(user_id: int) -> dict:
    """The sample requests for open classes made by test instructors (testdata.seed_bids)."""
    with db.transaction() as conn:
        reqs = conn.execute(text("""
            SELECT r.id FROM class_offer_requests r JOIN instructors i ON i.id = r.instructor_id
              JOIN user_accounts a ON a.id = i.user_account_id WHERE a.email LIKE :d
        """), {"d": "%@" + INSTRUCTOR_DOMAIN}).scalars().all()
        if not reqs:
            _audit(conn, "test_data.bids_remove", {"requests": 0})
            return {"requests": 0, "helpers": 0, "reopened": 0}
        # Helper classes won from those requests: deleted, or taken back if something already points at them.
        won = conn.execute(text("SELECT id FROM assignments WHERE class_offer_request_id = ANY(:r)"),
                           {"r": reqs}).scalars().all()
        conn.execute(text("""
            DELETE FROM assignments x WHERE x.id = ANY(:ids)
               AND NOT EXISTS (SELECT 1 FROM pay_records p WHERE p.assignment_id = x.id)
               AND NOT EXISTS (SELECT 1 FROM instructor_requests q WHERE q.assignment_id = x.id)
               AND NOT EXISTS (SELECT 1 FROM attendance_marks m WHERE m.marked_by_assignment_id = x.id)
               AND NOT EXISTS (SELECT 1 FROM roster_signatures g WHERE g.collected_by_assignment_id = x.id)
        """), {"ids": won})
        conn.execute(text("""
            UPDATE assignments SET class_offer_request_id = NULL,
                   status = CASE WHEN status = 'assigned' THEN 'removed' ELSE status END,
                   released_at = CASE WHEN status = 'assigned' THEN now() ELSE released_at END,
                   released_by = CASE WHEN status = 'assigned' THEN 'ops' ELSE released_by END
             WHERE id = ANY(:ids)
        """), {"ids": won})
        # Offers NBC picked a test request for: open again if the class is still ahead and nothing else is open
        # for that slot, otherwise closed; an offer already closed just forgets the pick.
        reopened = conn.execute(text("""
            UPDATE class_offers o SET status = 'open', chosen_request_id = NULL, chosen_by_user_id = NULL,
                   chosen_at = NULL, closed_at = NULL, closed_reason = NULL, updated_at = now()
              FROM sessions s
             WHERE s.id = o.session_id AND o.chosen_request_id = ANY(:r) AND o.status IN ('chosen', 'awarded')
               AND s.starts_at > now()
               AND NOT EXISTS (SELECT 1 FROM class_offers x WHERE x.session_id = o.session_id AND x.role = o.role
                                  AND x.id <> o.id AND x.status IN ('open', 'chosen'))
            RETURNING o.id
        """), {"r": reqs}).scalars().all()
        conn.execute(text("""
            UPDATE class_offers SET chosen_request_id = NULL, chosen_by_user_id = NULL, chosen_at = NULL,
                   status = CASE WHEN status IN ('chosen', 'awarded') THEN 'cancelled' ELSE status END,
                   closed_at = CASE WHEN status IN ('chosen', 'awarded') THEN now() ELSE closed_at END,
                   closed_reason = CASE WHEN status IN ('chosen', 'awarded') THEN 'Test requests removed.'
                                        ELSE closed_reason END,
                   updated_at = now()
             WHERE chosen_request_id = ANY(:r)
        """), {"r": reqs})
        conn.execute(text("DELETE FROM class_offer_requests WHERE id = ANY(:r)"), {"r": reqs})
        result = {"requests": len(reqs), "helpers": len(won), "reopened": len(reopened)}
        _audit(conn, "test_data.bids_remove", result)
    return result


def clear_all(user_id: int) -> dict:
    """Remove every test data set (see the module notes). Safe to run again."""
    why = refused()
    if why:
        raise TestDataError(why)
    from . import demo, double_booking_practice, practice, testdata, waitlist_practice
    result = {
        "demo_accounts": demo.remove(user_id)["accounts"],
        "demo_requests": remove_demo_requests(user_id),
        "practice_seats": practice.remove(user_id).get("seats") or 0,
        "double_booking_classes": double_booking_practice.remove(user_id),
        "waitlist_practice_classes": waitlist_practice.remove(user_id),
        "bids": remove_bids(user_id)["requests"],          # before the classes: requests point at their offers
        "test_classes": testdata.remove(user_id)["classes"],
        "instructor_accounts": testdata.remove_instructors(user_id)["accounts"],
    }
    with db.transaction() as conn:
        _audit(conn, DONE_ACTION, result)
    return result
