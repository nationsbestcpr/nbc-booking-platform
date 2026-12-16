"""Demo sign-ins for the test site: one account for each kind of user, each with something to see.

  * staff (admin, manager, customer service, operations, viewer, helper recruiting, location approver):
    made-up @staff.example.test accounts with that one role; they see the practice bookings (app/practice.py);
  * a student: demo.student@students.example.test, booked on an upcoming class (with a kit), a finished class
    and a waiting list;
  * instructors' requests: a few "can't teach" notices and availability changes from test instructors, for the Ops
    Hub's Instructors - 1099 desk;
  * instructors: two of the test instructor accounts (app/testdata.py), picked because they have classes,
    requests for open classes, and (the helper) a helper class; the demo instructor's own classes get practice
    students, so their rosters, seat counts and pay show something.

All sign in with the test password (secret TEST_INSTRUCTOR_PASSWORD), or open them with "View as". The addresses
are made up and on outbox.PRACTICE_DOMAINS, so GHL and Stripe are never sent them. Test site only; "Remove" takes
the roles back, switches the accounts off and deletes the student's bookings.
"""

from __future__ import annotations

from sqlalchemy import text

from . import db
from .practice import DOMAIN, _Filler
from .testdata import INSTRUCTOR_DOMAIN, TestDataError, _audit, instructor_password, refused

STAFF_DOMAIN = "staff.example.test"
STAFF = [  # role, email, name, what to show
    ("admin", f"demo.admin@{STAFF_DOMAIN}", "Demo Admin", "Everything: users, setup, refunds, test data"),
    ("manager", f"demo.manager@{STAFF_DOMAIN}", "Demo Manager", "Bookings, large refunds, approvals, reports"),
    ("customer_service", f"demo.cs@{STAFF_DOMAIN}", "Demo Customer Service", "Bookings, moves, waiting lists, kits"),
    ("operations", f"demo.ops@{STAFF_DOMAIN}", "Demo Operations", "Classes, instructors, bids, Red Cross numbers"),
    ("viewer", f"demo.viewer@{STAFF_DOMAIN}", "Demo Viewer", "Look only: classes and bookings"),
    ("helper_recruiting", f"demo.recruiting@{STAFF_DOMAIN}", "Demo Helper Recruiting", "Helper instructors"),
    ("location_approver", f"demo.locations@{STAFF_DOMAIN}", "Demo Location Approver", "Locations to approve"),
]
STUDENT = f"demo.student@{DOMAIN}"


def _account(conn, email: str, name: str, role: str | None, by: int, hashed: str | None) -> int:
    uid = conn.execute(text("SELECT id FROM user_accounts WHERE email = :e"), {"e": email}).scalar()
    if uid is None:
        uid = conn.execute(text("""INSERT INTO user_accounts (email, display_name, status, email_verified_at)
                                   VALUES (:e, :n, 'active', now()) RETURNING id"""), {"e": email, "n": name}).scalar_one()
    else:
        conn.execute(text("UPDATE user_accounts SET status = 'active', display_name = :n WHERE id = :u"),
                     {"u": uid, "n": name})
    for code in ("user",) + ((role,) if role else ()):
        conn.execute(text("""
            INSERT INTO user_roles (user_account_id, role_code, granted_by_user_id)
            SELECT :u, :r, CASE WHEN :r = 'user' THEN NULL ELSE CAST(:by AS bigint) END
             WHERE NOT EXISTS (SELECT 1 FROM user_roles WHERE user_account_id = :u AND role_code = :r AND revoked_at IS NULL)
        """), {"u": uid, "r": code, "by": by})
    if hashed:
        conn.execute(text("""
            INSERT INTO user_identities (user_account_id, provider, subject, password_hash, password_changed_at)
            VALUES (:u, 'password', lower(:e), :h, now())
            ON CONFLICT (user_account_id, provider) DO UPDATE
               SET password_hash = EXCLUDED.password_hash, password_changed_at = now(),
                   failed_attempts = 0, locked_until = NULL
        """), {"u": uid, "e": email, "h": hashed})
    return uid


def load(user_id: int) -> dict:
    """Make (or switch back on) the demo sign-ins and book the demo student. Safe to run again."""
    why = refused()
    if why:
        raise TestDataError(why)
    from werkzeug.security import generate_password_hash
    password = instructor_password()
    hashed = generate_password_hash(password) if password and len(password) >= 12 else None
    with db.transaction() as conn:
        for role, email, name, _ in STAFF:
            _account(conn, email, name, role, user_id, hashed)
        sid = _account(conn, STUDENT, "Demo Student", None, user_id, hashed)
    booked = _book_student(user_id)
    filled = 0
    lead = _lead_instructor()
    if lead:
        filled = _fill_instructor(user_id, lead["id"])
    from .practice import add_pay_records
    add_pay_records()                       # instructors' pay for finished practice classes
    requests = _instructor_requests()
    with db.transaction() as conn:
        conn.execute(text("SELECT grant_student_role_if_booked(:u)"), {"u": sid})
        _audit(conn, "test_data.demo_load", {"staff": len(STAFF), "student_bookings": booked, "password": bool(hashed)})
    return {"staff": len(STAFF), "student_bookings": booked, "password": bool(hashed), "instructor_classes": filled,
            "instructor_requests": requests}


