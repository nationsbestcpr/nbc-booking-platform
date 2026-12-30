"""Testing accounts for the team (test site only, never the live site).

Bre, Jennifer, Celine and Christopher each get a student account of their own, already holding one of everything a
student can try, so nobody uses up someone else's example:

  * a class to move to another date or turn into credit;
  * a second class (to turn into credit, or to ask the office for a refund);
  * a finished class with its certificate link;
  * a seat in a cancelled class ("Pick a new class");
  * a place on a waiting list, with a saved test card;
  * a credit code to spend on a new booking;
  * a class whose date changed, waiting for them to accept the new one (the Accept link is on Test data);
  * a company code they are the contact for (their page lists who used its seats).

The team also gets password sign-ins for the demo instructors (one with classes and requests, one with a class to
confirm within 5 days, one helper) and the demo student and staff, so each feature can be tried as that person
without "View as". Every one of these uses the SUPERADMIN_PASSWORD, like the team's own staff sign-ins.

Addresses are @students.example.test (outbox.PRACTICE_DOMAINS), so nothing is ever emailed, texted or sent to
GHL or Stripe for them, except Christopher's (12/29): his three accounts use his real inboxes (REAL_EMAILS), so
each step he tries sends its email through GHL (the test site's GHL is Sandbox 2). Their bookings are still
practice money: refunds and waiting-list charges on them never reach Stripe (checkout._practice_payment,
waitlist's pm_practice_ cards). Classes are the real schedule from Airtable; "Remove the practice bookings" on Test
data removes the practice-address bookings.
"""

from __future__ import annotations

import os
from datetime import date, timedelta

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from . import db
from .practice import DOMAIN, KIT, LAMCARD, PRACTICE, _addon
from .testdata import INSTRUCTOR_DOMAIN, TEAM_PASSWORD_SECRET, TestDataError, _audit, refused

TEAM = [  # key, first name
    ("bre", "Bre"), ("jennifer", "Jennifer"), ("celine", "Celine"), ("christopher", "Christopher"),
]
LAST = "Tester"
CERTIFICATE = "https://www.redcross.org/take-a-class/digital-certificate"
CHANGE_NOTE = f"{PRACTICE} the class moved to a new date (for testing the Accept link)"


ACCOUNTS = [  # suffix, last name, what it holds (the same-course rule allows one seat per course per email)
    ("student", "Tester", "two classes to move or turn into credit, a credit code, a company code"),
    ("waitlist", "Waitlist", "a waiting-list place with a saved card, a finished class with its certificate"),
    ("changes", "Changes", "a seat in a cancelled class, a class whose date changed (to accept)"),
]


# 12/29: real inboxes for a tester (Gmail delivers name+anything@gmail.com to name@gmail.com).
REAL_EMAILS = {
    "christopher": {"student": "cnmanganti21@gmail.com", "waitlist": "cvmstudioph@gmail.com",
                    "changes": "cnmanganti21+changes@gmail.com"},
}


def email_for(key: str, suffix: str = "student") -> str:
    return REAL_EMAILS.get(key, {}).get(suffix) or f"{key}.{suffix}@{DOMAIN}"


def _password() -> str:
    pw = os.environ.get(TEAM_PASSWORD_SECRET, "").strip().strip("'\"")
    if len(pw) < 12:
        raise TestDataError(f"{TEAM_PASSWORD_SECRET} isn't set (or is shorter than 12 characters) in this site's Secrets.")
    return pw


def _sign_in(conn, uid: int, email: str, hashed: str) -> None:
    conn.execute(text("""
        INSERT INTO user_identities (user_account_id, provider, subject, password_hash, password_changed_at)
        VALUES (:u, 'password', lower(:e), :h, now())
        ON CONFLICT (user_account_id, provider) DO UPDATE
           SET password_hash = EXCLUDED.password_hash, password_changed_at = now(), failed_attempts = 0,
               locked_until = NULL
    """), {"u": uid, "e": email, "h": hashed})


# --- Picking classes ---------------------------------------------------------------------------------------------

