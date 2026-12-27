"""Instructor bids: classes open for requests, instructors' requests, and NBC's choice (migration 0013).

What opens (the worker, `tick`):
  * a lead offer for every published class with no lead instructor (none assigned, none named in Airtable) that
    starts within `bids_days_ahead`;
  * a helper offer for a class at a two-instructor location that has its lead and is full at the one-instructor
    size, with no helper yet.
  In a HUB city (an active instructor has it as their HUB) a new offer is for that HUB's instructors only for
  `bids_hub_first_days`, then for every qualified instructor. The database decides who qualifies
  (bid_block_reason: a current certification for the course, a city they teach in, no clash, no time off).

Choosing (the NBC Ops Hub, through /api/v1):
  * a lead: the offer is 'chosen' and waits. Airtable's ASSIGN INSTRUCTOR still decides who leads a class and the
    booking app never writes it: when someone types the chosen name there, the sync makes the assignment and the
    database awards the offer (trg_assignment_settles_offer);
  * a helper: assigned at once (nothing in Airtable assigns helpers), which awards the offer the same way.

What closes: the class is cancelled, unpublished or starts; Airtable names a lead (an open lead offer, or a chosen
one for someone else); staff close it (it isn't reopened by itself).

Notices go through GHL, never from the booking app: once a day after `bids_notice_hour` (Eastern) each instructor
with a portal account gets the open classes newly open to them (outbox 'instructor_open_classes'), and a winner
gets 'instructor_class_awarded'. GHL workflows started by the tags send the emails. Test instructors (the test
site's made-up @instructors.example.test addresses, app/testdata.py) get no notices: those addresses reach nobody.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

from . import audit, auth, db
from .integrations import outbox

ET = ZoneInfo("America/New_York")
CLOSED_BY_STAFF = "Closed by NBC staff"
ROLE_LABEL = {"lead": "Lead instructor", "co": "Helper instructor"}
REQUEST_LABEL = {"pending": "Requested", "chosen": "Chosen (being confirmed)", "awarded": "You got this class",
                 "declined": "Not chosen", "withdrawn": "Withdrawn", "closed": "Closed"}


class BidError(ValueError):
    """Why a bid action can't be done, worded for the person doing it."""


def _db_message(exc: DBAPIError) -> str:
    return str(getattr(exc, "orig", exc)).split("\n")[0]


def settings() -> dict:
    rows = {r["key"]: r["value"] for r in db.fetch_all(
        "SELECT key, value FROM app_settings WHERE key IN ('bids_hub_first_days', 'bids_days_ahead', "
        "'bids_notice_hour', 'bids_notice_last_on')")}

    def num(k: str, default: int) -> int:
        v = rows.get(k)
        return int(v) if isinstance(v, (int, float)) else default
    return {"hub_first_days": num("bids_hub_first_days", 7), "days_ahead": num("bids_days_ahead", 120),
            "notice_hour": num("bids_notice_hour", 9), "notice_last_on": rows.get("bids_notice_last_on")}


# --- The worker ----------------------------------------------------------------------------------

_HUB_UNTIL = """CASE WHEN EXISTS (SELECT 1 FROM instructors h WHERE h.hub_metro_id = s.metro_id AND h.status = 'active'
                                   AND h.source_deleted_at IS NULL)
                     THEN now() + make_interval(days => :hub_days) END"""
_STAFF_CLOSED = """EXISTS (SELECT 1 FROM class_offers x WHERE x.session_id = s.id AND x.role = :role
                            AND x.status = 'cancelled' AND x.closed_reason LIKE :staff || '%')"""


