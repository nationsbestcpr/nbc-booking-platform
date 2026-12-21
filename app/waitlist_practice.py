"""Waiting-list practice set (test site only; Superadmin → Test data → Waiting list).

Shows the 12/21 waiting-list rules on two practice classes, copied from a class on the schedule (same city, site,
course and prices) but in two practice rooms of their own, about three weeks out:

  W  a co-instructor location (room for 8, one instructor's max 4), full, with a waiting list:
       1. Avery Quinn            saved card, waiting
       2. Jordan Blake + Riley Moss, a group of 2, saved card, waiting
       3. Casey Hart             card refused when a seat opened: keeps the place until a new card is saved
       -  Morgan Lane            left the list herself
  N  a one-instructor location (room for 4), full: no waiting list at all

Every address is @students.example.test, so no card is charged and nothing reaches Stripe or GHL. The page's "Try"
buttons free a seat in W (the next person who fits is charged and booked at once), and try what the database
refuses: joining N, and joining W for someone who already has the course within 18 months. Class web addresses
start with `nbc-wl-`; "Remove" deletes the classes, their seats and places, and the practice rooms.
"""

from __future__ import annotations

import uuid
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.engine import Connection

from . import db
from .testdata import TestDataError, _audit, _template, refused

PREFIX = "nbc-wl-"
ROOM = "Practice room (waiting list) "
DOMAIN = "students.example.test"
WAITING = (("Avery", "Quinn", 1, "waiting", 180), ("Jordan", "Blake", 2, "waiting", 120),
           ("Casey", "Hart", 1, "card_declined", 90), ("Morgan", "Lane", 1, "left", 60))
GROUP_FRIEND = ("Riley", "Moss")


def _email(first: str, last: str) -> str:
    return f"wl.{first.lower()}.{last.lower()}.{uuid.uuid4().hex[:4]}@{DOMAIN}"


def _remove(conn: Connection) -> int:
    from .testdata import _REMOVE
    n = conn.execute(text("SELECT count(*) FROM sessions WHERE slug LIKE :p"), {"p": PREFIX + "%"}).scalar_one()
    if n:
        with conn.connection.dbapi_connection.cursor() as cur:
            cur.execute(_REMOVE.format(p=PREFIX).replace("td_", "wl_"))
    conn.execute(text("""DELETE FROM rooms r WHERE r.name LIKE :n
                          AND NOT EXISTS (SELECT 1 FROM sessions s WHERE s.room_id = r.id)"""), {"n": ROOM + "%"})
    return n


def _free_day(conn: Connection, t: dict) -> datetime:
    """A start 3+ weeks out at the template's site, 9 AM class time."""
    tz = ZoneInfo(t["time_zone"])
    return datetime.combine(datetime.now(tz).date() + timedelta(days=21), time(9), tz)


def _class(conn: Connection, t: dict, key: str, starts: datetime, *, one_max: int, room_max: int) -> dict:
    room = conn.execute(text("INSERT INTO rooms (site_id, name, max_student_count) VALUES (:s, :n, :m) RETURNING id"),
                        {"s": t["site_id"], "n": f"{ROOM}{key}", "m": room_max}).scalar_one()
    sid, pid = conn.execute(text("""
        INSERT INTO sessions (metro_id, site_id, room_id, course_family_id, delivery_mode, starts_at, ends_at,
                              time_zone, slug, status, is_published, one_instructor_max, room_max_student_count,
                              capacity)
        VALUES (:m, :site, :room, :f, :dm, :st, :en, :tz, :slug, 'scheduled', true, :one, :rmax, :one)
        RETURNING id, public_id
    """), {"m": t["metro_id"], "site": t["site_id"], "room": room, "f": t["course_family_id"], "dm": t["delivery_mode"],
           "st": starts, "en": starts + (t["ends_at"] - t["starts_at"]), "tz": t["time_zone"],
           "slug": f"{PREFIX}{key.lower()}-{uuid.uuid4().hex[:6]}", "one": one_max, "rmax": room_max}).one()
    conn.execute(text("""
        INSERT INTO session_products (session_id, product_id, course_family_id, delivery_mode, price_cents)
        SELECT :s, product_id, course_family_id, delivery_mode, price_cents FROM session_products
         WHERE session_id = :t AND is_offered
    """), {"s": sid, "t": t["id"]})
    return {"id": sid, "public_id": str(pid)}