_BASE = """
    SELECT s.id, s.public_id, s.starts_at, s.ends_at, s.status, s.delivery_mode, s.course_family_id, s.metro_id,
           m.name AS city, m.state_code, m.booking_system, av.seat_limit, av.seats_left
      FROM sessions s JOIN metros m ON m.id = s.metro_id JOIN session_availability av ON av.session_id = s.id
     WHERE s.slug NOT LIKE 'nbc-test-%' AND s.slug NOT LIKE 'nbc-dbl-%' AND s.slug NOT LIKE 'nbc-wl-%'
       AND EXISTS (SELECT 1 FROM session_products sp WHERE sp.session_id = s.id AND sp.is_offered)"""


_STUDENT_COURSES = " AND s.course_family_id IN (SELECT id FROM course_families WHERE code <> 'IT')"


def _movable(skip: list[int], salt: str, avoid: list[int]) -> dict | None:
    """An upcoming class on sale with another class of the same course nearby to move to."""
    return db.fetch_one(_BASE + _STUDENT_COURSES + """
       AND s.status = 'scheduled' AND s.is_published AND m.booking_system = 'engine' AND av.seats_left > 1
       AND s.starts_at BETWEEN now() + interval '10 days' AND now() + interval '40 days'
       AND NOT (s.id = ANY(:skip)) AND NOT (s.course_family_id = ANY(:avoid))
       AND EXISTS (SELECT 1 FROM sessions o JOIN session_availability oa ON oa.session_id = o.id
                    WHERE o.metro_id = s.metro_id AND o.course_family_id = s.course_family_id AND o.id <> s.id
                      AND o.delivery_mode = s.delivery_mode AND o.status = 'scheduled' AND o.is_published
                      AND oa.seats_left > 0 AND o.starts_at BETWEEN now() + interval '2 days' AND now() + interval '60 days')
     ORDER BY md5(CAST(s.id AS text) || :salt) LIMIT 1""", skip=skip or [0], salt=salt, avoid=avoid or [0])


def _past(salt: str, avoid: list[int]) -> dict | None:
    return db.fetch_one(_BASE + _STUDENT_COURSES + """
       AND s.status IN ('scheduled', 'completed') AND av.seats_left > 0 AND NOT (s.course_family_id = ANY(:avoid))
       AND s.starts_at BETWEEN now() - interval '40 days' AND now() - interval '3 days'
     ORDER BY md5(CAST(s.id AS text) || :salt) LIMIT 1""", salt=salt, avoid=avoid or [0])


def _cancelled(avoid: list[int] | None = None) -> dict | None:
    """An upcoming cancelled class (its products may no longer be on offer once it's cancelled), of a course the
    account doesn't hold a seat in."""
    q = _BASE.replace("AND sp.is_offered", "") + _STUDENT_COURSES + """
       AND s.status = 'cancelled' AND s.starts_at > now() + interval '1 day' AND NOT (s.course_family_id = ANY(:avoid))
     ORDER BY s.starts_at LIMIT 1"""
    return (db.fetch_one(q, avoid=avoid or [0])                  # a real one from the schedule, else the test set's
            or db.fetch_one(q.replace("s.slug NOT LIKE 'nbc-test-%' AND", ""), avoid=avoid or [0]))


def _full(user_id: int, avoid: list[int] | None = None) -> dict | None:
    """A full class with room on its waiting list; failing that, a class nearly full is filled up with practice
    students (seats it actually has free, sold the way the practice bookings are) so it has a waiting list."""
    full = db.fetch_one(_BASE + _STUDENT_COURSES + """
       AND s.status = 'scheduled' AND s.is_published AND av.seats_left = 0 AND s.starts_at > now() + interval '3 days'
       AND NOT (s.course_family_id = ANY(:avoid))
       AND s.waitlist_limit >= (SELECT coalesce(sum(party_size), 0) FROM waitlist_entries w
                                 WHERE w.session_id = s.id AND w.status IN ('waiting', 'offered')) + 4
     ORDER BY s.starts_at LIMIT 1""", avoid=avoid or [0])
    if full:
        return full
    almost = db.fetch_one(_BASE + _STUDENT_COURSES + """
       AND s.status = 'scheduled' AND s.is_published AND m.booking_system = 'engine'
       AND av.seats_left BETWEEN 1 AND 20 AND s.waitlist_limit >= 4
       AND s.starts_at BETWEEN now() + interval '7 days' AND now() + interval '45 days'
       AND NOT EXISTS (SELECT 1 FROM waitlist_entries w WHERE w.session_id = s.id AND w.status IN ('waiting', 'offered'))
       AND NOT (s.course_family_id = ANY(:avoid))
     ORDER BY av.seats_left, s.starts_at LIMIT 1""", avoid=avoid or [0])
    if not almost:
        return None
    from .practice import _Filler
    try:
        with db.transaction() as conn:
            kit, lam = _addon(conn, KIT, user_id), _addon(conn, LAMCARD, user_id)
        with db.transaction() as conn:
            f = _Filler(conn, almost, user_id, kit, lam, disputes_left=0)
            for _ in range(int(almost["seats_left"])):
                f._single("web")
    except DBAPIError:
        return None
    return db.fetch_one(_BASE + " AND s.id = :i", i=almost["id"])