def open_offers(conn: Connection, cfg: dict) -> int:
    """Open the lead and helper offers that should be open; returns how many were opened."""
    made = conn.execute(text(f"""
        INSERT INTO class_offers (session_id, role, rate_cents, priority_until)
        SELECT s.id, 'lead', coalesce(rc.rate_cents, 0), {_HUB_UNTIL}
          FROM sessions s
          LEFT JOIN rate_card rc ON rc.course_family_id = s.course_family_id AND rc.role = 'lead'
                                AND rc.effective @> s.local_date
         WHERE s.status = 'scheduled' AND s.is_published AND s.source_deleted_at IS NULL
           AND s.starts_at > now() AND s.starts_at < now() + make_interval(days => :ahead)
           AND coalesce(trim(s.airtable_lead_instructor), '') = ''
           AND NOT EXISTS (SELECT 1 FROM assignments a WHERE a.session_id = s.id AND a.role = 'lead'
                             AND a.status IN ('assigned', 'completed'))
           AND NOT EXISTS (SELECT 1 FROM class_offers o WHERE o.session_id = s.id AND o.role = 'lead'
                             AND o.status IN ('open', 'chosen'))
           AND NOT {_STAFF_CLOSED.replace(':role', "'lead'")}
        ON CONFLICT DO NOTHING
    """), {"hub_days": cfg["hub_first_days"], "ahead": cfg["days_ahead"], "staff": CLOSED_BY_STAFF}).rowcount
    made += conn.execute(text(f"""
        INSERT INTO class_offers (session_id, role, rate_cents, priority_until)
        SELECT s.id, 'co', coalesce(rc.rate_cents, 0), {_HUB_UNTIL}
          FROM sessions s
          JOIN session_availability av ON av.session_id = s.id
          LEFT JOIN rate_card rc ON rc.course_family_id = s.course_family_id AND rc.role = 'co'
                                AND rc.effective @> s.local_date
         WHERE s.status = 'scheduled' AND s.is_published AND s.source_deleted_at IS NULL
           AND s.starts_at > now() AND s.starts_at < now() + make_interval(days => :ahead)
           AND s.location_type = 'co_instructor' AND s.room_max_student_count > s.one_instructor_max
           AND coalesce(trim(s.airtable_co_instructor), '') = ''
           AND av.sold_seats + av.held_seats >= s.one_instructor_max
           AND EXISTS (SELECT 1 FROM assignments a WHERE a.session_id = s.id AND a.role = 'lead' AND a.status = 'assigned')
           AND NOT EXISTS (SELECT 1 FROM assignments a WHERE a.session_id = s.id AND a.role = 'co'
                             AND a.status IN ('assigned', 'completed'))
           AND NOT EXISTS (SELECT 1 FROM class_offers o WHERE o.session_id = s.id AND o.role = 'co'
                             AND o.status IN ('open', 'chosen'))
           AND NOT {_STAFF_CLOSED.replace(':role', "'co'")}
        ON CONFLICT DO NOTHING
    """), {"hub_days": cfg["hub_first_days"], "ahead": cfg["days_ahead"], "staff": CLOSED_BY_STAFF}).rowcount
    return made


def _close(conn: Connection, offer_ids: list[int], reason: str) -> int:
    if not offer_ids:
        return 0
    conn.execute(text("""UPDATE class_offer_requests SET status = 'closed', decided_at = now()
                          WHERE class_offer_id = ANY(:ids) AND status IN ('pending', 'chosen')"""), {"ids": offer_ids})
    return conn.execute(text("""UPDATE class_offers SET status = 'cancelled', closed_at = now(), closed_reason = :r
                                 WHERE id = ANY(:ids) AND status IN ('open', 'chosen')"""),
                        {"ids": offer_ids, "r": reason}).rowcount