def _fill(conn: Connection, s: dict, t: dict, n: int) -> None:
    """n paid practice seats (no money moved: test addresses)."""
    from .integrations.checkout import _person
    p = t["products"][0]
    for i in range(n):
        first, last = ["Blake", "Drew", "Emerson", "Finley"][i % 4], f"Seat{i + 1}"
        email = _email(first, last)
        order = conn.execute(text("""
            INSERT INTO orders (channel, buyer_first_name, buyer_last_name, buyer_email, subtotal_cents, total_cents,
                                amount_paid_cents, livemode, status, paid_at)
            VALUES ('web', :f, :l, :e, :p, :p, :p, false, 'paid', now()) RETURNING id
        """), {"f": first, "l": last, "e": email, "p": p["price_cents"]}).scalar_one()
        conn.execute(text("""
            INSERT INTO registrations (order_id, session_id, product_id, attendee_first_name, attendee_last_name,
                                       attendee_email, unit_price_cents, amount_paid_cents, status, confirmed_at,
                                       person_id)
            VALUES (:o, :s, :p, :f, :l, :e, :price, :price, 'confirmed', now(), :pid)
        """), {"o": order, "s": s["id"], "p": p["product_id"], "f": first, "l": last, "e": email,
               "price": p["price_cents"], "pid": _person(conn, first, last, email, None)})


def _wait(conn: Connection, s: dict, t: dict, first: str, last: str, party: int, status: str, minutes_ago: int) -> None:
    email = _email(first, last)
    entry = conn.execute(text("""
        INSERT INTO waitlist_entries (session_id, preferred_product_id, first_name, last_name, email, phone_e164,
                                      party_size, joined_at, status_changed_at, saved_card_brand, saved_card_last4,
                                      card_saved_at, card_livemode, card_problem)
        VALUES (:s, :p, :f, :l, :e, '+15555550123', :n, now() - make_interval(mins => :m), now(), 'test card',
                CASE WHEN :st = 'card_declined' THEN '0002' ELSE '4242' END, now() - make_interval(mins => :m),
                false, NULL)
        RETURNING id
    """), {"s": s["id"], "p": t["products"][0]["product_id"], "f": first, "l": last, "e": email, "n": party,
           "m": minutes_ago, "st": status}).scalar_one()
    people = [(first, last, email)]
    if party == 2:
        people.append((*GROUP_FRIEND, _email(*GROUP_FRIEND)))
    for i, (pf, pl, pe) in enumerate(people):
        conn.execute(text("""INSERT INTO waitlist_entry_people (waitlist_entry_id, position, first_name, last_name, email)
                             VALUES (:w, :n, :f, :l, :e)"""), {"w": entry, "n": i + 1, "f": pf, "l": pl, "e": pe})
    if status != "waiting":
        conn.execute(text("""UPDATE waitlist_entries SET status = :st, status_changed_at = now(),
                                    card_problem = CASE WHEN :st = 'card_declined'
                                                        THEN 'Your card was declined (practice).' END
                              WHERE id = :w"""), {"st": status, "w": entry})


def load(user_id: int) -> dict:
    """Remove any earlier set, then make the two classes and the waiting list."""
    why = refused()
    if why:
        raise TestDataError(why)
    with db.transaction() as conn:
        removed = _remove(conn)
        t = _template(conn)
        starts = _free_day(conn, t)
        w = _class(conn, t, "W", starts, one_max=4, room_max=8)
        n = _class(conn, t, "N", starts + timedelta(days=1), one_max=4, room_max=4)
        _fill(conn, w, t, 4)
        _fill(conn, n, t, 4)
        for first, last, party, status, mins in WAITING:
            _wait(conn, w, t, first, last, party, status, mins)
        _audit(conn, "test_data.waitlist_practice", {"classes": 2, "removed_before": removed})
    return {"city": t["city_name"], "site": t["site_name"], "course": t["course_name"], "starts": starts}


def remove(user_id: int) -> int:
    why = refused()
    if why:
        raise TestDataError(why)
    with db.transaction() as conn:
        n = _remove(conn)
        _audit(conn, "test_data.waitlist_practice_remove", {"classes": n})
    return n