def _change_pair(avoid: list[int]) -> tuple[dict, dict] | None:
    """Two classes of the same course and kind in one city, the second later, where the second offers everything
    the first does: the first is 'changed' to the second."""
    row = db.fetch_one("""
        SELECT a.public_id AS a, b.public_id AS b
          FROM sessions a JOIN session_availability aa ON aa.session_id = a.id JOIN metros m ON m.id = a.metro_id
          JOIN sessions b ON b.metro_id = a.metro_id AND b.course_family_id = a.course_family_id
                         AND b.delivery_mode = a.delivery_mode AND b.id <> a.id AND b.starts_at > a.starts_at
          JOIN session_availability ba ON ba.session_id = b.id
         WHERE a.status = 'scheduled' AND a.is_published AND b.status = 'scheduled' AND b.is_published
           AND m.booking_system = 'engine' AND aa.seats_left >= 4 AND ba.seats_left >= 4
           AND a.slug NOT LIKE 'nbc-%' AND b.slug NOT LIKE 'nbc-%' AND NOT (a.course_family_id = ANY(:avoid))
           AND a.course_family_id IN (SELECT id FROM course_families WHERE code <> 'IT')
           AND a.starts_at BETWEEN now() + interval '12 days' AND now() + interval '40 days'
           AND b.starts_at < a.starts_at + interval '30 days'
           AND EXISTS (SELECT 1 FROM session_products sp WHERE sp.session_id = a.id AND sp.is_offered)
           AND NOT EXISTS (SELECT 1 FROM session_products sp WHERE sp.session_id = a.id AND sp.is_offered
                             AND NOT EXISTS (SELECT 1 FROM session_products bp WHERE bp.session_id = b.id
                                               AND bp.product_id = sp.product_id AND bp.is_offered))
           AND NOT EXISTS (SELECT 1 FROM registrations r WHERE r.session_id = a.id
                             AND r.status IN ('confirmed', 'awaiting_payment', 'displaced')
                             AND NOT EXISTS (SELECT 1 FROM session_products bp WHERE bp.session_id = b.id
                                               AND bp.product_id = r.product_id))
         ORDER BY a.starts_at, b.starts_at LIMIT 1""", avoid=avoid or [0])
    if not row:
        return None
    one = lambda pid: db.fetch_one(_BASE + " AND s.public_id = CAST(:p AS uuid)", p=str(pid))   # noqa: E731
    return one(row["a"]), one(row["b"])


def _existing_change() -> dict | None:
    """The class change made for testing earlier, if its class is still ahead."""
    return db.fetch_one("""
        SELECT cc.id, fs.public_id AS a, ts.public_id AS b FROM class_changes cc
          JOIN sessions fs ON fs.id = cc.from_session_id JOIN sessions ts ON ts.id = cc.to_session_id
         WHERE cc.note = :n AND fs.starts_at > now() + interval '2 days' AND fs.status = 'scheduled'
         ORDER BY cc.id DESC LIMIT 1""", n=CHANGE_NOTE)


# --- Booking a tester -----------------------------------------------------------------------------------------

def _filler_for(first: str, last: str, email: str):
    from .demo import _Student

    phone = f"+155555501{sum(map(ord, email)) % 100:02d}"      # 555-01xx: reserved for fiction

    class _Tester(_Student):
        def _who(self):
            return (first, last, email, phone)

        def _addon_roll(self) -> float:
            return 1.0                       # no add-ons: keeps their bookings simple

    return _Tester


