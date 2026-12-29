"""The waiting list (launch hub 9c, decided Oct 12; saved card from the 12/17 build checklist).

Only co-instructor locations have a waiting list (one-instructor locations: limit 0, set by the database).

    join(...)              A full class's page (signed in with a student account): phone, SMS consent,
                           A&P or Adult, and everyone in the group by name and email. The same-course
                           rule (one email, one seat in a course per 18 months) is checked for each of
                           them by the database. The place waits for a card ('card_pending').
    start_card_setup()     Stripe Checkout in setup mode saves the card (no charge). Once Stripe says
                           so (card_saved_event), the place is 'waiting' and GHL gets an opportunity
                           in the Waitlisted stage. A place whose card isn't saved within an hour lapses.
    offer_free_seats()     A freed seat is held for the next person in line who fits (a group only
                           when the whole group fits), so it never goes back on public sale meanwhile.
    dispatch()             With a saved card: the card is charged and the seats given at once
                           ('auto_charge'), and GHL sends "you're enrolled and charged". A refused card:
                           'card_declined', the place is kept until a new card is saved, and the seat
                           goes to the next person. Without a card (added by staff, imported from
                           Enrollware): the old pay link, sent 8 AM – 6 PM, held 2 hours.
    expire()               A pay link not paid in time: "Offer expired" (staff can re-offer).
    close_at_cutoff()      Never inside 24 hours: the list closes 24 hours before class (or 8 AM the
                           day before at a co-instructor location, Saturday 8 AM for Sunday and Monday
                           classes, if that's earlier) and anyone still waiting gets "no seat opened".
    leave()                The student leaves the list themselves (the link on their place's page).
    tick()                 All of the above, run by the worker on every pass.

Paying for an offered seat uses the offer's own hold: Stripe Checkout as for
any booking, then waiting -> booked, and GHL's opportunity moves Waitlisted -> Pending.

A seat freed after the cut-off goes back on public sale. A group that doesn't fit doesn't block smaller
entries behind it: the next person who fits gets the seat.
"""

from __future__ import annotations

import re
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import current_app
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError, IntegrityError

from . import audit, auth, db

MAX_PARTY = 10                      # one order holds at most 10 seats (checkout.MAX_SEATS_PER_ORDER)
LIVE = ("card_pending", "waiting", "offered", "offer_expired", "card_declined")


class WaitlistError(ValueError):
    """Shown to the person as is."""


def _settings(conn: Connection) -> dict:
    rows = {r["key"]: r["value"] for r in conn.execute(text("""
        SELECT key, value FROM app_settings
         WHERE key IN ('waitlist_offer_hours', 'waitlist_offer_window_local', 'waitlist_cutoff_one_instructor_hours',
                       'waitlist_cutoff_co_instructor', 'checkout_hold_minutes', 'waitlist_enroll_cutoff_hours',
                       'waitlist_card_minutes')
    """)).mappings()}
    window = rows.get("waitlist_offer_window_local") or {}
    co = rows.get("waitlist_cutoff_co_instructor") or {}
    return {"offer_hours": float(rows.get("waitlist_offer_hours") or 2),
            "window": (_hm(window.get("start", "08:00")), _hm(window.get("end", "18:00"))),
            "one_hours": float(rows.get("waitlist_cutoff_one_instructor_hours") or 24),
            "co_time": _hm(co.get("local_time", "08:00")), "co_days": int(co.get("days_before", 1)),
            "co_saturday": bool(co.get("sun_mon_use_saturday", True)),
            "checkout_minutes": int(rows.get("checkout_hold_minutes") or 15),
            "enroll_hours": float(rows.get("waitlist_enroll_cutoff_hours") or 24),
            "card_minutes": int(rows.get("waitlist_card_minutes") or 60)}


def _hm(v: str) -> time:
    h, m = (v or "08:00").split(":")
    return time(int(h), int(m))


def cutoff(starts_at: datetime, time_zone: str, location_type: str, cfg: dict) -> datetime:
    """When the waiting list closes for this class (hub 9c table), and never later than the enrolment cut-off:
    nobody is charged and enrolled inside 24 hours of class (waitlist_enroll_cutoff_hours)."""
    latest = starts_at - timedelta(hours=cfg["enroll_hours"])
    if location_type != "co_instructor":
        return min(starts_at - timedelta(hours=cfg["one_hours"]), latest)
    zone = ZoneInfo(time_zone)
    day = starts_at.astimezone(zone).date() - timedelta(days=cfg["co_days"])
    if cfg["co_saturday"] and starts_at.astimezone(zone).weekday() in (6, 0):      # Sunday, Monday
        day = starts_at.astimezone(zone).date() - timedelta(days=(starts_at.astimezone(zone).weekday() - 5) % 7)
    return min(datetime.combine(day, cfg["co_time"], tzinfo=zone).astimezone(timezone.utc), latest)


def send_time(now: datetime, time_zone: str, cfg: dict) -> datetime:
    """The first moment at or after now inside the offer window (class's local time)."""
    zone = ZoneInfo(time_zone)
    local = now.astimezone(zone)
    start, end = cfg["window"]
    if local.time() < start:
        return datetime.combine(local.date(), start, tzinfo=zone).astimezone(timezone.utc)
    if local.time() >= end:
        return datetime.combine(local.date() + timedelta(days=1), start, tzinfo=zone).astimezone(timezone.utc)
    return now


def _now(conn: Connection) -> datetime:
    return conn.execute(text("SELECT now()")).scalar()


def base_url() -> str:
    return current_app.config.get("PUBLIC_BASE_URL", "").rstrip("/") or "http://localhost:5000"


def terms(s: dict) -> dict:
    """What the join form shows: the saved card, the 24-hour rule, when the list closes, and the room left.
    has_list is False at a one-instructor location (no waiting list there)."""
    with db.engine().connect() as conn:
        cfg = _settings(conn)
    closes = cutoff(s["starts_at"], s["time_zone"], s["location_type"], cfg)
    start, end = cfg["window"]
    room = max(s["waitlist_limit"] - (s["waitlist_count"] or 0), 0)
    return {"hours": f"{cfg['offer_hours']:g}", "closes": closes, "enroll_hours": f"{cfg['enroll_hours']:g}",
            "window": f"{start.strftime('%-I %p')} – {end.strftime('%-I %p')}", "has_list": s["waitlist_limit"] > 0,
            "open": datetime.now(timezone.utc) < closes and s["on_sale"] and s["seats_left"] <= 0 and room > 0,
            "room": room}


# --- Joining -----------------------------------------------------------------------------

def same_course_message(exc_text: str) -> str:
    """The database's same-course refusal, in plain words."""
    m = re.search(r"same course within (\d+) months: (\S+) already has (.+?) on (\d{4}-\d{2}-\d{2})", exc_text)
    if not m:
        return ("Someone in this group already has this course within the same-course limit. One email can take the "
                "same course only once every 18 months, because the Red Cross certifies by email.")
    months, email, course, day = m.groups()
    when = datetime.strptime(day, "%Y-%m-%d").strftime("%b %-d, %Y")
    return (f"{email} already has {course} on {when}. One email can take the same course only once every "
            f"{months} months, because the Red Cross certifies by email. Use that person's own email, or pick "
            "a class after that.")