CANT_TEACH = ["Family emergency that weekend.", "My car is in the shop until the 20th.",
              "Double-booked with my day job's training.", "Medical appointment I can't move."]
AVAILABILITY = [
    {"available_days": ["Sat", "Sun"], "available_times": ["Morning", "Afternoon"], "classes_per_month": 4,
     "notice_needed": "1 week", "locations_to_avoid": None, "away_from": None, "away_to": None,
     "note": "New weekday job from January, so weekends only."},
    {"available_days": ["Mon", "Tue", "Wed", "Thu", "Fri"], "available_times": ["Evening"], "classes_per_month": 6,
     "notice_needed": "2+ weeks", "locations_to_avoid": "Anything over 45 minutes away", "away_from": None,
     "away_to": None, "note": None},
    {"available_days": ["Tue", "Thu", "Sat"], "available_times": ["Morning", "Afternoon", "Evening"],
     "classes_per_month": 8, "notice_needed": "Same week", "locations_to_avoid": None, "away_from": None,
     "away_to": None, "note": "Happy to pick up more classes."},
]


def _instructor_requests() -> int:
    """Requests the Ops Hub's Vendor Relations works from Instructors - 1099: some "can't teach" notices on test
    instructors' upcoming classes and some availability changes, as the portal makes them. Only when test
    instructors have none of these open (a request someone sent from the portal by hand doesn't count)."""
    if db.fetch_value("""SELECT count(*) FROM instructor_requests r JOIN instructors i ON i.id = r.instructor_id
                          JOIN user_accounts a ON a.id = i.user_account_id
                         WHERE r.status = 'open' AND a.email LIKE :d
                           AND (r.reason = ANY(:why) OR r.details->>'note' = ANY(:notes))""",
                      d="%@" + INSTRUCTOR_DOMAIN, why=CANT_TEACH, notes=[a["note"] for a in AVAILABILITY if a.get("note")]):
        return 0
    lead = _lead_instructor()
    classes = db.fetch_all("""
        SELECT DISTINCT ON (x.instructor_id) x.id AS assignment_id, x.instructor_id, i.user_account_id
          FROM assignments x JOIN sessions s ON s.id = x.session_id
          JOIN instructors i ON i.id = x.instructor_id JOIN user_accounts a ON a.id = i.user_account_id
         WHERE x.status = 'assigned' AND s.starts_at BETWEEN now() + interval '3 days' AND now() + interval '40 days'
           AND a.email LIKE :d AND a.status = 'active' AND (CAST(:lead AS bigint) IS NULL OR x.instructor_id <> CAST(:lead AS bigint))
         ORDER BY x.instructor_id, s.starts_at LIMIT 4""", d="%@" + INSTRUCTOR_DOMAIN, lead=lead["id"] if lead else None)
    others = db.fetch_all("""
        SELECT i.id AS instructor_id, i.user_account_id FROM instructors i JOIN user_accounts a ON a.id = i.user_account_id
         WHERE a.email LIKE :d AND a.status = 'active' AND (CAST(:lead AS bigint) IS NULL OR i.id <> CAST(:lead AS bigint))
         ORDER BY md5(CAST(i.id AS text)) LIMIT 3""", d="%@" + INSTRUCTOR_DOMAIN, lead=lead["id"] if lead else None)
    import json
    from sqlalchemy.exc import DBAPIError
    made = 0
    for n, c in enumerate(classes):
        try:
            with db.transaction() as conn:
                conn.execute(text("""
                    INSERT INTO instructor_requests (instructor_id, kind, assignment_id, reason, created_by_user_id,
                                                     created_at)
                    VALUES (:i, 'cant_teach', :a, :why, :u, now() - make_interval(hours => :h))
                """), {"i": c["instructor_id"], "a": c["assignment_id"], "why": CANT_TEACH[n % len(CANT_TEACH)],
                       "u": c["user_account_id"], "h": 3 + n * 7})
                conn.execute(text("UPDATE assignments SET confirmed_at = NULL, confirmed_by_user_id = NULL WHERE id = :a"),
                             {"a": c["assignment_id"]})
            made += 1
        except DBAPIError:
            continue                        # the database refused it (the class changed meanwhile): skip
    for n, o in enumerate(others):
        change = dict(AVAILABILITY[n % len(AVAILABILITY)])
        # As the portal asks: for each assigned class the change rules out, the instructor says they'll still teach it.
        clashes = db.fetch_all("""
            SELECT assignment_id FROM instructor_availability_conflicts(:i, CAST(:d AS text[]), CAST(:t AS text[]),
                                                                        CAST(NULL AS date), CAST(NULL AS date))
        """, i=o["instructor_id"], d=change["available_days"], t=change["available_times"])
        change["classes"] = {str(r["assignment_id"]): "keep" for r in clashes}
        try:
            with db.transaction() as conn:
                conn.execute(text("""
                    INSERT INTO instructor_requests (instructor_id, kind, details, created_by_user_id, created_at)
                    VALUES (:i, 'availability', CAST(:d AS jsonb), :u, now() - make_interval(hours => :h))
                """), {"i": o["instructor_id"], "d": json.dumps(change), "u": o["user_account_id"], "h": 5 + n * 11})
            made += 1
        except DBAPIError:
            continue
    return made