def _book(Tester, c: dict, user_id: int, kind: str, *, products: set[int] | None = None) -> int | None:
    """One seat ('seat', 'displaced') or a waiting-list place ('wait'). Returns the registration (or entry) id."""
    with db.transaction() as conn:
        kit, lam = _addon(conn, KIT, user_id), _addon(conn, LAMCARD, user_id)
    try:
        with db.transaction() as conn:
            f = Tester(conn, c, user_id, kit, lam, disputes_left=0)
            if not f.products:                   # a cancelled class's products are no longer on offer
                f.products = [dict(p) for p in conn.execute(text(
                    "SELECT product_id, price_cents FROM session_products WHERE session_id = :s ORDER BY price_cents"),
                    {"s": c["id"]}).mappings()]
            if products is not None:
                f.products = [p for p in f.products if p["product_id"] in products] or f.products
            if kind == "wait":
                f._wait(max_party=1)
                return conn.execute(text("SELECT max(id) FROM waitlist_entries WHERE session_id = :s AND email = :e"),
                                    {"s": c["id"], "e": f._who()[2]}).scalar()
            if kind == "displaced":
                return f._seat("displaced")
            f._single("web")
            return conn.execute(text("SELECT max(id) FROM registrations WHERE session_id = :s AND attendee_email = :e"),
                                {"s": c["id"], "e": f._who()[2]}).scalar()
    except DBAPIError:
        return None                          # the database refused it (the class changed meanwhile): skip


def _has(email: str, sql: str, **kw) -> bool:
    return bool(db.fetch_value(sql, e=email, **kw))


def _held(email: str) -> list[int]:
    """Courses this email already holds a seat in (the same-course rule allows one each)."""
    return [r["course_family_id"] for r in db.fetch_all("""
        SELECT DISTINCT s.course_family_id FROM registrations r JOIN sessions s ON s.id = r.session_id
         WHERE r.attendee_email = :e AND r.status IN ('awaiting_payment', 'confirmed', 'completed', 'displaced')
           AND s.starts_at > now() - interval '18 months'""", e=email)]


def _clashing_places(email: str) -> list[int]:
    """Waiting places on a course the account already holds (12/29): the same-course rule would skip them when a seat
    opens, and 'See other dates' could offer nothing, so a top-up replaces them."""
    held = _held(email)
    return [r["id"] for r in db.fetch_all("""
        SELECT w.id FROM waitlist_entries w JOIN sessions s ON s.id = w.session_id
         WHERE w.email = :e AND w.status = 'waiting' AND s.course_family_id = ANY(:h)""", e=email, h=held or [0])]


def _needs_place(email: str) -> bool:
    return bool(_clashing_places(email)) or not _has(
        email, "SELECT 1 FROM waitlist_entries WHERE email = :e AND status IN ('waiting', 'offered')")


def _account(key: str, suffix: str, first: str, last: str, hashed: str) -> tuple[int, str]:
    email = email_for(key, suffix)
    with db.transaction() as conn:
        uid = conn.execute(text("SELECT id FROM user_accounts WHERE email = :e"), {"e": email}).scalar()
        if uid is not None and conn.execute(text("""
                SELECT 1 FROM user_roles WHERE user_account_id = :u AND revoked_at IS NULL
                   AND role_code <> 'student'"""), {"u": uid}).first():
            # A real inbox (REAL_EMAILS) already used by an instructor or Superadmin account: never make it a student.
            raise TestDataError(f"{email} is already an instructor or Superadmin account on this site. Use another "
                                "address for this testing account.")
        if uid is None:
            uid = conn.execute(text("""INSERT INTO user_accounts (email, display_name, status, email_verified_at)
                                       VALUES (:e, :n, 'active', now()) RETURNING id"""),
                               {"e": email, "n": f"{first} {last}"}).scalar_one()
        else:
            conn.execute(text("UPDATE user_accounts SET status = 'active' WHERE id = :u"), {"u": uid})
        conn.execute(text("""INSERT INTO user_roles (user_account_id, role_code)
                             SELECT :u, 'student' WHERE NOT EXISTS (SELECT 1 FROM user_roles WHERE user_account_id = :u
                                                                      AND role_code = 'student' AND revoked_at IS NULL)"""),
                     {"u": uid})
        _sign_in(conn, uid, email, hashed)
    return uid, email