def close_stale(conn: Connection) -> int:
    """Close live offers that no longer make sense; returns how many closed."""
    rows = conn.execute(text("""
        SELECT o.id, o.role, o.status,
               CASE WHEN s.status <> 'scheduled' OR s.source_deleted_at IS NOT NULL THEN 'The class is no longer on.'
                    WHEN NOT s.is_published THEN 'The class was taken off sale.'
                    WHEN s.starts_at <= now() THEN 'The class has started.'
                    WHEN o.role = 'lead' AND coalesce(trim(s.airtable_lead_instructor), '') <> ''
                         AND (o.status = 'open'
                              OR lower(trim(s.airtable_lead_instructor)) <> lower(coalesce(ci.full_name, ci.first_name || ' ' || ci.last_name)))
                      THEN 'An instructor is named in Airtable.'
                    WHEN o.role = 'co' AND NOT EXISTS (SELECT 1 FROM assignments a WHERE a.session_id = s.id
                                                         AND a.role = 'lead' AND a.status = 'assigned')
                      THEN 'The class has no lead instructor any more.'
                    WHEN o.role = 'co' AND coalesce(trim(s.airtable_co_instructor), '') <> ''
                      THEN 'A helper instructor is named in Airtable.'
               END AS why
          FROM class_offers o
          JOIN sessions s ON s.id = o.session_id
          LEFT JOIN class_offer_requests cr ON cr.id = o.chosen_request_id
          LEFT JOIN instructors ci ON ci.id = cr.instructor_id
         WHERE o.status IN ('open', 'chosen')
    """)).mappings().all()
    closed = 0
    by_reason: dict[str, list[int]] = {}
    for r in rows:
        if r["why"]:
            by_reason.setdefault(r["why"], []).append(r["id"])
    for why, ids in by_reason.items():
        closed += _close(conn, ids, why)
    return closed


def _eastern_today(now: datetime | None = None) -> tuple[str, int]:
    t = (now or datetime.now(ET)).astimezone(ET)
    return t.date().isoformat(), t.hour


def queue_open_class_notices(now: datetime | None = None) -> int:
    """Once a day after bids_notice_hour (Eastern): each instructor with a portal account and an email gets the
    open classes newly open to them, through GHL. Returns how many instructors were queued (None-free)."""
    cfg = settings()
    today, hour = _eastern_today(now)
    if hour < cfg["notice_hour"] or cfg["notice_last_on"] == today:
        return 0
    with db.transaction() as conn:
        claimed = conn.execute(text("""
            UPDATE app_settings SET value = to_jsonb(CAST(:d AS text)), updated_at = now()
             WHERE key = 'bids_notice_last_on' AND value IS DISTINCT FROM to_jsonb(CAST(:d AS text))
        """), {"d": today}).rowcount
        if not claimed:
            return 0
        pairs = conn.execute(text("""
            SELECT i.id AS instructor_id, o.id AS offer_id
              FROM class_offers o
              JOIN sessions s ON s.id = o.session_id
              JOIN instructors i ON i.status = 'active' AND i.source_deleted_at IS NULL
                                AND i.user_account_id IS NOT NULL AND i.email IS NOT NULL
                                AND i.email NOT ILIKE '%@instructors.example.test'
                                AND (i.home_metro_id = s.metro_id OR i.hub_metro_id = s.metro_id
                                     OR EXISTS (SELECT 1 FROM instructor_metros m
                                                 WHERE m.instructor_id = i.id AND m.metro_id = s.metro_id))
             WHERE o.status = 'open'
               AND NOT EXISTS (SELECT 1 FROM class_offer_notices n WHERE n.class_offer_id = o.id AND n.instructor_id = i.id)
               AND NOT EXISTS (SELECT 1 FROM class_offer_requests r WHERE r.class_offer_id = o.id AND r.instructor_id = i.id)
               AND bid_block_reason(i.id, o.id) IS NULL
             ORDER BY i.id, s.starts_at
        """)).mappings().all()
        per: dict[int, list[int]] = {}
        for p in pairs:
            per.setdefault(p["instructor_id"], []).append(p["offer_id"])
        for iid, offers in per.items():
            conn.execute(text("""INSERT INTO class_offer_notices (class_offer_id, instructor_id)
                                 SELECT unnest(CAST(:o AS bigint[])), :i ON CONFLICT DO NOTHING"""),
                         {"o": offers, "i": iid})
            outbox.enqueue(conn, "ghl", "instructor_open_classes", key=f"bids-notice:{iid}:{today}",
                           entity_type="instructor", entity_id=iid, payload={"instructor_id": iid, "offer_ids": offers})
    return len(per)