def _lead_instructor() -> dict | None:
    """The demo instructor: the test instructor with the most upcoming classes who also asked for open classes."""
    return db.fetch_one("""
        SELECT i.id, a.email FROM instructors i JOIN user_accounts a ON a.id = i.user_account_id
         WHERE a.email LIKE :d AND a.status = 'active'
           AND EXISTS (SELECT 1 FROM class_offer_requests r WHERE r.instructor_id = i.id AND r.status IN ('pending', 'chosen'))
         ORDER BY (SELECT count(*) FROM assignments x JOIN sessions s ON s.id = x.session_id
                    WHERE x.instructor_id = i.id AND x.status = 'assigned' AND s.starts_at > now()) DESC, i.id
         LIMIT 1""", d="%@" + INSTRUCTOR_DOMAIN)


def _fill_instructor(user_id: int, instructor_id: int) -> int:
    """Practice students on the demo instructor's own classes (finished ones from 45 days back, upcoming ones up
    to 60 days ahead) that have none yet, so their rosters, seat counts and pay have something to show."""
    from .practice import KIT, LAMCARD, _addon
    from sqlalchemy.exc import DBAPIError
    classes = db.fetch_all("""
        SELECT s.id, s.public_id, s.starts_at, s.ends_at, s.status, s.delivery_mode, s.course_family_id, s.metro_id,
               m.name AS city, m.state_code, m.booking_system, av.seat_limit, av.seats_left
          FROM assignments x JOIN sessions s ON s.id = x.session_id
          JOIN metros m ON m.id = s.metro_id JOIN session_availability av ON av.session_id = s.id
         WHERE x.instructor_id = :i AND x.status IN ('assigned', 'completed')
           AND s.starts_at BETWEEN now() - interval '45 days' AND now() + interval '60 days'
           AND EXISTS (SELECT 1 FROM session_products sp WHERE sp.session_id = s.id AND sp.is_offered)
           AND NOT EXISTS (SELECT 1 FROM registrations r WHERE r.session_id = s.id AND r.attendee_email LIKE :d)
         ORDER BY s.starts_at""", i=instructor_id, d="%@" + DOMAIN)
    with db.transaction() as conn:
        kit, lam = _addon(conn, KIT, user_id), _addon(conn, LAMCARD, user_id)
    filled = 0
    for c in classes:
        try:
            with db.transaction() as conn:
                _Filler(conn, c, user_id, kit, lam, disputes_left=0).fill()
            filled += 1
        except DBAPIError:
            continue                        # the database refused this class: leave it
    return filled


class _Student(_Filler):
    """Books the demo student instead of a made-up one."""

    def _who(self):
        return ("Demo", "Student", STUDENT, "+15555550100")

    def _status(self) -> str:
        return "completed" if self.past else "confirmed"

    def _addon_roll(self) -> float:
        return 0.95 if self.past else 0.0       # a kit on its way (blended), a LamCard after the finished class