def _student(user_id: int, key: str, first: str, hashed: str) -> list[str]:
    """Two classes to move or turn into credit (one per course), a credit code and a company code."""
    from . import corporate, selfservice
    uid, email = _account(key, "student", first, "Tester", hashed)
    Tester = _filler_for(first, "Tester", email)
    made: list[str] = []
    live = """SELECT count(*) FROM registrations r JOIN sessions s ON s.id = r.session_id
               WHERE r.attendee_email = :e AND r.status = 'confirmed' AND s.status = 'scheduled'
                 AND s.starts_at > now() + interval '2 days'"""
    for n in range(max(0, 2 - int(db.fetch_value(live, e=email) or 0))):
        c = _movable([], key + str(n), _held(email))
        if c and _book(Tester, c, user_id, "seat"):
            made.append("class")
    if not _has(email, """SELECT 1 FROM credit_codes WHERE issued_to_email = :e AND status = 'active'
                            AND expires_at > now()"""):
        amount = db.fetch_value("""SELECT coalesce(max(unit_price_cents), 9500) FROM registrations
                                    WHERE attendee_email = :e""", e=email) or 9500
        with db.transaction() as conn:
            conn.execute(text("""
                INSERT INTO credit_codes (code, amount_cents, balance_cents, issued_to_first_name, issued_to_email, via,
                                          issued_by_user_id, expires_at, livemode)
                VALUES (:c, :a, :a, :f, :e, 'staff', :by, now() + interval '180 days', false)
            """), {"c": selfservice.new_code(), "a": amount, "f": first, "e": email, "by": user_id})
        made.append("credit code")
    if not _has(email, """SELECT 1 FROM corporate_codes cc JOIN user_accounts a ON a.id = cc.poc_user_id
                           WHERE a.email = :e AND cc.voided_at IS NULL"""):
        try:
            corporate.create(company=f"{first}'s Test Company", poc_email=email, poc_first_name=first,
                             poc_last_name="Tester", seats=5, expires_on=date.today() + timedelta(days=120),
                             note=f"{PRACTICE} company code for testing")
            made.append("company code")
        except corporate.CorporateError:
            pass
    with db.transaction() as conn:
        conn.execute(text("SELECT grant_student_role_if_booked(:u)"), {"u": uid})
    return made


def _waitlist(user_id: int, key: str, first: str, hashed: str, full: dict | None) -> list[str]:
    """A waiting-list place with a saved test card, and a finished class (another course) with its certificate."""
    from . import selfservice
    uid, email = _account(key, "waitlist", first, "Waitlist", hashed)
    Tester = _filler_for(first, "Waitlist", email)
    made: list[str] = []
    stale = _clashing_places(email)
    if stale:
        with db.transaction() as conn:
            conn.execute(text("UPDATE waitlist_entries SET status = 'left', status_changed_at = now() WHERE id = ANY(:i)"),
                         {"i": stale})
    if full and not _has(email, "SELECT 1 FROM waitlist_entries WHERE email = :e AND status IN ('waiting', 'offered')"):
        held = _held(email)
        if full["course_family_id"] in held:      # 12/29: never wait on a course the account already holds (the
            full = _full(user_id, held)          # same-course rule would skip the place when a seat opens)
    if full and not _has(email, "SELECT 1 FROM waitlist_entries WHERE email = :e AND status IN ('waiting', 'offered')"):
        wid = _book(Tester, full, user_id, "wait")
        if wid:
            with db.transaction() as conn:
                conn.execute(text("""
                    UPDATE waitlist_entries SET buyer_user_id = :u, saved_card_brand = 'visa', saved_card_last4 = '4242',
                           card_saved_at = now(), card_livemode = false,
                           saved_payment_method_id = 'pm_practice_' || CAST(id AS text),
                           stripe_customer_id = 'cus_practice_' || CAST(id AS text)
                     WHERE id = :w"""), {"u": uid, "w": wid})
            made.append("waiting-list place")
    if not _has(email, "SELECT 1 FROM registrations WHERE attendee_email = :e AND status = 'completed'"):
        c = _past(key, _held(email) + ([full["course_family_id"]] if full else []))
        rid = _book(Tester, c, user_id, "seat") if c else None
        if rid:
            with db.transaction() as conn:
                selfservice.record_certificate(conn, rid, CERTIFICATE)
            made.append("finished class with certificate")
    with db.transaction() as conn:
        conn.execute(text("SELECT grant_student_role_if_booked(:u)"), {"u": uid})
    return made