def join(session_public_id: str, *, people: list, phone: str | None, product_id: int, sms_consent: bool,
         buyer_user_id: int | None = None, ip: str | None = None, user_agent: str | None = None) -> dict:
    """A place on a full class's list for everyone in `people` (checkout.Person; the first is the person joining,
    and is who we contact). The place waits for a card (start_card_setup)."""
    from .integrations import checkout
    s = checkout.bookable_session(session_public_id)
    if not s:
        raise WaitlistError("That class isn't there any more.")
    if not people:
        raise WaitlistError("Enter your first name, last name and email.")
    for i, p in enumerate(people):
        if not (p.first_name and p.last_name and checkout.EMAIL.match(p.email or "")):
            raise WaitlistError("Enter your first name, last name and email." if i == 0 else
                                f"Person {i + 1}: enter their first name, last name and their own email.")
    emails = [p.email.lower() for p in people]
    if len(set(emails)) != len(emails):
        raise WaitlistError("Each person needs their own email address: the Red Cross certifies by email.")
    if not phone:
        raise WaitlistError("Enter a mobile phone number: we text you when you get a seat.")
    if not any(o["id"] == product_id for o in s["offers"]):
        raise WaitlistError("Choose the course you'd take.")
    if not 1 <= len(people) <= MAX_PARTY:
        raise WaitlistError(f"Join for 1 to {MAX_PARTY} people.")
    t = terms(s)
    if s["on_sale"] and s["seats_left"] > 0:
        raise WaitlistError("Seats just opened in this class: book one now instead.")
    if not t["has_list"]:
        raise WaitlistError("This class has no waiting list. Pick another date.")
    if not t["open"]:
        raise WaitlistError("The waiting list for this class is closed. Pick another date.")
    if len(people) > t["room"]:
        raise WaitlistError(f"The waiting list has room for {t['room']} more "
                            f"{'person' if t['room'] == 1 else 'people'}. Pick another date.")
    first = people[0]
    try:
        with db.transaction() as conn:
            terms_id = conn.execute(text("""
                SELECT id FROM policy_versions WHERE kind = 'waitlist_terms' AND effective_from <= now()
                   AND (effective_to IS NULL OR effective_to > now()) ORDER BY effective_from DESC LIMIT 1
            """)).scalar()
            entry = conn.execute(text("""
                INSERT INTO waitlist_entries (session_id, preferred_product_id, first_name, last_name, email,
                                              phone_e164, party_size, terms_version_id, status, buyer_user_id)
                VALUES (:s, :p, :fn, :ln, :em, :ph, :n, :terms, 'card_pending', :u)
                RETURNING id, public_id
            """), {"s": s["id"], "p": product_id, "fn": first.first_name, "ln": first.last_name,
                   "em": first.email.lower(), "ph": phone, "n": len(people), "terms": terms_id,
                   "u": buyer_user_id}).mappings().one()
            for i, p in enumerate(people):
                conn.execute(text("""
                    INSERT INTO waitlist_entry_people (waitlist_entry_id, position, first_name, last_name, email,
                                                       phone_e164)
                    VALUES (:w, :pos, :fn, :ln, :em, :ph)
                """), {"w": entry["id"], "pos": i + 1, "fn": p.first_name, "ln": p.last_name, "em": p.email.lower(),
                       "ph": phone if i == 0 else None})
            consent = conn.execute(text("""
                INSERT INTO consent_records (email, phone_e164, kind, granted, source, waitlist_entry_id, ip, user_agent)
                VALUES (:em, :ph, 'sms', :ok, 'waitlist_form', :w, CAST(:ip AS inet), :ua)
                RETURNING id
            """), {"em": first.email.lower(), "ph": phone, "ok": sms_consent, "w": entry["id"], "ip": ip,
                   "ua": (user_agent or "")[:500] or None}).scalar_one()
            conn.execute(text("UPDATE waitlist_entries SET sms_consent_id = :c WHERE id = :w"),
                         {"c": consent, "w": entry["id"]})
    except DBAPIError as exc:
        if isinstance(exc, IntegrityError) and "waitlist_entries_one_live" in str(exc.orig):
            raise WaitlistError("You're already on the waiting list for this class.") from exc
        if "same course within" in str(exc.orig):
            raise WaitlistError(same_course_message(str(exc.orig))) from exc
        if "waitlist" in str(exc.orig) and "is full" in str(exc.orig):
            raise WaitlistError("The waiting list for this class just filled up. Pick another date.") from exc
        raise
    return {"id": entry["id"], "public_id": str(entry["public_id"]), "closes": t["closes"]}


# --- The saved card ------------------------------------------------------------------------

def place(public_id: str) -> dict | None:
    """A place on a list, for its own page (the link is the place's id: only the person has it)."""
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", public_id or ""):
        return None
    e = db.fetch_one("""
        SELECT w.id, w.public_id, w.first_name, w.last_name, w.email, w.party_size, w.status, w.saved_card_brand,
               w.saved_card_last4, w.card_saved_at, w.card_problem, w.session_id, q.position,
               s.public_id AS session_public_id
          FROM waitlist_entries w LEFT JOIN waitlist_queue q ON q.id = w.id JOIN sessions s ON s.id = w.session_id
         WHERE w.public_id = CAST(:p AS uuid)
    """, p=public_id)
    if e:
        e["people"] = db.fetch_all("""SELECT first_name, last_name, email FROM waitlist_entry_people
                                       WHERE waitlist_entry_id = :w ORDER BY position""", w=e["id"])
    return e


def _testing_card(email: str) -> bool:
    """No money moves: the test site without a Stripe key, or a made-up test address."""
    from .integrations import checkout
    from .integrations.outbox import is_practice_address
    return checkout.test_checkout() or is_practice_address(email)


def _practice_card(o: dict) -> bool:
    """A test card the testing accounts were given (team_testing: pm_practice_…): never sent to Stripe, even when the
    place is under a real inbox."""
    return str(o.get("saved_payment_method_id") or "").startswith("pm_practice_")


def start_card_setup(public_id: str, base: str) -> str:
    """Save (or replace) the card for a place: Stripe's page in setup mode (nothing is charged). Returns where to
    send the person. On the test site without Stripe, and for test addresses, a test card is saved at once."""
    from .integrations import stripe_api
    from .integrations.http import IntegrationError
    e = place(public_id)
    if e is None or e["status"] not in ("card_pending", "card_declined", "waiting"):
        raise WaitlistError("This place isn't on the waiting list any more.")
    back = f"{base}/waitlist/place/{e['public_id']}"
    if _testing_card(e["email"]):
        _save_card(str(e["public_id"]), customer=None, payment_method=None, brand="test card", last4="0000",
                   livemode=False)
        return f"{back}?card=saved"
    if stripe_api.check_key_for_environment():
        raise WaitlistError("Online payment isn't open yet. Call us to join this waiting list.")
    try:
        customer = db.fetch_value("SELECT stripe_customer_id FROM waitlist_entries WHERE id = :w", w=e["id"])
        if not customer:
            customer = stripe_api.create_customer(email=e["email"], name=f"{e['first_name']} {e['last_name']}",
                                                  key=f"waitlist-{e['public_id']}")["id"]
        cs = stripe_api.create_setup_session(
            customer_id=customer, reference=str(e["public_id"]),
            description="Nation's Best CPR waiting list: charged only if you get a seat",
            expires_at=int((datetime.now(timezone.utc) + timedelta(minutes=31)).timestamp()),
            success_url=f"{back}?card=saved", cancel_url=back)
    except IntegrationError as exc:
        raise WaitlistError("We couldn't open the card page. Please try again in a minute.") from exc
    with db.transaction() as conn:
        conn.execute(text("""UPDATE waitlist_entries SET stripe_customer_id = :c, setup_checkout_session_id = :cs
                              WHERE id = :w"""), {"c": customer, "cs": cs["id"], "w": e["id"]})
    return cs["url"]


def card_saved_event(cs: dict) -> str:
    """Stripe's checkout.session.completed for a setup page: keep the card's ids, brand and last 4 on the place."""
    from .integrations import stripe_api
    key = (cs.get("metadata") or {}).get("waitlist_entry")
    if not key or not cs.get("setup_intent"):
        return "ignored"
    si = stripe_api.setup_intent(cs["setup_intent"])
    pm = si.get("payment_method") or {}
    if isinstance(pm, str) or not pm.get("id"):
        return "ignored"
    card = pm.get("card") or {}
    found = _save_card(key, customer=cs.get("customer") or si.get("customer"), payment_method=pm["id"],
                       brand=card.get("brand"), last4=card.get("last4"), livemode=bool(cs.get("livemode")))
    return "processed" if found else "ignored"