def queue_winner_notices() -> int:
    """Each newly awarded request: the winner's notice, through GHL."""
    with db.transaction() as conn:
        ids = list(conn.execute(text("""
            UPDATE class_offer_requests r SET awarded_notice_at = now()
              FROM instructors i
             WHERE r.status = 'awarded' AND r.awarded_notice_at IS NULL AND r.decided_at > now() - interval '7 days'
               AND i.id = r.instructor_id AND i.email IS NOT NULL
               AND i.email NOT ILIKE '%@instructors.example.test'
            RETURNING r.id
        """)).scalars())
        for rid in ids:
            outbox.enqueue(conn, "ghl", "instructor_class_awarded", key=f"bids-awarded:{rid}",
                           entity_type="class_offer_request", entity_id=rid, payload={"request_id": rid})
    return len(ids)


def tick(now: datetime | None = None) -> dict:
    """One pass of the worker: open and close offers, then queue notices."""
    cfg = settings()
    with db.transaction() as conn:
        closed = close_stale(conn)
        opened = open_offers(conn, cfg)
    out = {k: v for k, v in (("opened", opened), ("closed", closed),
                             ("notices", queue_open_class_notices(now)), ("winners", queue_winner_notices())) if v}
    return out


# --- The instructor's side (portal) ---------------------------------------------------------------

_CLASS_COLS = """o.id AS offer_id, o.role, o.rate_cents, o.priority_until, o.status AS offer_status,
                 s.public_id AS class_id, s.starts_at, s.ends_at, s.time_zone, s.local_date, cf.name AS course_name,
                 cf.code AS course_code, s.delivery_mode, si.name AS site_name, si.city AS site_city,
                 m.name AS city_name, m.state_code"""
_CLASS_JOINS = """JOIN sessions s ON s.id = o.session_id JOIN course_families cf ON cf.id = s.course_family_id
                  JOIN sites si ON si.id = s.site_id JOIN metros m ON m.id = s.metro_id"""


def open_for(instructor_id: int) -> list[dict]:
    """Classes this instructor may request now (not already requested), soonest first."""
    return db.fetch_all(f"""
        SELECT {_CLASS_COLS}
          FROM class_offers o {_CLASS_JOINS}
         WHERE o.status = 'open'
           AND NOT EXISTS (SELECT 1 FROM class_offer_requests r WHERE r.class_offer_id = o.id AND r.instructor_id = :i
                             AND r.status <> 'withdrawn')
           AND bid_block_reason(:i, o.id) IS NULL
         ORDER BY s.starts_at
    """, i=instructor_id)


MILES_CHOICES = (10, 25, 50, 100, 250)


def zip_point(zip_code: str) -> tuple[float, float] | None:
    """Where a ZIP code is, from NBC's own locations: the centre of the sites with that ZIP, else those sharing its
    first three digits (the same postal area). None when NBC has no location near it."""
    z = (zip_code or "").strip()[:5]
    if not z.isdigit() or len(z) != 5:
        return None
    for pattern in (z, z[:3] + "%"):
        row = db.fetch_one("""SELECT avg(latitude) AS lat, avg(longitude) AS lng FROM sites
                               WHERE postal_code LIKE :z AND latitude IS NOT NULL AND longitude IS NOT NULL""", z=pattern)
        if row and row["lat"] is not None:
            return float(row["lat"]), float(row["lng"])
    return None