def _changes(user_id: int, key: str, first: str, hashed: str, cancelled: dict | None,
             change: tuple[dict, dict] | None) -> list[str]:
    """A seat in a cancelled class (to pick a new one) and a seat in a class whose date changed (to accept)."""
    uid, email = _account(key, "changes", first, "Changes", hashed)
    Tester = _filler_for(first, "Changes", email)
    made: list[str] = []
    waiting = _has(email, """SELECT 1 FROM registrations r JOIN class_change_seats cs ON cs.registration_id = r.id
                                JOIN class_changes cc ON cc.id = cs.class_change_id
                               WHERE r.attendee_email = :e AND cc.note = :n AND cs.status = 'waiting'""", n=CHANGE_NOTE)
    if change and not waiting and change[0]["course_family_id"] in _held(email):
        # Used up: they accepted (or kept) the earlier test change, so that seat holds the course. Turn it into credit
        # (on the test site, for this made-up address) so a new changed class can be booked.
        from . import selfservice
        for r in db.fetch_all("""
                SELECT DISTINCT r.id FROM registrations r JOIN class_change_seats cs ON cs.registration_id = r.id
                  JOIN class_changes cc ON cc.id = cs.class_change_id JOIN sessions s ON s.id = r.session_id
                 WHERE r.attendee_email = :e AND cc.note = :n AND cs.status <> 'waiting'
                   AND r.status = 'confirmed' AND s.course_family_id = :f""",
                              e=email, n=CHANGE_NOTE, f=change[0]["course_family_id"]):
            try:
                selfservice.to_credit(r["id"], staff=True, note="Testing account: making room for a new changed class")
            except selfservice.SelfServiceError:
                pass
    if change and not _has(email, """SELECT 1 FROM registrations r JOIN class_change_seats cs ON cs.registration_id = r.id
                                     JOIN class_changes cc ON cc.id = cs.class_change_id
                                    WHERE r.attendee_email = :e AND cc.note = :n AND cs.status = 'waiting'""",
                           n=CHANGE_NOTE) \
            and change[0]["course_family_id"] not in _held(email):
        a, b = change
        offered_b = {r["product_id"] for r in db.fetch_all(
            "SELECT product_id FROM session_products WHERE session_id = :s AND is_offered", s=b["id"])}
        if _book(Tester, a, user_id, "seat", products=offered_b):
            made.append("changed class to accept")
    if not _has(email, "SELECT 1 FROM registrations WHERE attendee_email = :e AND status = 'displaced'"):
        held = _held(email)
        c = cancelled if cancelled and cancelled["course_family_id"] not in held else _cancelled(held)
        if c and _book(Tester, c, user_id, "displaced"):
            made.append("seat in a cancelled class")
    with db.transaction() as conn:
        conn.execute(text("SELECT grant_student_role_if_booked(:u)"), {"u": uid})
    return made