def _save_card(public_id: str, *, customer: str | None, payment_method: str | None, brand: str | None,
               last4: str | None, livemode: bool) -> bool:
    """The card is saved: the place starts waiting (or waits again after a refused card, keeping its place)."""
    from .integrations.outbox import enqueue
    try:
        with db.transaction() as conn:
            e = conn.execute(text("""SELECT id, status, session_id FROM waitlist_entries
                                      WHERE public_id = CAST(:p AS uuid) FOR NO KEY UPDATE"""),
                             {"p": public_id}).mappings().first()
            if e is None:
                return False
            conn.execute(text("""
                UPDATE waitlist_entries
                   SET stripe_customer_id = coalesce(:c, stripe_customer_id), saved_payment_method_id = :pm,
                       saved_card_brand = :b, saved_card_last4 = :l4, card_saved_at = now(), card_livemode = :live,
                       card_problem = NULL,
                       status = CASE WHEN status IN ('card_pending', 'card_declined', 'card_abandoned') THEN 'waiting'
                                     ELSE status END,
                       status_changed_at = CASE WHEN status IN ('card_pending', 'card_declined', 'card_abandoned')
                                                THEN now() ELSE status_changed_at END
                 WHERE id = :w
            """), {"c": customer, "pm": payment_method, "b": brand, "l4": last4, "live": livemode, "w": e["id"]})
            if e["status"] in ("card_pending", "card_abandoned"):
                enqueue(conn, "ghl", "sync_waitlist_entry", key=f"ghl-waitlist-{e['id']}", entity_type="waitlist_entry",
                        entity_id=e["id"], payload={"entry_id": e["id"]})
    except DBAPIError as exc:
        if "is full" in str(getattr(exc, "orig", exc)):       # a lapsed place whose spot was taken meanwhile
            return False
        raise
    offer_free_seats(e["session_id"])
    return True


def lapse_unsaved_cards() -> int:
    """A place whose card wasn't saved in time (waitlist_card_minutes) lapses and frees its room on the list."""
    with db.transaction() as conn:
        minutes = _settings(conn)["card_minutes"]
        return len(conn.execute(text("""
            UPDATE waitlist_entries SET status = 'card_abandoned', status_changed_at = now()
             WHERE status = 'card_pending' AND status_changed_at < now() - make_interval(mins => :m)
            RETURNING id
        """), {"m": minutes}).all())


def leave(public_id: str) -> None:
    """The student leaves the list themselves (from their place's page). A seat being charged right now can't be
    stopped from here."""
    from .integrations.outbox import enqueue
    with db.transaction() as conn:
        e = conn.execute(text("""SELECT id, status, session_id FROM waitlist_entries
                                  WHERE public_id = CAST(:p AS uuid) FOR NO KEY UPDATE"""),
                         {"p": public_id}).mappings().first()
        if e is None or e["status"] not in LIVE:
            raise WaitlistError("This place isn't on the waiting list any more.")
        for o in conn.execute(text("""SELECT id, seat_hold_id, waitlist_entry_id, status, kind FROM waitlist_offers
                                       WHERE waitlist_entry_id = :e AND status IN ('queued', 'sent')
                                       FOR NO KEY UPDATE"""), {"e": e["id"]}).mappings().all():
            if o["kind"] == "auto_charge" and o["status"] == "sent":
                raise WaitlistError("A seat opened and we're enrolling you right now. Call us if you can't come.")
            _withdraw(conn, o, "left_the_list")
        conn.execute(text("UPDATE waitlist_entries SET status = 'left', status_changed_at = now() WHERE id = :e"),
                     {"e": e["id"]})
        if e["status"] != "card_pending":
            enqueue(conn, "ghl", "waitlist_notice", key=f"ghl-waitlist-left-{e['id']}", entity_type="waitlist_entry",
                    entity_id=e["id"], payload={"entry_id": e["id"], "kind": "left"})
    offer_free_seats(e["session_id"])



# --- Moving a place to another date (12/29, Bre: "works like a transfer") ------------------------------------

MOVABLE = ("waiting", "card_declined")


def _movable_entry(conn: Connection, public_id: str, *, lock: bool = False) -> dict:
    e = conn.execute(text("""
        SELECT w.*, s.course_family_id, s.metro_id, s.public_id AS session_public_id
          FROM waitlist_entries w JOIN sessions s ON s.id = w.session_id
         WHERE w.public_id = CAST(:p AS uuid)""" + (" FOR NO KEY UPDATE OF w" if lock else "")),
                     {"p": public_id}).mappings().first()
    if e is None or e["status"] not in MOVABLE:
        raise WaitlistError("This place can't be moved: it isn't waiting on the list any more.")
    if not e["card_saved_at"]:
        raise WaitlistError("Save a card first, then you can move to another date.")
    return dict(e)


def _people_emails(conn: Connection, entry_id: int, fallback: str) -> list[str]:
    emails = [r[0] for r in conn.execute(text("SELECT email FROM waitlist_entry_people WHERE waitlist_entry_id = :e "
                                              "ORDER BY position"), {"e": entry_id}) if r[0]]
    return [e.lower() for e in (emails or [fallback])]


def _same_course_note(clashes: list[dict]) -> str:
    from .filters import class_date
    c = clashes[0]
    return (f"{c['email']} already has {c['course_name']} on {class_date(c['starts_at'], c['time_zone'])}. One email "
            f"can take the same course only once every {c['months']} months, because the Red Cross certifies by email, "
            "so dates within that time aren't shown.")


def move_options(public_id: str) -> list[dict]:
    return move_choices(public_id)["options"]


def move_choices(public_id: str) -> dict:
    """Other classes of the same course in the same city the place could move to (the 15 nearest the original date,
    in date order), each with how:
    'book' (seats are free: the saved card is charged and the seats booked now) or 'wait' (full: the place moves to
    that class's waiting list). Dates someone in the group can't take (the same-course rule) are left out and
    'blocked' says why (12/29: a move used to try them and fail). Returns {options, blocked}."""
    from . import booking_setup
    with db.engine().connect() as conn:
        e = _movable_entry(conn, public_id)
        cfg = _settings(conn)
        now = _now(conn)
        rows = conn.execute(text("""
            SELECT s.id, s.public_id, s.starts_at, s.ends_at, s.time_zone, s.location_type, s.waitlist_limit,
                   si.name AS site_name, si.address_line1, si.city AS site_city, si.state_code AS site_state,
                   sp.price_cents, session_seats_available(s.id) AS free,
                   (SELECT coalesce(sum(w.party_size), 0) FROM waitlist_entries w WHERE w.session_id = s.id
                       AND w.status IN ('card_pending', 'waiting', 'offered')) AS waiting
              FROM sessions s JOIN sites si ON si.id = s.site_id JOIN metros m ON m.id = s.metro_id
              JOIN session_products sp ON sp.session_id = s.id AND sp.product_id = :p AND sp.is_offered
             WHERE s.course_family_id = :fam AND s.metro_id = :metro AND s.id <> :from_s
               AND s.status = 'scheduled' AND s.is_published AND m.booking_system = 'engine'
               AND (s.sales_close_at IS NULL OR s.sales_close_at > now())
               AND s.starts_at > now()
             ORDER BY abs(extract(epoch FROM s.starts_at - (SELECT starts_at FROM sessions WHERE id = :from_s)))
             LIMIT 40                                                   -- the dates nearest the one they wanted
        """), {"p": e["preferred_product_id"], "fam": e["course_family_id"], "metro": e["metro_id"],
               "from_s": e["session_id"]}).mappings().all()
        emails = _people_emails(conn, e["id"], e["email"])
    out, blocked = [], None
    for r in rows:
        if now >= cutoff(r["starts_at"], r["time_zone"], r["location_type"], cfg):
            continue
        clashes = booking_setup.same_course_clashes(r["id"], emails)
        if clashes:
            blocked = blocked or _same_course_note(clashes)
            continue
        if r["free"] >= e["party_size"]:
            how = "book"
        elif r["waitlist_limit"] - r["waiting"] >= e["party_size"]:
            how = "wait"
        else:
            continue
        out.append({**dict(r), "how": how, "total_cents": r["price_cents"] * e["party_size"]})
    return {"options": sorted(out[:15], key=lambda o: o["starts_at"]), "blocked": blocked}