def summary() -> dict | None:
    """The loaded set for the Test data page: both classes, and W's list with each place's page."""
    classes = db.fetch_all("""
        SELECT s.id, s.public_id, s.slug, s.starts_at, s.time_zone, s.location_type, s.waitlist_limit,
               av.sold_seats, av.seat_limit, av.seats_left, cf.name AS course_name, si.name AS site_name
          FROM sessions s JOIN session_availability av ON av.session_id = s.id
          JOIN course_families cf ON cf.id = s.course_family_id JOIN sites si ON si.id = s.site_id
         WHERE s.slug LIKE :p ORDER BY s.starts_at
    """, p=PREFIX + "%")
    if not classes:
        return None
    for c in classes:
        c["key"] = c["slug"][len(PREFIX)].upper()
    w = next((c for c in classes if c["key"] == "W"), None)
    places = db.fetch_all("""
        SELECT w.public_id, w.first_name, w.last_name, w.party_size, w.status, w.saved_card_last4, w.card_problem,
               q.position, (SELECT string_agg(p.first_name || ' ' || p.last_name, ', ' ORDER BY p.position)
                              FROM waitlist_entry_people p WHERE p.waitlist_entry_id = w.id) AS people
          FROM waitlist_entries w LEFT JOIN waitlist_queue q ON q.id = w.id
         WHERE w.session_id = :s ORDER BY w.joined_at
    """, s=w["id"]) if w else []
    return {"classes": classes, "places": places}


def free_a_seat() -> str:
    """Cancel one practice seat in W (as staff would), then run the waiting list: the next person who fits gets it."""
    from . import waitlist
    s = summary()
    w = next((c for c in (s or {}).get("classes", []) if c["key"] == "W"), None)
    if not w:
        raise TestDataError("Make the waiting-list set first.")
    with db.transaction() as conn:
        seat = conn.execute(text("""
            SELECT id FROM registrations WHERE session_id = :s AND status = 'confirmed' AND waitlist_entry_id IS NULL
             ORDER BY id LIMIT 1
        """), {"s": w["id"]}).scalar()
        if seat is None:
            raise TestDataError("No practice seat left to free in class W (only waiting-list seats remain).")
        conn.execute(text("""UPDATE registrations SET status = 'cancelled', cancelled_at = now(),
                                    cancel_reason_code = 'admin' WHERE id = :r"""), {"r": seat})
        _audit(conn, "test_data.waitlist_practice_free_seat", {"registration": seat})
    waitlist.offer_free_seats(w["id"])
    enrolled = waitlist.dispatch()
    if enrolled:
        return "A seat was freed: the next person who fits was charged (test card, no money) and booked."
    return "A seat was freed, but nobody next in line fits it yet (a group needs all its seats at once)."


def try_it(what: str) -> tuple[bool, str]:
    """Ask for what the rules refuse; nothing is kept. Returns (refused?, what was said)."""
    from . import waitlist
    from .integrations import checkout
    s = summary()
    if not s:
        raise TestDataError("Make the waiting-list set first.")
    by = {c["key"]: c for c in s["classes"]}
    pid = db.fetch_value("SELECT product_id FROM session_products WHERE session_id = :s AND is_offered "
                         "ORDER BY price_cents LIMIT 1", s=by["W"]["id"])
    if what == "join_one_instructor":
        target, people = by["N"], [checkout.Person("Tess", "Try", _email("Tess", "Try"))]
    elif what == "join_same_course":
        booked = db.fetch_value("""SELECT attendee_email FROM registrations WHERE session_id = :s AND status = 'confirmed'
                                    ORDER BY id LIMIT 1""", s=by["W"]["id"])
        target, people = by["W"], [checkout.Person("Already", "Booked", booked)]
    else:
        raise TestDataError("Unknown try.")
    try:
        e = waitlist.join(str(target["public_id"]), people=people, phone="+15555550199", product_id=pid,
                          sms_consent=False)
    except waitlist.WaitlistError as exc:
        return True, str(exc)
    with db.transaction() as conn:                 # allowed (shouldn't be): take the place away again
        conn.execute(text("UPDATE waitlist_entries SET status = 'removed' WHERE id = :w"), {"w": e["id"]})
    return False, "The rules allowed it (the place was removed again). Tell the developer."