def directory(instructor_id: int, point: tuple[float, float] | None, miles: int | None) -> list[dict]:
    """Every class open for requests, like a directory (Build checklist e37, decided 12/17), nearest first when a ZIP
    code is given, with the distance and, where this instructor can't request it, why (the database's own rules:
    cities they teach in, certifications, a clash, the HUB's first week). Classes they've requested already are left
    out (they're under "Your requests")."""
    lat, lng = point if point else (None, None)
    rows = db.fetch_all(f"""
        SELECT {_CLASS_COLS}, bid_block_reason(:i, o.id) AS blocked,
               CASE WHEN CAST(:lat AS float) IS NULL OR si.latitude IS NULL THEN NULL
                    ELSE 3958.8 * 2 * asin(sqrt(power(sin(radians((si.latitude - CAST(:lat AS float)) / 2)), 2)
                         + cos(radians(CAST(:lat AS float))) * cos(radians(si.latitude))
                         * power(sin(radians((si.longitude - CAST(:lng AS float)) / 2)), 2))) END AS miles
          FROM class_offers o {_CLASS_JOINS}
         WHERE o.status = 'open' AND s.status = 'scheduled' AND s.starts_at > now()
           AND NOT EXISTS (SELECT 1 FROM class_offer_requests r WHERE r.class_offer_id = o.id AND r.instructor_id = :i
                             AND r.status <> 'withdrawn')
         ORDER BY s.starts_at
         LIMIT 500
    """, i=instructor_id, lat=lat, lng=lng)
    if point and miles:
        rows = [r for r in rows if r["miles"] is not None and r["miles"] <= miles]
    if point:
        rows.sort(key=lambda r: (r["miles"] is None, r["miles"] or 0, r["starts_at"]))
    return rows


def hub_only_count(instructor_id: int) -> int:
    """Open classes in the instructor's cities that are HUB-only for now (shown as a count)."""
    return db.fetch_value("""
        SELECT count(*) FROM class_offers o JOIN sessions s ON s.id = o.session_id JOIN instructors i ON i.id = :i
         WHERE o.status = 'open' AND o.priority_until > now() AND i.hub_metro_id IS DISTINCT FROM s.metro_id
           AND (i.home_metro_id = s.metro_id OR EXISTS (SELECT 1 FROM instructor_metros m
                                                         WHERE m.instructor_id = i.id AND m.metro_id = s.metro_id))
    """, i=instructor_id) or 0


def my_bids(instructor_id: int) -> list[dict]:
    """This instructor's requests for classes not yet past (and the last 30 days), newest class first."""
    rows = db.fetch_all(f"""
        SELECT r.id AS request_id, r.status, r.requested_at, r.decided_at, o.closed_reason, {_CLASS_COLS}
          FROM class_offer_requests r JOIN class_offers o ON o.id = r.class_offer_id {_CLASS_JOINS}
         WHERE r.instructor_id = :i AND s.starts_at > now() - interval '30 days'
         ORDER BY s.starts_at DESC
    """, i=instructor_id)
    for r in rows:
        r["label"] = REQUEST_LABEL.get(r["status"], r["status"])
    return rows


def _rank_inputs(conn: Connection, instructor_id: int, offer_id: int) -> dict:
    """The facts NBC sees beside a request (no score: NBC chooses)."""
    return dict(conn.execute(text("""
        SELECT i.performance_tier AS tier, i.reliability_score AS reliability,
               (i.hub_metro_id = s.metro_id) AS hub_member,
               EXISTS (SELECT 1 FROM instructor_locations l WHERE l.instructor_id = i.id AND l.site_id = s.site_id
                         AND l.relation = 'taught') AS taught_here,
               EXISTS (SELECT 1 FROM instructor_locations l WHERE l.instructor_id = i.id AND l.site_id = s.site_id
                         AND l.relation = 'pre_approved') AS pre_approved_here,
               (SELECT count(*) FROM assignments a JOIN sessions x ON x.id = a.session_id
                 WHERE a.instructor_id = i.id AND a.status = 'assigned'
                   AND x.starts_at BETWEEN now() AND now() + interval '30 days') AS classes_next_30_days,
               (SELECT max(c.expires_on) FROM instructor_certs c
                  JOIN cert_type_course_families ct ON ct.cert_type = c.cert_type
                 WHERE c.instructor_id = i.id AND ct.course_family_id = s.course_family_id) AS cert_expires_on
          FROM instructors i, class_offers o JOIN sessions s ON s.id = o.session_id
         WHERE i.id = :i AND o.id = :o
    """), {"i": instructor_id, "o": offer_id}).mappings().one())