def move(public_id: str, to_public_id: str) -> dict:
    """Move the place to another class without the student typing anything again. Free seats there: the saved card
    is charged and the seats booked now ({how: 'book', booked}). Full: the place joins that class's waiting list
    ({how: 'wait', public_id} of the new place). Either way the original place leaves its list, but only once the move
    has worked: a booking that fails (card refused, same-course rule) leaves the place where it was ({booked: False,
    problem})."""
    option = next((o for o in move_options(public_id) if str(o["public_id"]) == to_public_id), None)
    if option is None:
        raise WaitlistError("That class can't be picked any more. Choose another date.")
    try:
        with db.transaction() as conn:
            e = _movable_entry(conn, public_id, lock=True)
            from . import booking_setup
            clashes = booking_setup.same_course_clashes(option["id"], _people_emails(conn, e["id"], e["email"]))
            if clashes:
                raise WaitlistError(_same_course_note(clashes).replace(", so dates within that time aren't shown", "")
                                    + " Pick a later date.")
            before = (e["status"], e["card_problem"])
            if option["how"] == "book":
                s = {"id": option["id"], "starts_at": option["starts_at"], "time_zone": option["time_zone"],
                     "location_type": option["location_type"]}
                conn.execute(text("SELECT 1 FROM sessions WHERE id = :s FOR NO KEY UPDATE"), {"s": s["id"]})
                if conn.execute(text("SELECT session_seats_available(:s)"), {"s": s["id"]}).scalar() < e["party_size"]:
                    raise WaitlistError("Those seats were just taken. Choose another date.")
                offer_id = _make_offer(conn, s, e, _settings(conn), _now(conn), trigger="second_session", auto=True)
            else:
                new = conn.execute(text("""
                    INSERT INTO waitlist_entries (session_id, preferred_product_id, first_name, last_name, email,
                                                  phone_e164, party_size, terms_version_id, status, buyer_user_id,
                                                  sms_consent_id, stripe_customer_id, saved_payment_method_id,
                                                  saved_card_brand, saved_card_last4, card_saved_at, card_livemode)
                    SELECT :s, preferred_product_id, first_name, last_name, email, phone_e164, party_size,
                           terms_version_id, 'waiting', buyer_user_id, sms_consent_id, stripe_customer_id,
                           saved_payment_method_id, saved_card_brand, saved_card_last4, card_saved_at, card_livemode
                      FROM waitlist_entries WHERE id = :e
                    RETURNING id, public_id"""), {"s": option["id"], "e": e["id"]}).mappings().one()
                conn.execute(text("""
                    INSERT INTO waitlist_entry_people (waitlist_entry_id, position, first_name, last_name, email,
                                                       phone_e164)
                    SELECT :n, position, first_name, last_name, email, phone_e164 FROM waitlist_entry_people
                     WHERE waitlist_entry_id = :e"""), {"n": new["id"], "e": e["id"]})
                conn.execute(text("UPDATE waitlist_entries SET status = 'left', status_changed_at = now() WHERE id = :e"),
                             {"e": e["id"]})
    except DBAPIError as exc:
        if isinstance(exc, IntegrityError) and "waitlist_entries_one_live" in str(exc.orig):
            raise WaitlistError("You're already on that class's waiting list.") from exc
        if "same course within" in str(exc.orig):
            raise WaitlistError(same_course_message(str(exc.orig))) from exc
        if "waitlist" in str(exc.orig) and "is full" in str(exc.orig):
            raise WaitlistError("That class's waiting list just filled up. Choose another date.") from exc
        raise
    if option["how"] == "book":
        booked = _auto_enroll(offer_id)
        problem = None
        if not booked:
            with db.transaction() as conn:
                problem = conn.execute(text("SELECT failure_reason FROM waitlist_offers WHERE id = :o"),
                                       {"o": offer_id}).scalar()
                # Skipped by the same-course rule: the place stays on its own list, as it was. (A refused card keeps
                # it too, as 'card_declined', until a new card is saved.)
                conn.execute(text("""UPDATE waitlist_entries SET status = :st, card_problem = :cp, status_changed_at = now()
                                      WHERE id = :e AND status = 'skipped'"""),
                             {"e": e["id"], "st": before[0], "cp": before[1]})
        offer_free_seats(e["session_id"])
        return {"how": "book", "booked": bool(booked), "entry_public_id": public_id, "problem": problem}
    offer_free_seats(e["session_id"])
    return {"how": "wait", "public_id": str(new["public_id"])}

# --- Offers --------------------------------------------------------------------------------

def _open_sessions(conn: Connection, session_id: int | None) -> list[dict]:
    """Classes that could offer a seat to someone waiting now."""
    return [dict(r) for r in conn.execute(text("""
        SELECT s.id, s.starts_at, s.time_zone, s.location_type
          FROM sessions s JOIN metros m ON m.id = s.metro_id
         WHERE s.status = 'scheduled' AND s.starts_at > now() AND m.booking_system = 'engine'
           AND (CAST(:sid AS bigint) IS NULL OR s.id = :sid)
           AND EXISTS (SELECT 1 FROM waitlist_entries w WHERE w.session_id = s.id AND w.status = 'waiting')
           AND session_seats_available(s.id) > 0
         ORDER BY s.starts_at LIMIT 200
    """), {"sid": session_id}).mappings()]


def offer_free_seats(session_id: int | None = None) -> int:
    """Hold each free seat for the next person waiting who fits, and queue their offer: a charge to their saved
    card, or (no card) a pay link."""
    made = 0
    with db.engine().connect() as c:
        sessions = _open_sessions(c, session_id)
    for s in sessions:
        with db.transaction() as conn:
            cfg = _settings(conn)
            now = _now(conn)
            if now >= cutoff(s["starts_at"], s["time_zone"], s["location_type"], cfg):
                continue
            conn.execute(text("SELECT 1 FROM sessions WHERE id = :s FOR NO KEY UPDATE"), {"s": s["id"]})
            free = conn.execute(text("SELECT session_seats_available(:s)"), {"s": s["id"]}).scalar()
            for e in conn.execute(text("""
                SELECT id, party_size, card_saved_at FROM waitlist_entries
                 WHERE session_id = :s AND status = 'waiting' ORDER BY joined_at, id FOR NO KEY UPDATE
            """), {"s": s["id"]}).mappings().all():
                if free <= 0:
                    break
                if e["party_size"] <= free:
                    _make_offer(conn, s, e, cfg, now, trigger="seat_freed", auto=e["card_saved_at"] is not None)
                    free -= e["party_size"]
                    made += 1
    return made


def _make_offer(conn: Connection, s: dict, entry: dict, cfg: dict, now: datetime, *, trigger: str,
                user_id: int | None = None, auto: bool = False) -> int:
    """auto: the saved card is charged as soon as the worker gets to it (any hour; the seat is held until the
    cut-off meanwhile). Otherwise a pay link, sent inside the 8 AM – 6 PM window and held 2 hours from then."""
    if auto:
        send_after = now
        hold_until = cutoff(s["starts_at"], s["time_zone"], s["location_type"], cfg)
    else:
        send_after = send_time(now, s["time_zone"], cfg)
        hold_until = send_after + timedelta(hours=cfg["offer_hours"])
    hold_id = conn.execute(text("""
        INSERT INTO seat_holds (session_id, kind, quantity, expires_at) VALUES (:s, 'waitlist_offer', :n, :until)
        RETURNING id
    """), {"s": s["id"], "n": entry["party_size"], "until": hold_until}).scalar_one()
    offer_id = conn.execute(text("""
        INSERT INTO waitlist_offers (waitlist_entry_id, offered_session_id, seats, trigger, offered_by_user_id,
                                     send_after, seat_hold_id, kind)
        VALUES (:e, :s, :n, :t, :u, :after, :h, :kind) RETURNING id
    """), {"e": entry["id"], "s": s["id"], "n": entry["party_size"], "t": trigger, "u": user_id,
           "after": send_after, "h": hold_id, "kind": "auto_charge" if auto else "pay_link"}).scalar_one()
    conn.execute(text("UPDATE waitlist_entries SET status = 'offered', status_changed_at = now() WHERE id = :e"),
                 {"e": entry["id"]})
    return offer_id