def instructor_picks() -> list[tuple[str, str]]:
    """Demo instructors the team signs in as: classes and requests; a class to confirm within 5 days; a helper; an online
    class (12/31)."""
    from .demo import _lead_instructor
    picks = []
    lead = _lead_instructor()
    if lead:
        picks.append(("Instructor with classes, requests and pay", lead["email"]))
    confirm = db.fetch_one("""
        SELECT a.email FROM assignments x JOIN sessions s ON s.id = x.session_id
          JOIN instructors i ON i.id = x.instructor_id JOIN user_accounts a ON a.id = i.user_account_id
         WHERE a.email LIKE :d AND a.status = 'active' AND x.status = 'assigned' AND x.role = 'lead'
           AND x.confirmed_at IS NULL AND s.status = 'scheduled'
           AND s.starts_at BETWEEN now() + interval '1 day' AND now() + interval '5 days'
         ORDER BY s.starts_at DESC LIMIT 1""", d="%@" + INSTRUCTOR_DOMAIN)
    if confirm:
        picks.append(("Instructor with a class to confirm (or press I can't teach it)", confirm["email"]))
    helper = db.fetch_one("""
        SELECT a.email FROM assignments x JOIN instructors i ON i.id = x.instructor_id
          JOIN user_accounts a ON a.id = i.user_account_id JOIN sessions s ON s.id = x.session_id
         WHERE a.email LIKE :d AND a.status = 'active' AND x.role = 'co' AND x.status = 'assigned' AND s.starts_at > now()
         ORDER BY s.starts_at LIMIT 1""", d="%@" + INSTRUCTOR_DOMAIN)
    if helper:
        picks.append(("Helper instructor", helper["email"]))
    online = db.fetch_one("""
        SELECT a.email FROM assignments x JOIN instructors i ON i.id = x.instructor_id
          JOIN user_accounts a ON a.id = i.user_account_id JOIN sessions s ON s.id = x.session_id
         WHERE a.email LIKE :d AND a.status = 'active' AND x.role = 'lead' AND x.status = 'assigned'
           AND s.delivery_mode = 'virtual' AND s.status = 'scheduled' AND s.starts_at > now()
         ORDER BY s.starts_at LIMIT 1""", d="%@" + INSTRUCTOR_DOMAIN)
    if online and all(online["email"] != e for _, e in picks):
        picks.append(("Instructor with an online class", online["email"]))
    return picks


def _instructors(hashed: str) -> list[dict]:
    out = []
    with db.transaction() as conn:
        for who, email in instructor_picks():
            uid = conn.execute(text("SELECT id FROM user_accounts WHERE email = :e AND status = 'active'"),
                               {"e": email}).scalar()
            if uid:
                _sign_in(conn, uid, email, hashed)
                out.append({"who": who, "email": email})
    return out


def _demo_sign_ins(hashed: str) -> int:
    from .demo import STAFF, STUDENT
    n = 0
    with db.transaction() as conn:
        for email in [e for _, e, _, _ in STAFF] + [STUDENT]:
            uid = conn.execute(text("SELECT id FROM user_accounts WHERE email = :e AND status = 'active'"),
                               {"e": email}).scalar()
            if uid:
                _sign_in(conn, uid, email, hashed)
                n += 1
    return n


def _refunds_waiting(user_id: int, want: int = 8) -> int:
    """Keep some refunds waiting for approval (Payments desk › Refunds), on practice seats ahead."""
    have = db.fetch_value("""SELECT count(*) FROM refunds f JOIN orders o ON o.id = f.order_id
                              WHERE f.status = 'requested' AND o.buyer_email LIKE :d""", d="%@" + DOMAIN) or 0
    if have >= want:
        return 0
    seats = db.fetch_all("""
        SELECT r.id AS rid, r.order_id, p.id AS pay, LEAST(r.amount_paid_cents, 2500 + 500 * (r.id % 8)) AS cents
          FROM registrations r JOIN sessions s ON s.id = r.session_id JOIN orders o ON o.id = r.order_id
          JOIN payments p ON p.order_id = o.id AND p.status = 'succeeded'
         WHERE r.attendee_email LIKE :d AND r.attendee_email NOT LIKE '%.student@%' AND r.status = 'confirmed'
           AND r.amount_paid_cents > 0 AND r.amount_refunded_cents = 0 AND s.starts_at > now() + interval '3 days'
           AND NOT EXISTS (SELECT 1 FROM refunds f WHERE f.order_id = r.order_id)
         ORDER BY md5(CAST(r.id AS text)) LIMIT :n""", d="%@" + DOMAIN, n=want - have)
    with db.transaction() as conn:
        for s in seats:
            conn.execute(text("""
                INSERT INTO refunds (order_id, payment_id, registration_id, amount_cents, reason, source, status,
                                     requires_manager_approval, requested_by_user_id, note)
                VALUES (:o, :p, :r, :a, :why, 'console', 'requested', true, :u, :n)
            """), {"o": s["order_id"], "p": s["pay"], "r": s["rid"], "a": s["cents"], "u": user_id,
                   "why": ("customer_cancel", "goodwill", "duplicate")[s["rid"] % 3],
                   "n": f"{PRACTICE} the student asked for their money back"})
    return len(seats)