def request_class(instructor_id: int, offer_id: int) -> int:
    """The instructor asks for an open class (again, if they had withdrawn). Returns the request id."""
    import json
    from sqlalchemy.exc import NoResultFound
    try:
        with db.transaction() as conn:
            if not conn.execute(text("SELECT 1 FROM class_offers WHERE id = :o"), {"o": offer_id}).first():
                raise BidError("This class is no longer open for requests.")
            inputs = _rank_inputs(conn, instructor_id, offer_id)
            inputs["cert_expires_on"] = inputs["cert_expires_on"].isoformat() if inputs["cert_expires_on"] else None
            inputs["reliability"] = float(inputs["reliability"]) if inputs["reliability"] is not None else None
            return conn.execute(text("""
                INSERT INTO class_offer_requests (class_offer_id, instructor_id, rank_inputs)
                VALUES (:o, :i, CAST(:r AS jsonb))
                ON CONFLICT (class_offer_id, instructor_id) DO UPDATE
                   SET status = 'pending', requested_at = now(), decided_at = NULL, rank_inputs = EXCLUDED.rank_inputs
                 WHERE class_offer_requests.status = 'withdrawn'
                RETURNING id
            """), {"o": offer_id, "i": instructor_id, "r": json.dumps(inputs)}).scalar_one()
    except DBAPIError as exc:
        raise BidError(_db_message(exc)) from exc
    except NoResultFound as exc:          # the request exists and wasn't withdrawn
        raise BidError("You've already requested this class.") from exc


def withdraw(instructor_id: int, request_id: int) -> None:
    """The instructor takes their request back (a chosen one too: the class opens again)."""
    with db.transaction() as conn:
        r = conn.execute(text("""SELECT r.id, r.status, r.class_offer_id FROM class_offer_requests r
                                  WHERE r.id = :r AND r.instructor_id = :i FOR NO KEY UPDATE"""),
                         {"r": request_id, "i": instructor_id}).mappings().first()
        if not r or r["status"] not in ("pending", "chosen"):
            raise BidError("This request can't be withdrawn any more.")
        if r["status"] == "chosen":
            conn.execute(text("""UPDATE class_offers SET status = 'open', chosen_request_id = NULL,
                                        chosen_by_user_id = NULL, chosen_at = NULL
                                  WHERE id = :o AND status = 'chosen' AND chosen_request_id = :r"""),
                         {"o": r["class_offer_id"], "r": request_id})
        conn.execute(text("UPDATE class_offer_requests SET status = 'withdrawn', decided_at = now() WHERE id = :r"),
                     {"r": request_id})


# --- NBC's side (the Ops Hub through /api/v1) ------------------------------------------------------

def _offer(conn: Connection, offer_id: int) -> dict:
    o = conn.execute(text("""SELECT o.*, s.metro_id, s.public_id AS class_id FROM class_offers o
                               JOIN sessions s ON s.id = o.session_id
                              WHERE o.id = :o FOR NO KEY UPDATE OF o"""), {"o": offer_id}).mappings().first()
    if not o:
        raise BidError("There's no such offer.")
    return dict(o)