def dispatch() -> int:
    """Enrol people with a saved card (charge, then the seats), and send pay links whose time has come (inside the
    8 AM – 6 PM window). Also finishes a charge that was interrupted (same Stripe idempotency key, so never twice)."""
    from .filters import class_date, local_dt
    from .integrations.outbox import enqueue
    with db.engine().connect() as c:
        due = [dict(r) for r in c.execute(text("""
            SELECT id, kind FROM waitlist_offers WHERE status = 'queued' AND send_after <= now()
            UNION ALL
            SELECT id, 'auto_resume' FROM waitlist_offers
             WHERE status = 'sent' AND kind = 'auto_charge' AND sent_at < now() - interval '10 minutes'
             LIMIT 200
        """)).mappings()]
    sent = 0
    for row in due:
        if row["kind"] != "pay_link":
            sent += _auto_enroll(row["id"], resume=row["kind"] == "auto_resume")
    for offer_id in [r["id"] for r in due if r["kind"] == "pay_link"]:
        with db.transaction() as conn:
            o = conn.execute(text("""
                SELECT o.id, o.public_id, o.status, o.kind, o.seat_hold_id, o.waitlist_entry_id, s.starts_at,
                       s.time_zone, s.location_type, s.status AS class_status
                  FROM waitlist_offers o JOIN sessions s ON s.id = o.offered_session_id
                 WHERE o.id = :id FOR NO KEY UPDATE OF o
            """), {"id": offer_id}).mappings().first()
            if not o or o["status"] != "queued":
                continue
            cfg = _settings(conn)
            now = _now(conn)
            closes = cutoff(o["starts_at"], o["time_zone"], o["location_type"], cfg)
            if o["kind"] != "pay_link":
                continue
            if now >= closes or o["class_status"] != "scheduled":
                _withdraw(conn, o, "cutoff_passed")
                continue
            expires = min(now + timedelta(hours=cfg["offer_hours"]), closes)
            conn.execute(text("""UPDATE waitlist_offers SET status = 'sent', sent_at = now(), expires_at = :x
                                  WHERE id = :id"""), {"x": expires, "id": o["id"]})
            conn.execute(text("UPDATE seat_holds SET expires_at = :x WHERE id = :h AND status = 'active'"),
                         {"x": expires, "h": o["seat_hold_id"]})
            local = local_dt(expires, o["time_zone"])
            enqueue(conn, "ghl", "waitlist_notice", key=f"ghl-waitlist-offer-{o['id']}", entity_type="waitlist_entry",
                    entity_id=o["waitlist_entry_id"],
                    payload={"entry_id": o["waitlist_entry_id"], "kind": "offer",
                             "url": f"{base_url()}/waitlist/offer/{o['public_id']}",
                             "expires": f"{local.strftime('%-I:%M %p')} on {class_date(expires, o['time_zone'])}"})
            sent += 1
    return sent


# --- Enrolling with the saved card ---------------------------------------------------------

def _auto_enroll(offer_id: int, *, resume: bool = False) -> int:
    """Charge the saved card for the held seats and enrol everyone in the group. Returns 1 if they were enrolled.
    Never inside the cut-off; someone whose group already has the course is skipped; a refused card keeps the
    place ('card_declined') and the seat goes to the next person."""
    from .integrations import stripe_api
    try:
        with db.transaction() as conn:
            o = conn.execute(text("""
                SELECT o.id, o.public_id, o.status, o.kind, o.seat_hold_id, o.waitlist_entry_id, o.seats, o.order_id,
                       w.public_id AS entry_public_id, w.first_name, w.last_name, w.email, w.phone_e164,
                       w.buyer_user_id, w.stripe_customer_id, w.saved_payment_method_id, w.preferred_product_id,
                       s.id AS session_id, s.starts_at, s.time_zone, s.location_type, s.status AS class_status,
                       sp.price_cents, p.name AS product_name, si.name AS site_name
                  FROM waitlist_offers o JOIN waitlist_entries w ON w.id = o.waitlist_entry_id
                  JOIN sessions s ON s.id = o.offered_session_id JOIN sites si ON si.id = s.site_id
                  JOIN session_products sp ON sp.session_id = s.id AND sp.product_id = w.preferred_product_id
                  JOIN products p ON p.id = w.preferred_product_id
                 WHERE o.id = :id FOR NO KEY UPDATE OF o, w
            """), {"id": offer_id}).mappings().first()
            if not o or o["kind"] != "auto_charge" or o["status"] != ("sent" if resume else "queued"):
                return 0
            o = dict(o)
            total = o["price_cents"] * o["seats"]
            if not resume:
                cfg = _settings(conn)
                if _now(conn) >= cutoff(o["starts_at"], o["time_zone"], o["location_type"], cfg) \
                        or o["class_status"] != "scheduled":
                    _withdraw(conn, o, "cutoff_passed")
                    return 0
                people = conn.execute(text("""SELECT first_name, last_name, email, phone_e164 FROM waitlist_entry_people
                                               WHERE waitlist_entry_id = :w ORDER BY position"""),
                                      {"w": o["waitlist_entry_id"]}).mappings().all() or \
                    [{"first_name": o["first_name"], "last_name": o["last_name"], "email": o["email"],
                      "phone_e164": o["phone_e164"]}]
                livemode = False if _testing_card(o["email"]) or _practice_card(o) else stripe_api.is_live_key()
                o["order_id"] = conn.execute(text("""
                    INSERT INTO orders (channel, buyer_first_name, buyer_last_name, buyer_email, buyer_phone_e164,
                                        subtotal_cents, total_cents, livemode, buyer_user_id)
                    VALUES ('waitlist_offer', :fn, :ln, :em, :ph, :t, :t, :live, :uid) RETURNING id
                """), {"fn": o["first_name"], "ln": o["last_name"], "em": o["email"], "ph": o["phone_e164"], "t": total,
                       "live": livemode, "uid": o["buyer_user_id"]}).scalar_one()
                conn.execute(text("UPDATE seat_holds SET order_id = :o WHERE id = :h"),
                             {"o": o["order_id"], "h": o["seat_hold_id"]})
                for person in people[:o["seats"]]:
                    conn.execute(text("""
                        INSERT INTO registrations (order_id, seat_hold_id, session_id, product_id, waitlist_entry_id,
                                                   attendee_first_name, attendee_last_name, attendee_email,
                                                   attendee_phone_e164, unit_price_cents)
                        VALUES (:o, :h, :s, :p, :w, :fn, :ln, :em, :ph, :price)
                    """), {"o": o["order_id"], "h": o["seat_hold_id"], "s": o["session_id"],
                           "p": o["preferred_product_id"], "w": o["waitlist_entry_id"], "fn": person["first_name"],
                           "ln": person["last_name"], "em": person["email"], "ph": person["phone_e164"],
                           "price": o["price_cents"]})
                conn.execute(text("""UPDATE waitlist_offers SET status = 'sent', sent_at = now(), order_id = :o
                                      WHERE id = :id"""), {"o": o["order_id"], "id": o["id"]})
    except DBAPIError as exc:
        if "same course within" in str(getattr(exc, "orig", exc)):
            _skip(offer_id, same_course_message(str(exc.orig)))
            return 0
        raise
    ok, intent, problem = _charge(o, total)
    if not ok:
        _declined(o, problem or "The card was refused.")
        return 0
    return _enrolled(o, total, intent)


