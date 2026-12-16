"""Double-booking practice set for one test instructor (test site only; Superadmin → Test data).

Kim's desk (12/17) asked to confirm the engine blocks instructor double booking. On the test site nobody can assign an
instructor by hand (leads come from Airtable, choices from the Ops Hub's API), so this makes a small set of practice
classes around one test instructor, in a city they teach in and a course they're certified for, at a site from the
schedule but in two practice rooms of its own:

  Day 1  A  9:00-13:00   room 1   the instructor teaches it (lead)
         B  11:00-15:00  room 2   open for requests, overlaps A: they can't see it in Open classes or request it
         C  13:00-17:00  room 1   open for requests, starts as A ends: they can request it (back to back is fine)
  Day 2  E  9:00-13:00   room 1   they requested it and NBC chose them (waiting for Airtable)
         F  10:00-14:00  room 2   they requested it too, but NBC can't choose them: already chosen for E then

The page's "Try" buttons ask the database to do what a double booking would need (give them class B, choose them for
class F) and show what it says; nothing is kept. The classes' web addresses start with `nbc-dbl-`; "Remove" deletes
them, their offers, requests, assignment and the two practice rooms. Nothing is sent to GHL: the test instructors'
@instructors.example.test addresses are never sent anywhere.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

from . import db
from .testdata import INSTRUCTOR_DOMAIN, TestDataError, _audit, refused

PREFIX = "nbc-dbl-"
ROOM = "Practice room (double booking) "
#        key  day hour hours room  what
PLAN = (("A", 0, 9, 4, 1, "assigned"),
        ("B", 0, 11, 4, 2, "open"),
        ("C", 0, 13, 4, 1, "open"),
        ("E", 1, 9, 4, 1, "chosen"),
        ("F", 1, 10, 4, 2, "requested"))
SAYS = {"A": "They teach it (lead instructor): it's on their My classes.",
        "B": "Overlaps class A. Not in their Open classes, and the database refuses giving it to them.",
        "C": "Starts when class A ends. In their Open classes: back to back is allowed.",
        "E": "They requested it and NBC chose them (waiting for Airtable): Chosen on their Open classes page.",
        "F": "They requested it too (overlaps E). NBC can't choose them for it: they're already chosen for E then."}


def _instructor(conn: Connection, who: str) -> dict:
    who = (who or "").strip()
    if len(who) < 3:
        raise TestDataError("Type a test instructor's name or sign-in email (at least 3 letters).")
    rows = conn.execute(text("""
        SELECT i.id, coalesce(i.full_name, i.first_name || ' ' || i.last_name) AS name, a.email,
               i.home_metro_id, i.hub_metro_id
          FROM instructors i JOIN user_accounts a ON a.id = i.user_account_id
         WHERE a.email LIKE :d AND a.status = 'active' AND i.status = 'active' AND i.source_deleted_at IS NULL
           AND (lower(a.email) = lower(:w) OR coalesce(i.full_name, i.first_name || ' ' || i.last_name) ILIKE '%' || :w || '%')
         ORDER BY 2 LIMIT 6
    """), {"d": "%@" + INSTRUCTOR_DOMAIN, "w": who}).mappings().all()
    if not rows:
        raise TestDataError(f"No active test instructor account matches “{who}”. Search Users for {INSTRUCTOR_DOMAIN}.")
    exact = [r for r in rows if r["name"].lower() == who.lower() or r["email"].lower() == who.lower()]
    if len(exact) == 1:
        return dict(exact[0])
    if len(rows) > 1:
        raise TestDataError("More than one test instructor matches: " + ", ".join(r["name"] for r in rows)
                            + ". Type the full name or the sign-in email.")
    return dict(rows[0])


def _where(conn: Connection, inst: dict) -> dict:
    """A class from the schedule in a city they teach in, for a course they're certified to teach, to copy the
    site, course and prices from."""
    t = conn.execute(text("""
        SELECT s.id, s.metro_id, s.site_id, s.course_family_id, s.delivery_mode, s.time_zone, s.one_instructor_max,
               cf.name AS course_name, si.name AS site_name, m.name AS city_name,
               (SELECT max(c.expires_on) FROM instructor_certs c JOIN cert_type_course_families ct ON ct.cert_type = c.cert_type
                 WHERE c.instructor_id = :i AND ct.course_family_id = s.course_family_id) AS cert_until
          FROM sessions s JOIN metros m ON m.id = s.metro_id JOIN sites si ON si.id = s.site_id
          JOIN course_families cf ON cf.id = s.course_family_id
         WHERE s.status = 'scheduled' AND s.slug NOT LIKE 'nbc-%' AND s.room_id IS NOT NULL AND s.delivery_mode <> 'virtual'
           AND (s.metro_id = :home OR s.metro_id = :hub
                OR EXISTS (SELECT 1 FROM instructor_metros im WHERE im.instructor_id = :i AND im.metro_id = s.metro_id))
           AND EXISTS (SELECT 1 FROM instructor_certs c JOIN cert_type_course_families ct ON ct.cert_type = c.cert_type
                        WHERE c.instructor_id = :i AND ct.course_family_id = s.course_family_id
                          AND c.expires_on >= current_date + 100)
           AND EXISTS (SELECT 1 FROM session_products sp WHERE sp.session_id = s.id AND sp.is_offered)
         ORDER BY s.metro_id = :home DESC, s.starts_at > now() DESC, s.starts_at
         LIMIT 1
    """), {"i": inst["id"], "home": inst["home_metro_id"], "hub": inst["hub_metro_id"]}).mappings().first()
    if not t:
        ok = ", ".join(_who_qualifies(conn)) or "none found"
        raise TestDataError(f"{inst['name']} has no class on the schedule to copy: they need a city they teach in that "
                            "has classes, and an instructor certification for its course current for the next 100 days. "
                            f"Test instructors who have both: {ok}.")
    return dict(t)


def _who_qualifies(conn: Connection, n: int = 6) -> list[str]:
    return list(conn.execute(text("""
        SELECT coalesce(i.full_name, i.first_name || ' ' || i.last_name)
          FROM instructors i JOIN user_accounts a ON a.id = i.user_account_id
         WHERE a.email LIKE :d AND a.status = 'active' AND i.status = 'active' AND i.source_deleted_at IS NULL
           AND EXISTS (SELECT 1 FROM sessions s
                        JOIN instructor_certs c ON c.instructor_id = i.id AND c.expires_on >= current_date + 100
                        JOIN cert_type_course_families ct ON ct.cert_type = c.cert_type
                                                         AND ct.course_family_id = s.course_family_id
                        WHERE s.status = 'scheduled' AND s.slug NOT LIKE 'nbc-%' AND s.room_id IS NOT NULL
                          AND s.delivery_mode <> 'virtual'
                          AND (s.metro_id = i.home_metro_id OR s.metro_id = i.hub_metro_id
                               OR EXISTS (SELECT 1 FROM instructor_metros im
                                           WHERE im.instructor_id = i.id AND im.metro_id = s.metro_id)))
         ORDER BY 1 LIMIT :n
    """), {"d": "%@" + INSTRUCTOR_DOMAIN, "n": n}).scalars())


def _free_days(conn: Connection, inst_id: int, tz: ZoneInfo) -> date:
    """The first of two days in a row, 3+ weeks out, with nothing on their calendar (classes, requests, time off)."""
    start = datetime.now(tz).date() + timedelta(days=21)
    for k in range(60):
        d = start + timedelta(days=k)
        lo, hi = datetime.combine(d, time(0), tz), datetime.combine(d + timedelta(days=2), time(0), tz)
        busy = conn.execute(text("""
            SELECT EXISTS (SELECT 1 FROM assignments a WHERE a.instructor_id = :i AND a.status = 'assigned'
                             AND a.session_range && tstzrange(:lo, :hi))
                OR EXISTS (SELECT 1 FROM class_offer_requests r JOIN class_offers o ON o.id = r.class_offer_id
                             JOIN sessions s ON s.id = o.session_id
                            WHERE r.instructor_id = :i AND r.status IN ('pending', 'chosen')
                              AND s.time_range && tstzrange(:lo, :hi))
                OR EXISTS (SELECT 1 FROM time_off t WHERE t.instructor_id = :i AND t.during && tstzrange(:lo, :hi))
        """), {"i": inst_id, "lo": lo, "hi": hi}).scalar()
        if not busy:
            return d
    raise TestDataError("No two free days in a row in the next three months for this instructor.")


def _remove(conn: Connection) -> int:
    ids = [r for (r,) in conn.execute(text("SELECT id FROM sessions WHERE slug LIKE :p"), {"p": PREFIX + "%"})]
    if ids:
        conn.execute(text("""UPDATE class_offers SET status = 'cancelled', closed_at = coalesce(closed_at, now()),
                                    chosen_request_id = NULL WHERE session_id = ANY(:s)"""), {"s": ids})
        conn.execute(text("""DELETE FROM class_offer_requests WHERE class_offer_id IN
                               (SELECT id FROM class_offers WHERE session_id = ANY(:s))"""), {"s": ids})
        conn.execute(text("DELETE FROM class_offers WHERE session_id = ANY(:s)"), {"s": ids})
        conn.execute(text("DELETE FROM pay_records WHERE session_id = ANY(:s)"), {"s": ids})
        conn.execute(text("DELETE FROM instructor_requests WHERE assignment_id IN (SELECT id FROM assignments WHERE session_id = ANY(:s))"),
                     {"s": ids})
        conn.execute(text("DELETE FROM assignments WHERE session_id = ANY(:s)"), {"s": ids})
        conn.execute(text("DELETE FROM sessions WHERE id = ANY(:s)"), {"s": ids})
    conn.execute(text("""DELETE FROM rooms r WHERE r.name LIKE :n
                          AND NOT EXISTS (SELECT 1 FROM sessions s WHERE s.room_id = r.id)"""), {"n": ROOM + "%"})
    return len(ids)


def load(user_id: int, who: str) -> dict:
    """Remove any earlier set, then make one around the test instructor named `who`."""
    why = refused()
    if why:
        raise TestDataError(why)
    with db.transaction() as conn:
        removed = _remove(conn)
        inst = _instructor(conn, who)
        t = _where(conn, inst)
        tz = ZoneInfo(t["time_zone"])
        day1 = _free_days(conn, inst["id"], tz)
        size = t["one_instructor_max"]
        rooms = {n: conn.execute(text("""
            INSERT INTO rooms (site_id, name, max_student_count) VALUES (:site, :name, :n) RETURNING id
        """), {"site": t["site_id"], "name": f"{ROOM}{n}", "n": size}).scalar_one() for n in (1, 2)}
        rate = conn.execute(text("""SELECT rate_cents FROM rate_card WHERE course_family_id = :f AND role = 'lead'
                                     AND effective @> current_date"""), {"f": t["course_family_id"]}).scalar() or 0
        made = {}
        for key, day, hour, hours, room, what in PLAN:
            st = datetime.combine(day1 + timedelta(days=day), time(hour), tz)
            sid, pid = conn.execute(text("""
                INSERT INTO sessions (metro_id, site_id, room_id, course_family_id, delivery_mode, starts_at, ends_at,
                                      time_zone, slug, status, is_published, one_instructor_max, room_max_student_count,
                                      capacity)
                VALUES (:m, :site, :room, :f, :dm, :st, :en, :tz, :slug, 'scheduled', true, :n, :n, :n)
                RETURNING id, public_id
            """), {"m": t["metro_id"], "site": t["site_id"], "room": rooms[room], "f": t["course_family_id"],
                   "dm": t["delivery_mode"], "st": st, "en": st + timedelta(hours=hours), "tz": t["time_zone"],
                   "slug": f"{PREFIX}{key.lower()}-{uuid.uuid4().hex[:6]}", "n": size}).one()
            conn.execute(text("""
                INSERT INTO session_products (session_id, product_id, course_family_id, delivery_mode, price_cents)
                SELECT :s, product_id, course_family_id, delivery_mode, price_cents
                  FROM session_products WHERE session_id = :t AND is_offered
            """), {"s": sid, "t": t["id"]})
            made[key] = {"id": sid, "public_id": str(pid), "starts_at": st, "ends_at": st + timedelta(hours=hours)}
            if what == "assigned":
                conn.execute(text("""INSERT INTO assignments (session_id, instructor_id, role, source, rate_cents,
                                                              awarded_by_user_id)
                                     VALUES (:s, :i, 'lead', 'console', :rate, :u)"""),
                             {"s": sid, "i": inst["id"], "rate": rate, "u": user_id})
                continue
            oid = conn.execute(text("""INSERT INTO class_offers (session_id, role, rate_cents) VALUES (:s, 'lead', :rate)
                                       RETURNING id"""), {"s": sid, "rate": rate}).scalar_one()
            made[key]["offer_id"] = oid
            if what in ("chosen", "requested"):
                rid = conn.execute(text("""INSERT INTO class_offer_requests (class_offer_id, instructor_id)
                                           VALUES (:o, :i) RETURNING id"""), {"o": oid, "i": inst["id"]}).scalar_one()
                made[key]["request_id"] = rid
            if what == "chosen":
                conn.execute(text("""UPDATE class_offers SET status = 'chosen', chosen_request_id = :r,
                                            chosen_by_user_id = :u, chosen_at = now() WHERE id = :o"""),
                             {"o": oid, "r": made[key]["request_id"], "u": user_id})
                conn.execute(text("UPDATE class_offer_requests SET status = 'chosen' WHERE id = :r"),
                             {"r": made[key]["request_id"]})
        _audit(conn, "test_data.double_booking", {"instructor": inst["name"], "classes": len(made),
                                                  "removed_before": removed})
    return {"instructor": inst["name"], "email": inst["email"], "city": t["city_name"], "site": t["site_name"],
            "course": t["course_name"], "day": day1, "classes": len(made)}


def remove(user_id: int) -> int:
    why = refused()
    if why:
        raise TestDataError(why)
    with db.transaction() as conn:
        n = _remove(conn)
        _audit(conn, "test_data.double_booking_remove", {"classes": n})
    return n


def summary() -> dict | None:
    """The loaded set, for the Test data page: who, and each class with its state and what it shows."""
    rows = db.fetch_all("""
        SELECT s.id, s.public_id, s.slug, s.starts_at, s.ends_at, s.time_zone, si.name AS site_name, r.name AS room,
               m.name AS city_name, cf.name AS course_name, o.status AS offer_status,
               (SELECT coalesce(i.full_name, i.first_name || ' ' || i.last_name) FROM assignments a
                  JOIN instructors i ON i.id = a.instructor_id WHERE a.session_id = s.id AND a.status = 'assigned' LIMIT 1) AS teacher
          FROM sessions s JOIN sites si ON si.id = s.site_id JOIN rooms r ON r.id = s.room_id
          JOIN metros m ON m.id = s.metro_id JOIN course_families cf ON cf.id = s.course_family_id
          LEFT JOIN class_offers o ON o.session_id = s.id AND o.role = 'lead' AND o.status IN ('open', 'chosen')
         WHERE s.slug LIKE :p ORDER BY s.starts_at, s.slug
    """, p=PREFIX + "%")
    if not rows:
        return None
    who = db.fetch_one("""
        SELECT coalesce(i.full_name, i.first_name || ' ' || i.last_name) AS name, a.email
          FROM class_offer_requests q JOIN class_offers o ON o.id = q.class_offer_id
          JOIN sessions s ON s.id = o.session_id JOIN instructors i ON i.id = q.instructor_id
          JOIN user_accounts a ON a.id = i.user_account_id
         WHERE s.slug LIKE :p LIMIT 1
    """, p=PREFIX + "%")
    for r in rows:
        r["key"] = r["slug"][len(PREFIX)].upper()
        r["says"] = SAYS.get(r["key"], "")
    return {"who": who, "classes": rows}


def try_it(what: str) -> tuple[bool, str]:
    """Ask the database to double-book the instructor; nothing is kept. Returns (refused?, what it said)."""
    if refused():
        raise TestDataError(refused())
    s = summary()
    if not s or not s["who"]:
        raise TestDataError("Make the double-booking set first.")
    by_key = {c["key"]: c for c in s["classes"]}
    conn_ctx = db.engine().connect()
    with conn_ctx as conn:
        tx = conn.begin()
        try:
            inst = conn.execute(text("""SELECT i.id FROM instructors i JOIN user_accounts a ON a.id = i.user_account_id
                                         WHERE a.email = :e"""), {"e": s["who"]["email"]}).scalar_one()
            if what == "assign_b":
                conn.execute(text("""INSERT INTO assignments (session_id, instructor_id, role, source)
                                     VALUES (:s, :i, 'lead', 'airtable')"""), {"s": by_key["B"]["id"], "i": inst})
            elif what == "request_b":
                oid = conn.execute(text("SELECT id FROM class_offers WHERE session_id = :s AND status = 'open'"),
                                   {"s": by_key["B"]["id"]}).scalar_one()
                conn.execute(text("INSERT INTO class_offer_requests (class_offer_id, instructor_id) VALUES (:o, :i)"),
                             {"o": oid, "i": inst})
            elif what == "choose_f":
                o = conn.execute(text("""SELECT o.id, q.id AS rid FROM class_offers o
                                           JOIN class_offer_requests q ON q.class_offer_id = o.id AND q.instructor_id = :i
                                          WHERE o.session_id = :s AND o.status = 'open'"""),
                                 {"s": by_key["F"]["id"], "i": inst}).mappings().one()
                chooser = conn.execute(text("SELECT chosen_by_user_id FROM class_offers WHERE session_id = :s"),
                                       {"s": by_key["E"]["id"]}).scalar()
                conn.execute(text("""UPDATE class_offers SET status = 'chosen', chosen_request_id = :r,
                                            chosen_by_user_id = :u, chosen_at = now() WHERE id = :o"""),
                             {"o": o["id"], "r": o["rid"], "u": chooser})
            else:
                raise TestDataError("Unknown try.")
        except DBAPIError as exc:
            tx.rollback()
            said = str(getattr(exc, "orig", exc)).split("\n")[0]
            if "assignments_no_instructor_clash" in said:
                said = "They already teach another class at that time (the database's no-overlap rule refused it)."
            return True, said
        tx.rollback()                     # never kept, even if the database allowed it
    return False, "The database allowed it (nothing was kept). That would be a double booking: tell the developer."