def choose(offer_id: int, request_id: int) -> dict:
    """Pick a request. A lead waits for Airtable; a helper is assigned at once."""
    user = auth.current_user()
    try:
        with db.transaction() as conn:
            o = _offer(conn, offer_id)
            if o["status"] not in ("open", "chosen"):
                raise BidError("This offer is closed.")
            conn.execute(text("""UPDATE class_offer_requests SET status = 'pending'
                                  WHERE class_offer_id = :o AND status = 'chosen' AND id <> :r"""),
                         {"o": offer_id, "r": request_id})
            conn.execute(text("""UPDATE class_offers SET status = 'chosen', chosen_request_id = :r, chosen_by_user_id = :u,
                                        chosen_at = now() WHERE id = :o"""),
                         {"o": offer_id, "r": request_id, "u": user.id})
            conn.execute(text("UPDATE class_offer_requests SET status = 'chosen' WHERE id = :r"), {"r": request_id})
            who = conn.execute(text("""SELECT i.id, coalesce(i.full_name, i.first_name || ' ' || i.last_name) AS name
                                         FROM class_offer_requests r JOIN instructors i ON i.id = r.instructor_id
                                        WHERE r.id = :r"""), {"r": request_id}).mappings().one()
            if o["role"] == "co":
                conn.execute(text("""INSERT INTO assignments (session_id, instructor_id, role, source, rate_cents,
                                                              awarded_by_user_id, class_offer_request_id)
                                     VALUES (:s, :i, 'co', 'console', :rate, :u, :r)"""),
                             {"s": o["session_id"], "i": who["id"], "rate": o["rate_cents"], "u": user.id, "r": request_id})
            audit.record(conn, "bid.choose", "class_offer", offer_id,
                         before={"status": o["status"], "chosen_request_id": o["chosen_request_id"]},
                         after={"request_id": request_id, "instructor": who["name"], "role": o["role"]})
            state = conn.execute(text("SELECT status FROM class_offers WHERE id = :o"), {"o": offer_id}).scalar_one()
    except DBAPIError as exc:
        raise BidError(_db_message(exc)) from exc
    if o["role"] == "lead":
        msg = (f"Chosen. Waiting for Airtable: put {who['name']} in ASSIGN INSTRUCTOR for this class. "
               "The next sync assigns them and they're told they got it.")
    else:
        msg = f"{who['name']} is the helper instructor for this class."
    return {"offer_id": offer_id, "status": state, "instructor": who["name"], "message": msg}


def unchoose(offer_id: int) -> dict:
    """Undo a choice that is still waiting for Airtable (the class is open for requests again)."""
    with db.transaction() as conn:
        o = _offer(conn, offer_id)
        if o["status"] != "chosen":
            raise BidError("Only a choice that is still waiting can be undone.")
        conn.execute(text("UPDATE class_offer_requests SET status = 'pending' WHERE id = :r AND status = 'chosen'"),
                     {"r": o["chosen_request_id"]})
        conn.execute(text("""UPDATE class_offers SET status = 'open', chosen_request_id = NULL, chosen_by_user_id = NULL,
                                    chosen_at = NULL WHERE id = :o"""), {"o": offer_id})
        audit.record(conn, "bid.unchoose", "class_offer", offer_id, before={"chosen_request_id": o["chosen_request_id"]})
    return {"offer_id": offer_id, "status": "open"}


def close(offer_id: int, reason: str = "") -> dict:
    """Staff close an offer (it isn't opened again by itself; open it by hand if needed)."""
    why = CLOSED_BY_STAFF + (f": {reason.strip()[:200]}" if reason.strip() else ".")
    with db.transaction() as conn:
        o = _offer(conn, offer_id)
        if o["status"] not in ("open", "chosen"):
            raise BidError("This offer is already closed.")
        _close(conn, [offer_id], why)
        audit.record(conn, "bid.close", "class_offer", offer_id, before={"status": o["status"]}, reason=reason or None)
    return {"offer_id": offer_id, "status": "cancelled", "reason": why}