def _charge(o: dict, total: int) -> tuple[bool, str | None, str | None]:
    """(charged?, Stripe payment intent, what went wrong). Test site without Stripe and test addresses: no money."""
    from .integrations import stripe_api
    from .integrations.http import IntegrationError
    if total <= 0 or _testing_card(o["email"]) or _practice_card(o):
        return True, None, None
    if not (o["stripe_customer_id"] and o["saved_payment_method_id"]):
        return False, None, "No card was saved for this place."
    try:
        pi = stripe_api.charge_saved_card(
            customer=o["stripe_customer_id"], payment_method=o["saved_payment_method_id"], amount_cents=total,
            description=f"Nation's Best CPR: {o['product_name']} (waiting list seat)"[:1000],
            reference=str(o["public_id"]))
    except IntegrationError as exc:
        return False, None, str(exc)[:300]
    if pi.get("status") != "succeeded":
        return False, pi.get("id"), "The bank asked the card holder to confirm this payment."
    return True, pi["id"], None


def _enrolled(o: dict, total: int, intent: str | None) -> int:
    from .integrations import checkout
    from .integrations.outbox import enqueue
    amounts = {"subtotal": total, "discount": 0, "tax": 0, "total": total}
    cs = {"id": None, "customer": o["stripe_customer_id"] if intent else None, "payment_intent": intent}
    with db.transaction() as conn:
        found = checkout._lock_order(conn, o["order_id"], o["seat_hold_id"], None)
        if found["order_status"] == "paid":
            return 0                                   # finished on an earlier pass
        try:
            with conn.begin_nested():
                checkout._confirm(conn, found, cs, amounts)
        except Exception as exc:                        # noqa: BLE001 - only "no seat" reasons are handled here
            reason = checkout._no_seat_reason(exc)
            if reason is None:
                raise
            checkout._paid_without_seat(conn, found, cs, amounts, reason)
            conn.execute(text("""UPDATE waitlist_offers SET status = 'withdrawn', failure_reason = :r WHERE id = :id"""),
                         {"r": reason[:300], "id": o["id"]})
            conn.execute(text("""UPDATE waitlist_entries SET status = 'closed_no_seat', status_changed_at = now()
                                  WHERE id = :e"""), {"e": o["waitlist_entry_id"]})
            return 0
        enqueue(conn, "ghl", "waitlist_notice", key=f"ghl-waitlist-enrolled-{o['id']}", entity_type="waitlist_entry",
                entity_id=o["waitlist_entry_id"],
                payload={"entry_id": o["waitlist_entry_id"], "kind": "enrolled", "amount_cents": total,
                         "order_id": o["order_id"]})
    return 1


def _declined(o: dict, problem: str) -> None:
    """The card was refused: the seat goes to the next person; this place is kept until a new card is saved."""
    from .integrations import checkout
    from .integrations.outbox import enqueue
    with db.transaction() as conn:
        checkout._lock_order(conn, o["order_id"], o["seat_hold_id"], None)
        checkout._release(conn, o["order_id"], o["seat_hold_id"], "card_declined", "cancelled")
        conn.execute(text("""UPDATE seat_holds SET status = 'released', released_at = now(), release_reason = 'card_declined'
                              WHERE id = :h AND status = 'active'"""), {"h": o["seat_hold_id"]})
        conn.execute(text("UPDATE waitlist_offers SET status = 'declined', failure_reason = :r WHERE id = :id"),
                     {"r": problem[:300], "id": o["id"]})
        conn.execute(text("""UPDATE waitlist_entries SET status = 'card_declined', status_changed_at = now(),
                                    card_problem = :r WHERE id = :e"""), {"r": problem[:300], "e": o["waitlist_entry_id"]})
        enqueue(conn, "ghl", "waitlist_notice", key=f"ghl-waitlist-declined-{o['id']}", entity_type="waitlist_entry",
                entity_id=o["waitlist_entry_id"],
                payload={"entry_id": o["waitlist_entry_id"], "kind": "card_declined",
                         "url": f"{base_url()}/waitlist/place/{o['entry_public_id']}"})
    offer_free_seats(o["session_id"])


def _skip(offer_id: int, reason: str) -> None:
    """Someone in the group already has the course within the same-course limit: no seat for this place (staff
    see why on the Problems list); the seat goes to the next person."""
    from .integrations import runs
    with db.transaction() as conn:
        o = conn.execute(text("""SELECT o.id, o.seat_hold_id, o.waitlist_entry_id, w.session_id, w.first_name,
                                        w.last_name, w.email
                                   FROM waitlist_offers o JOIN waitlist_entries w ON w.id = o.waitlist_entry_id
                                  WHERE o.id = :id FOR NO KEY UPDATE OF o"""), {"id": offer_id}).mappings().one()
        _withdraw(conn, o, "same_course")
        conn.execute(text("UPDATE waitlist_offers SET failure_reason = :r WHERE id = :id"), {"r": reason[:300], "id": offer_id})
        conn.execute(text("""UPDATE waitlist_entries SET status = 'skipped', status_changed_at = now(), card_problem = :r
                              WHERE id = :e"""), {"r": reason[:300], "e": o["waitlist_entry_id"]})
        runs.issue(conn, source="engine", code="WAITLIST_SAME_COURSE", entity_type="waitlist_entry",
                   entity_id=o["waitlist_entry_id"], external_ref=f"waitlist_entry:{o['waitlist_entry_id']}",
                   message=f"{o['first_name']} {o['last_name']} ({o['email']}) was next on a waiting list, but {reason} "
                           "They weren't charged; the seat went to the next person.")
        from . import alerts
        metro = conn.execute(text("SELECT metro_id FROM sessions WHERE id = :s"), {"s": o["session_id"]}).scalar()
        alerts.raise_alert(conn, "waitlist_skipped", f"waitlist_skipped:{o['waitlist_entry_id']}",
                           f"{o['first_name']} {o['last_name']} was skipped on a waiting list",
                           detail=f"{reason} They weren't charged; the seat went to the next person. Email: {o['email']}.",
                           metro_id=metro, session_id=o["session_id"])
    offer_free_seats(o["session_id"])


def _withdraw(conn: Connection, o: dict, reason: str) -> None:
    conn.execute(text("UPDATE waitlist_offers SET status = 'withdrawn' WHERE id = :id"), {"id": o["id"]})
    conn.execute(text("""UPDATE seat_holds SET status = 'released', released_at = now(), release_reason = :r
                          WHERE id = :h AND status = 'active'"""), {"h": o["seat_hold_id"], "r": reason})
    conn.execute(text("""UPDATE waitlist_entries SET status = 'waiting', status_changed_at = now()
                          WHERE id = :e AND status = 'offered'"""), {"e": o["waitlist_entry_id"]})


def expire() -> int:
    """Offers not paid in time: "Offer expired" (the place is kept), the seat is freed for the next person.
    An offer whose checkout is still running (started before the 2 hours ended) waits for it."""
    from .integrations import checkout
    from .integrations.outbox import enqueue
    with db.engine().connect() as c:
        due = [r["id"] for r in c.execute(text("""
            SELECT id FROM waitlist_offers WHERE status = 'sent' AND expires_at <= now() ORDER BY expires_at LIMIT 200
        """)).mappings()]
    done = 0
    for offer_id in due:
        with db.transaction() as conn:
            o = conn.execute(text("""
                SELECT o.id, o.status, o.seat_hold_id, o.waitlist_entry_id, h.status AS hold_status,
                       h.expires_at AS hold_expires_at, h.order_id
                  FROM waitlist_offers o JOIN seat_holds h ON h.id = o.seat_hold_id
                 WHERE o.id = :id FOR NO KEY UPDATE OF o
            """), {"id": offer_id}).mappings().first()
            if not o or o["status"] != "sent":
                continue
            if o["hold_status"] == "active" and o["hold_expires_at"] > _now(conn):
                continue                       # a checkout started in time is still running
            if o["order_id"]:
                order_open = conn.execute(text("SELECT status = 'open' FROM orders WHERE id = :o FOR NO KEY UPDATE"),
                                          {"o": o["order_id"]}).scalar()
                if order_open:
                    checkout._release(conn, o["order_id"], o["seat_hold_id"], "hold_lapsed", "expired")
                    checkout._expire_stripe_pages(conn, o["order_id"])
            conn.execute(text("UPDATE waitlist_offers SET status = 'expired', expired_at = now() WHERE id = :id"),
                         {"id": o["id"]})
            conn.execute(text("""UPDATE seat_holds SET status = 'expired', released_at = now(),
                                        release_reason = 'offer_expired', order_id = NULL
                                  WHERE id = :h AND status = 'active'"""), {"h": o["seat_hold_id"]})
            conn.execute(text("""UPDATE waitlist_entries SET status = 'offer_expired', status_changed_at = now()
                                  WHERE id = :e AND status = 'offered'"""), {"e": o["waitlist_entry_id"]})
            enqueue(conn, "ghl", "waitlist_notice", key=f"ghl-waitlist-expired-{o['id']}",
                    entity_type="waitlist_entry", entity_id=o["waitlist_entry_id"],
                    payload={"entry_id": o["waitlist_entry_id"], "kind": "expired"})
            done += 1
    return done