def load(user_id: int) -> dict:
    """Make or top up everything above. Safe to run again: only what's missing (or used up) is added."""
    why = refused()
    if why:
        raise TestDataError(why)
    from werkzeug.security import generate_password_hash

    from . import class_changes
    hashed = generate_password_hash(_password())
    need_wait = any(_needs_place(email_for(k, "waitlist")) for k, _ in TEAM)
    full = _full(user_id) if need_wait else None             # only fill a class up when someone needs a place
    cancelled = _cancelled()
    old = _existing_change()
    if old:
        one = lambda pid: db.fetch_one(_BASE + " AND s.public_id = CAST(:p AS uuid)", p=str(pid))   # noqa: E731
        change = (one(old["a"]), one(old["b"]))
    else:
        change = _change_pair([cancelled["course_family_id"]] if cancelled else [])
    testers = []
    for key, first in TEAM:
        made = _student(user_id, key, first, hashed) + _waitlist(user_id, key, first, hashed, full) \
            + _changes(user_id, key, first, hashed, cancelled, change)
        testers.append({"key": key, "made": made})
    if change and any("changed class to accept" in t["made"] for t in testers):
        class_changes.replace(str(change[0]["public_id"]), str(change[1]["public_id"]), "date", CHANGE_NOTE)
    instructors = _instructors(hashed)
    demo = _demo_sign_ins(hashed)
    refunds = _refunds_waiting(user_id)
    result = {"testers": testers, "instructors": instructors, "demo_sign_ins": demo, "refunds_added": refunds}
    with db.transaction() as conn:
        _audit(conn, "test_data.team_testing", {"testers": testers, "instructors": [i["email"] for i in instructors],
                                                "demo_sign_ins": demo, "refunds_added": refunds})
    return result


def accept_link(key: str) -> str | None:
    """A fresh Accept link for the tester's changed class (the real one is emailed; theirs can't be)."""
    from . import class_changes
    row = db.fetch_one("""
        SELECT cs.class_change_id, cs.registration_id FROM class_change_seats cs
          JOIN class_changes cc ON cc.id = cs.class_change_id JOIN registrations r ON r.id = cs.registration_id
         WHERE r.attendee_email = :e AND cc.note = :n AND cs.status = 'waiting'
         ORDER BY cs.class_change_id DESC LIMIT 1""", e=email_for(key, "changes"), n=CHANGE_NOTE)
    if not row:
        return None
    with db.transaction() as conn:
        link = class_changes.new_link(conn, row["class_change_id"], row["registration_id"])
    return link.rsplit("/change/", 1)[-1]      # new_link gives the whole emailed address; the route wants the token


def summary() -> list[dict]:
    """Each tester's three accounts and what they hold now (for the Test data page)."""
    out = []
    for key, first in TEAM:
        r = db.fetch_one("""
            SELECT (SELECT bool_and(status = 'active') FROM user_accounts WHERE email IN (:s, :w, :c)) AS ok,
                   (SELECT count(*) FROM registrations rg JOIN sessions s ON s.id = rg.session_id
                     WHERE rg.attendee_email = :s AND rg.status = 'confirmed' AND s.starts_at > now()) AS upcoming,
                   (SELECT string_agg(code, ', ') FROM credit_codes WHERE issued_to_email = :s AND status = 'active') AS credits,
                   (SELECT string_agg(cc.code, ', ') FROM corporate_codes cc JOIN user_accounts a ON a.id = cc.poc_user_id
                     WHERE a.email = :s AND cc.voided_at IS NULL) AS company,
                   (SELECT count(*) FROM waitlist_entries WHERE email = :w AND status IN ('waiting', 'offered')) AS waiting,
                   (SELECT count(*) FROM registrations WHERE attendee_email = :w AND status = 'completed') AS finished,
                   (SELECT count(*) FROM registrations WHERE attendee_email = :c AND status = 'displaced') AS displaced,
                   (SELECT count(*) FROM class_change_seats cs JOIN registrations rg ON rg.id = cs.registration_id
                     WHERE rg.attendee_email = :c AND cs.status = 'waiting') AS to_accept
        """, s=email_for(key, "student"), w=email_for(key, "waitlist"), c=email_for(key, "changes")) or {}
        out.append({"key": key, "first": first, "emails": {suf: email_for(key, suf) for suf, _, _ in ACCOUNTS}, **r})
    return out