def open_by_hand(class_public_id: str, role: str) -> dict:
    """Staff open a class for requests (e.g. one they closed, or a helper slot before it's full)."""
    if role not in ROLE_LABEL:
        raise BidError("role is lead or co.")
    cfg = settings()
    try:
        with db.transaction() as conn:
            s = conn.execute(text("""SELECT s.id, s.status, s.starts_at > now() AS future FROM sessions s
                                      WHERE s.public_id = CAST(:p AS uuid)"""), {"p": class_public_id}).mappings().first()
            if not s or s["status"] != "scheduled" or not s["future"]:
                raise BidError("Only a class that is still to come can be opened for requests.")
            if conn.execute(text("""SELECT 1 FROM assignments WHERE session_id = :s AND role = :r AND status = 'assigned'"""),
                            {"s": s["id"], "r": role}).first():
                raise BidError("This class already has that instructor.")
            oid = conn.execute(text(f"""
                INSERT INTO class_offers (session_id, role, rate_cents, priority_until, created_by_user_id)
                SELECT s.id, :role, coalesce(rc.rate_cents, 0), {_HUB_UNTIL}, :u
                  FROM sessions s LEFT JOIN rate_card rc ON rc.course_family_id = s.course_family_id AND rc.role = :role
                                                        AND rc.effective @> s.local_date
                 WHERE s.id = :s RETURNING id
            """), {"s": s["id"], "role": role, "hub_days": cfg["hub_first_days"], "u": auth.current_user().id}).scalar_one()
            audit.record(conn, "bid.open", "class_offer", oid, after={"class": class_public_id, "role": role})
    except DBAPIError as exc:
        if "class_offers_one_open" in str(exc.orig):
            raise BidError("This class is already open for requests.") from exc
        raise BidError(_db_message(exc)) from exc
    return {"offer_id": oid, "status": "open"}


def feed(uid: int, lim: int, after: int, statuses: list[str]) -> list[dict]:
    """Offers with their class and every request (newest offers last), for the Ops Hub's Bidding desk."""
    rows = db.fetch_all(f"""
        SELECT o.id AS seq, o.id AS offer_id, o.role, o.status, o.rate_cents, o.priority_until, o.opened_at,
               o.closed_at, o.closed_reason, o.chosen_at, cu.display_name AS chosen_by, o.updated_at,
               s.public_id AS class_id, s.starts_at, s.ends_at, s.time_zone, s.local_date, s.status AS class_status,
               cf.code AS course_family, cf.name AS course_family_name, si.name AS site_name, si.city AS site_city,
               m.name AS city_name, m.state_code, lis.location_name AS airtable_location_name,
               s.airtable_lead_instructor,
               (SELECT json_agg(json_build_object(
                         'request_id', r.id, 'status', r.status, 'requested_at', r.requested_at,
                         'decided_at', r.decided_at, 'chosen', r.id = o.chosen_request_id,
                         'instructor_id', i.public_id,
                         'name', coalesce(i.full_name, i.first_name || ' ' || i.last_name),
                         'email', i.email, 'phone', i.phone_e164, 'city', i.city, 'state', i.state,
                         'facts', r.rank_inputs) ORDER BY r.requested_at)
                  FROM class_offer_requests r JOIN instructors i ON i.id = r.instructor_id
                 WHERE r.class_offer_id = o.id) AS requests
          FROM class_offers o
          JOIN sessions s ON s.id = o.session_id
          JOIN course_families cf ON cf.id = s.course_family_id
          JOIN sites si ON si.id = s.site_id
          JOIN metros m ON m.id = s.metro_id
          LEFT JOIN location_instructor_settings lis ON lis.site_id = s.site_id
          LEFT JOIN user_accounts cu ON cu.id = o.chosen_by_user_id
         WHERE user_has_permission(:uid, 'teaching.coverage_view', s.metro_id)
           AND o.status = ANY(:st) AND o.id > :after
         ORDER BY o.id LIMIT :lim
    """, uid=uid, st=statuses, after=after, lim=lim)
    for r in rows:
        r["requests"] = r["requests"] or []
    return rows