def close_at_cutoff() -> int:
    """Past the cut-off: queued offers are withdrawn and everyone still on the list gets "no seat opened"."""
    from .integrations.outbox import enqueue
    closed = 0
    with db.engine().connect() as c:
        sessions = [dict(r) for r in c.execute(text("""
            SELECT s.id, s.starts_at, s.time_zone, s.location_type, s.status FROM sessions s
             WHERE s.starts_at < now() + interval '4 days'
               AND EXISTS (SELECT 1 FROM waitlist_entries w WHERE w.session_id = s.id
                              AND w.status IN ('card_pending', 'waiting', 'offered', 'offer_expired', 'card_declined'))
             LIMIT 200
        """)).mappings()]
    for s in sessions:
        with db.transaction() as conn:
            cfg = _settings(conn)
            if _now(conn) < cutoff(s["starts_at"], s["time_zone"], s["location_type"], cfg) \
                    and s["status"] == "scheduled":
                continue
            for o in conn.execute(text("""
                SELECT o.id, o.seat_hold_id, o.waitlist_entry_id FROM waitlist_offers o
                  JOIN waitlist_entries w ON w.id = o.waitlist_entry_id
                 WHERE w.session_id = :s AND o.status = 'queued' FOR NO KEY UPDATE OF o
            """), {"s": s["id"]}).mappings().all():
                _withdraw(conn, o, "cutoff_passed")
            conn.execute(text("""UPDATE waitlist_entries SET status = 'card_abandoned', status_changed_at = now()
                                  WHERE session_id = :s AND status = 'card_pending'"""), {"s": s["id"]})
            for e in conn.execute(text("""
                UPDATE waitlist_entries SET status = 'closed_no_seat', status_changed_at = now(),
                       no_seat_notice_sent_at = now()
                 WHERE session_id = :s AND status IN ('waiting', 'offer_expired', 'card_declined')
                RETURNING id
            """), {"s": s["id"]}).mappings().all():
                enqueue(conn, "ghl", "waitlist_notice", key=f"ghl-waitlist-no-seat-{e['id']}",
                        entity_type="waitlist_entry", entity_id=e["id"], payload={"entry_id": e["id"], "kind": "no_seat"})
                closed += 1
    return closed


def tick() -> dict:
    """One worker pass: close lists past their cut-off, expire offers, offer free seats, send due offers."""
    out = {"closed": close_at_cutoff(), "lapsed": lapse_unsaved_cards(), "expired": expire(),
           "offered": offer_free_seats(), "sent": dispatch()}
    return {k: v for k, v in out.items() if v}


# --- Paying for an offered seat ---------------------------------------------------------------

def offer_for(public_id: str) -> dict | None:
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", public_id or ""):
        return None
    o = db.fetch_one("""
        SELECT o.id, o.public_id, o.status, o.seats, o.expires_at, o.seat_hold_id, o.sent_at,
               w.id AS entry_id, w.first_name, w.last_name, w.email, w.phone_e164, w.party_size,
               w.preferred_product_id, w.status AS entry_status,
               s.id AS session_id, s.public_id AS session_public_id, s.starts_at, s.ends_at, s.time_zone,
               s.delivery_mode, s.status AS class_status, cf.name AS course_name, si.name AS site_name,
               si.address_line1, si.city AS site_city, si.state_code AS site_state, si.postal_code,
               p.name AS product_name, p.short_name, sp.price_cents, h.status AS hold_status, h.expires_at AS hold_until
          FROM waitlist_offers o
          JOIN waitlist_entries w ON w.id = o.waitlist_entry_id
          JOIN sessions s ON s.id = o.offered_session_id
          JOIN course_families cf ON cf.id = s.course_family_id
          JOIN sites si ON si.id = s.site_id
          JOIN products p ON p.id = w.preferred_product_id
          JOIN session_products sp ON sp.session_id = s.id AND sp.product_id = w.preferred_product_id
          LEFT JOIN seat_holds h ON h.id = o.seat_hold_id
         WHERE o.public_id = CAST(:p AS uuid)
    """, p=public_id)
    if o:
        o["can_pay"] = o["status"] == "sent" and o["hold_status"] == "active" and \
            o["expires_at"] > datetime.now(timezone.utc) and o["class_status"] == "scheduled"
    return o