def _book_student(user_id: int) -> int:
    """An upcoming class (blended, so it comes with a kit), a finished class of another course, and a waiting list.
    Once booked, nothing more is added."""
    if db.fetch_value("SELECT count(*) FROM registrations WHERE attendee_email = :e", e=STUDENT):
        return 0
    from .practice import KIT, LAMCARD, _addon
    with db.transaction() as conn:
        kit, lam = _addon(conn, KIT, user_id), _addon(conn, LAMCARD, user_id)
    base = """
        SELECT s.id, s.public_id, s.starts_at, s.ends_at, s.status, s.delivery_mode, s.course_family_id, s.metro_id,
               m.name AS city, m.state_code, m.booking_system, av.seat_limit, av.seats_left
          FROM sessions s JOIN metros m ON m.id = s.metro_id JOIN session_availability av ON av.session_id = s.id
         WHERE s.slug NOT LIKE 'nbc-test-%' AND s.slug NOT LIKE 'nbc-dbl-%' AND s.status = 'scheduled'
           AND EXISTS (SELECT 1 FROM session_products sp WHERE sp.session_id = s.id AND sp.is_offered)"""
    upcoming = db.fetch_one(base + """ AND s.is_published AND m.booking_system = 'engine' AND av.seats_left > 0
           AND s.starts_at BETWEEN now() + interval '10 days' AND now() + interval '45 days'
         ORDER BY (s.delivery_mode = 'blended') DESC, s.starts_at LIMIT 1""")
    past = db.fetch_one(base + """ AND av.seats_left > 0 AND s.starts_at BETWEEN now() - interval '40 days' AND now() - interval '3 days'
           AND (CAST(:fam AS smallint) IS NULL OR s.course_family_id <> CAST(:fam AS smallint))
         ORDER BY s.starts_at DESC LIMIT 1""", fam=upcoming["course_family_id"] if upcoming else None)
    full = db.fetch_one(base + """ AND s.is_published AND av.seats_left = 0 AND s.starts_at > now() + interval '2 days'
           AND s.waitlist_limit > (SELECT coalesce(sum(party_size), 0) FROM waitlist_entries w
                                    WHERE w.session_id = s.id AND w.status IN ('waiting', 'offered'))
         ORDER BY s.starts_at LIMIT 1""")
    made = 0
    for c, kind in ((upcoming, "seat"), (past, "seat"), (full, "wait")):
        if not c:
            continue
        with db.transaction() as conn:
            f = _Student(conn, c, user_id, kit, lam, disputes_left=0)
            if kind == "wait":
                f._wait(max_party=1)
            else:
                f._single("web")
        made += 1
    return made


def sign_ins() -> list[dict]:
    """The demo sign-ins with what each can show (for the Test data page). Instructors: the test instructor with the
    most upcoming classes who also asked for open classes, and one with a helper class."""
    rows = [{"who": name, "email": email, "shows": shows,
             "ok": bool(db.fetch_value("SELECT 1 FROM user_accounts WHERE email = :e AND status = 'active'", e=email))}
            for _, email, name, shows in STAFF]
    rows.append({"who": "Demo Student", "email": STUDENT, "shows": "My classes, a kit on its way, a waiting list",
                 "ok": bool(db.fetch_value("SELECT 1 FROM user_accounts WHERE email = :e AND status = 'active'",
                                           e=STUDENT))})
    lead = _lead_instructor()
    helper = db.fetch_one("""
        SELECT a.email FROM assignments x JOIN instructors i ON i.id = x.instructor_id
          JOIN user_accounts a ON a.id = i.user_account_id JOIN sessions s ON s.id = x.session_id
         WHERE a.email LIKE :d AND a.status = 'active' AND x.role = 'co' AND x.status = 'assigned' AND s.starts_at > now()
         ORDER BY s.starts_at LIMIT 1""", d="%@" + INSTRUCTOR_DOMAIN)
    if lead:
        rows.append({"who": "Instructor", "email": lead["email"], "ok": True,
                     "shows": "Classes, open classes to request, requests, pay"})
    if helper:
        rows.append({"who": "Helper instructor", "email": helper["email"], "ok": True,
                     "shows": "A helper class won from a request"})
    return rows


def remove(user_id: int) -> dict:
    """Take the demo roles back, switch the demo accounts off and delete the demo student's bookings."""
    why = refused()
    if why:
        raise TestDataError(why)
    emails = [e for _, e, _, _ in STAFF] + [STUDENT]
    with db.transaction() as conn:
        ids = conn.execute(text("SELECT id FROM user_accounts WHERE email = ANY(:e)"), {"e": emails}).scalars().all()
        if ids:
            conn.execute(text("""UPDATE user_roles SET revoked_at = now(), revoked_by_user_id = :by
                                  WHERE user_account_id = ANY(:ids) AND revoked_at IS NULL
                                    AND role_code NOT IN ('user', 'student')"""), {"ids": ids, "by": user_id})
            conn.execute(text("DELETE FROM user_identities WHERE user_account_id = ANY(:ids)"), {"ids": ids})
            conn.execute(text("UPDATE user_accounts SET status = 'deactivated' WHERE id = ANY(:ids)"), {"ids": ids})
        _audit(conn, "test_data.demo_remove", {"accounts": len(ids)})
    return {"accounts": len(ids)}