def start_checkout(offer: dict, *, buyer, attendees: list, base: str, buyer_user_id: int | None,
                   ip: str | None = None, user_agent: str | None = None) -> str:
    """Pay for the offered seat(s) on the offer's own hold. Returns the Stripe page (or the done page on
    the test site without Stripe, where the seat is confirmed at once)."""
    from .integrations import checkout, stripe_api
    from .integrations.http import IntegrationError
    if len(attendees) != offer["seats"]:
        raise WaitlistError(f"Name all {offer['seats']} people in this offer.")
    emails = [a.email.lower() for a in attendees]
    if len(set(emails)) != len(emails):
        raise WaitlistError("Each person attending needs their own email address.")
    testing = checkout.test_checkout()
    if not testing and stripe_api.check_key_for_environment():
        raise WaitlistError("Online payment isn't open yet. Call us to take this seat.")
    price = offer["price_cents"]
    total = price * len(attendees)
    livemode = False if testing else stripe_api.is_live_key()
    try:
        with db.transaction() as conn:
            o = conn.execute(text("""
                SELECT o.status, o.expires_at, h.id AS hold_id, h.status AS hold_status, h.order_id, h.public_id
                  FROM waitlist_offers o JOIN seat_holds h ON h.id = o.seat_hold_id
                 WHERE o.id = :id FOR NO KEY UPDATE OF o, h
            """), {"id": offer["id"]}).mappings().one()
            if o["status"] != "sent" or o["hold_status"] != "active" or o["expires_at"] <= _now(conn):
                raise WaitlistError("This offer has ended. You're still on the waiting list; we'll be in touch if "
                                    "another seat opens.")
            if o["order_id"]:                     # an earlier attempt (left Stripe): start again
                checkout._release(conn, o["order_id"], o["hold_id"], "customer_left_checkout", "cancelled")
                checkout._expire_stripe_pages(conn, o["order_id"])
            cfg = _settings(conn)
            order = conn.execute(text("""
                INSERT INTO orders (channel, buyer_first_name, buyer_last_name, buyer_email, buyer_phone_e164,
                                    subtotal_cents, total_cents, livemode, client_ip, client_user_agent, buyer_user_id)
                VALUES ('waitlist_offer', :fn, :ln, :em, :ph, :t, :t, :live, CAST(:ip AS inet), :ua, :uid)
                RETURNING id, public_id
            """), {"fn": buyer.first_name, "ln": buyer.last_name, "em": buyer.email, "ph": buyer.phone_e164,
                   "t": total, "live": livemode, "ip": ip, "ua": (user_agent or "")[:500] or None,
                   "uid": buyer_user_id}).mappings().one()
            # A checkout started before the offer ends may finish (hub 9c).
            conn.execute(text("""
                UPDATE seat_holds SET order_id = :o,
                       expires_at = GREATEST(expires_at, now() + make_interval(mins => :m))
                 WHERE id = :h
            """), {"o": order["id"], "h": o["hold_id"], "m": cfg["checkout_minutes"]})
            for a in attendees:
                conn.execute(text("""
                    INSERT INTO registrations (order_id, seat_hold_id, session_id, product_id, waitlist_entry_id,
                                               attendee_first_name, attendee_last_name, attendee_email,
                                               attendee_phone_e164, unit_price_cents)
                    VALUES (:o, :h, :s, :p, :w, :fn, :ln, :em, :ph, :price)
                """), {"o": order["id"], "h": o["hold_id"], "s": offer["session_id"],
                       "p": offer["preferred_product_id"], "w": offer["entry_id"], "fn": a.first_name,
                       "ln": a.last_name, "em": a.email, "ph": a.phone_e164, "price": price})
    except DBAPIError as exc:
        if "same course within" in str(exc.orig):
            raise WaitlistError("Someone in this offer already has this course within the same-course limit. "
                                "Call us and we'll sort it out.") from exc
        raise
    if testing:
        with db.transaction() as conn:
            found = checkout._lock_order(conn, order["id"], o["hold_id"], None)
            checkout._confirm(conn, found, {"id": None, "customer": None, "payment_intent": None},
                              {"subtotal": total, "discount": 0, "tax": 0, "total": total})
        return f"{base}/book/done?order={order['public_id']}"
    from .filters import class_date
    expires_at = int((datetime.now(timezone.utc) + timedelta(minutes=31)).timestamp())
    try:
        cs = stripe_api.create_checkout_session(
            order_public_id=str(order["public_id"]), hold_public_id=f"{o['public_id']}-{order['public_id']}",
            line_items=[{"name": offer["product_name"], "quantity": len(attendees), "unit_amount_cents": price,
                         "description": f"{class_date(offer['starts_at'], offer['time_zone'])} · {offer['site_name']}"}],
            customer_email=buyer.email, expires_at=expires_at,
            success_url=f"{base}/book/done?order={order['public_id']}",
            cancel_url=f"{base}/book/cancelled?order={order['public_id']}")
    except IntegrationError as exc:
        with db.transaction() as conn:
            checkout._release(conn, order["id"], o["hold_id"], "checkout_error", "cancelled")
        raise WaitlistError("We couldn't open the payment page. Please try again in a minute.") from exc
    with db.transaction() as conn:
        conn.execute(text("""
            INSERT INTO checkout_sessions (order_id, seat_hold_id, stripe_checkout_session_id, url, stripe_expires_at)
            VALUES (:o, :h, :cs, :url, to_timestamp(:exp))
        """), {"o": order["id"], "h": o["hold_id"], "cs": cs["id"], "url": cs.get("url"), "exp": expires_at})
    return cs["url"]


def converted(conn: Connection, hold_id: int, order_id: int) -> None:
    """Paid for an offered seat (called while the payment is confirmed): the offer is accepted, the entry
    is done, and the seat keeps the entry's GHL opportunity (Waitlisted -> Pending)."""
    row = conn.execute(text("""
        UPDATE waitlist_offers SET status = 'accepted', accepted_at = now(), order_id = :o
         WHERE seat_hold_id = :h RETURNING id, waitlist_entry_id
    """), {"h": hold_id, "o": order_id}).mappings().first()
    if not row:
        return
    # The person who joined gets the "enrolled" email with the class details: the opportunity they already have moves
    # to Pending (no new one), so GHL's "opportunity created" confirmation doesn't run for them. Same key as the
    # saved-card path (_enrolled), so it's sent once.
    from .integrations.outbox import enqueue
    paid = conn.execute(text("SELECT total_cents FROM orders WHERE id = :o"), {"o": order_id}).scalar()
    enqueue(conn, "ghl", "waitlist_notice", key=f"ghl-waitlist-enrolled-{row['id']}", entity_type="waitlist_entry",
            entity_id=row["waitlist_entry_id"],
            payload={"entry_id": row["waitlist_entry_id"], "kind": "enrolled", "amount_cents": paid,
                     "order_id": order_id})
    entry = conn.execute(text("""
        UPDATE waitlist_entries SET status = 'converted', status_changed_at = now() WHERE id = :e
        RETURNING email, ghl_opportunity_id
    """), {"e": row["waitlist_entry_id"]}).mappings().one()
    if entry["ghl_opportunity_id"]:
        conn.execute(text("""
            UPDATE registrations SET ghl_opportunity_id = :opp
             WHERE id = (SELECT id FROM registrations WHERE order_id = :o
                          ORDER BY (attendee_email = :em) DESC, id LIMIT 1)
               AND ghl_opportunity_id IS NULL
               AND NOT EXISTS (SELECT 1 FROM registrations x WHERE x.ghl_opportunity_id = :opp)
        """), {"opp": entry["ghl_opportunity_id"], "o": order_id, "em": entry["email"]})


# --- Staff: remove someone, re-offer after "Offer expired" ------------------------------------

def _entry_for_staff(conn: Connection, entry_id: int, permission: str) -> dict:
    e = conn.execute(text("""
        SELECT w.id, w.status, w.party_size, w.session_id, s.metro_id, s.starts_at, s.time_zone, s.location_type
          FROM waitlist_entries w JOIN sessions s ON s.id = w.session_id
         WHERE w.id = :id FOR NO KEY UPDATE OF w
    """), {"id": entry_id}).mappings().first()
    if e is None:
        raise WaitlistError("That person isn't on the waiting list any more.")
    if not auth.current_user().can(permission, e["metro_id"]):
        raise WaitlistError("Your role can't change waiting lists in this city.")
    return dict(e)


def remove(entry_id: int, why: str) -> None:
    with db.transaction() as conn:
        e = _entry_for_staff(conn, entry_id, "waitlist.manage")
        if e["status"] not in LIVE:
            raise WaitlistError("This person is no longer waiting.")
        for o in conn.execute(text("""SELECT id, seat_hold_id, waitlist_entry_id, kind, status FROM waitlist_offers
                                       WHERE waitlist_entry_id = :e AND status IN ('queued', 'sent')"""),
                              {"e": entry_id}).mappings().all():
            if o["kind"] == "auto_charge" and o["status"] == "sent":
                raise WaitlistError("Their card is being charged for a seat right now. Try again in a minute.")
            _withdraw(conn, o, "removed_from_list")
        conn.execute(text("UPDATE waitlist_entries SET status = 'removed', status_changed_at = now() WHERE id = :e"),
                     {"e": entry_id})
        audit.record(conn, "waitlist.remove", "waitlist_entry", entry_id, before={"status": e["status"]},
                     reason=why.strip()[:500] or None)
    offer_free_seats(e["session_id"])


def reoffer(entry_id: int) -> None:
    """Staff offer a free seat again to someone whose offer expired (not automatic, hub 9c)."""
    user = auth.current_user()
    with db.transaction() as conn:
        e = _entry_for_staff(conn, entry_id, "waitlist.manage")
        if e["status"] != "offer_expired":
            raise WaitlistError("Only someone whose offer expired can be offered a seat again.")
        cfg = _settings(conn)
        now = _now(conn)
        if now >= cutoff(e["starts_at"], e["time_zone"], e["location_type"], cfg):
            raise WaitlistError("The waiting list for this class has closed.")
        conn.execute(text("SELECT 1 FROM sessions WHERE id = :s FOR NO KEY UPDATE"), {"s": e["session_id"]})
        free = conn.execute(text("SELECT session_seats_available(:s)"), {"s": e["session_id"]}).scalar()
        if free < e["party_size"]:
            raise WaitlistError("There's no free seat for them right now.")
        _make_offer(conn, {"id": e["session_id"], "time_zone": e["time_zone"]}, e, cfg, now, trigger="manual",
                    user_id=user.id)
        audit.record(conn, "waitlist.reoffer", "waitlist_entry", entry_id, before={"status": "offer_expired"},
                     after={"status": "offered"})
    dispatch()
