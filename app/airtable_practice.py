"""Pretend Airtable edits (test site only, 12/29): try what happens when a class is cancelled, or moved to a new date,
time or place, in Airtable, without touching the real base.

A change is kept in airtable_practice_changes against the class's Class Schedule row(s). Every Airtable sync on the
test site reads the real row and then lays the change over it (airtable_sync._lay_practice_changes), so the engine
reacts exactly as it does to a real edit: a cancelled class is cancelled, its students are moved to 'Pick a new
class' and told, its instructors are released and told (class_changes.notify_cancelled, on the worker's next pass);
a moved class keeps its seats and everyone booked or teaching is told (airtable_sync._tell_class_moved). "Undo"
removes the change and syncs the row again, which puts the real Airtable values back (a moved class is moved back,
and that is told too; a cancelled class comes back on, its seats stay as they are).

The worker's sync runs every few minutes; making or undoing a change syncs that class at once.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime

from sqlalchemy import text

from . import audit, db
from .testdata import TestDataError, refused

CANCEL_STATUS = "CANCELLED - Practice (test site)"


def _guard() -> None:
    why = refused()
    if why:
        raise TestDataError(why)


def classes(limit: int = 60) -> list[dict]:
    """Upcoming Airtable classes that can be changed, those with students (the testers' first) at the top."""
    from .team_testing import REAL_EMAILS
    real = [e for inboxes in REAL_EMAILS.values() for e in inboxes.values()]
    return db.fetch_all("""
        SELECT s.id, s.public_id, s.starts_at, s.time_zone, s.status, cf.name AS course, si.name AS site, m.name AS city,
               s.metro_id, s.site_id,
               (SELECT count(*) FROM registrations r WHERE r.session_id = s.id
                   AND r.status IN ('confirmed', 'awaiting_payment')) AS booked,
               (SELECT count(*) FROM registrations r WHERE r.session_id = s.id
                   AND r.status IN ('confirmed', 'awaiting_payment') AND lower(r.attendee_email) = ANY(:real)) AS mine,
               (SELECT count(*) FROM assignments a WHERE a.session_id = s.id AND a.status = 'assigned') AS teaching
          FROM sessions s JOIN course_families cf ON cf.id = s.course_family_id JOIN sites si ON si.id = s.site_id
          JOIN metros m ON m.id = s.metro_id
         WHERE s.status = 'scheduled' AND s.starts_at > now() + interval '1 day'
           AND s.starts_at < now() + interval '75 days' AND NOT si.is_virtual
           AND EXISTS (SELECT 1 FROM session_airtable_records sar WHERE sar.session_id = s.id)
           AND NOT EXISTS (SELECT 1 FROM airtable_practice_changes c WHERE c.session_id = s.id)
         ORDER BY (SELECT count(*) FROM registrations r WHERE r.session_id = s.id
                      AND lower(r.attendee_email) = ANY(:real)) > 0 DESC,
                  (SELECT count(*) FROM registrations r WHERE r.session_id = s.id
                      AND r.status IN ('confirmed', 'awaiting_payment')) > 0 DESC, s.starts_at
         LIMIT :n""", real=[e.lower() for e in real], n=limit)


def other_sites(metro_id: int, site_id: int) -> list[dict]:
    """Places a class can move to: the city's other active (Airtable) locations."""
    return db.fetch_all("""SELECT id, name FROM sites WHERE metro_id = :m AND id <> :s AND is_active
                              AND airtable_record_id IS NOT NULL AND NOT is_virtual ORDER BY name""",
                        m=metro_id, s=site_id)


def sites_by_city(rows: list[dict]) -> dict[int, list[dict]]:
    out: dict[int, list[dict]] = {}
    for r in rows:
        if r["metro_id"] not in out:
            out[r["metro_id"]] = other_sites(r["metro_id"], r["site_id"])
    return out


def changes() -> list[dict]:
    """Pretend edits in force, one line per class."""
    rows = db.fetch_all("""
        SELECT DISTINCT ON (c.session_id) c.session_id, c.fields, c.created_at, s.public_id, s.starts_at, s.time_zone,
               s.status, s.previous_starts_at, cf.name AS course, si.name AS site, m.name AS city,
               (SELECT count(*) FROM registrations r WHERE r.session_id = s.id
                   AND r.status IN ('confirmed', 'awaiting_payment', 'displaced')) AS booked
          FROM airtable_practice_changes c JOIN sessions s ON s.id = c.session_id
          JOIN course_families cf ON cf.id = s.course_family_id JOIN sites si ON si.id = s.site_id
          JOIN metros m ON m.id = s.metro_id
         ORDER BY c.session_id, c.created_at""")
    for r in rows:
        f = r["fields"] or {}
        said = []
        if any(str(x).lower().startswith("cancelled") for x in f.get("status") or []):
            said.append("cancelled")
        if f.get("date") or f.get("start_time"):
            said.append("moved to " + " ".join(x for x in (f.get("date"), f.get("start_time")) if x))
        if f.get("location_name"):
            said.append("moved to " + f["location_name"])
        if f.get("lead_instructor"):
            said.append("taught by " + f["lead_instructor"] + " (test instructor)")
        r["what"] = ", ".join(said) or "changed"
    return rows


def _records(conn, session_id: int) -> list[str]:
    return list(conn.execute(text("SELECT airtable_record_id FROM session_airtable_records WHERE session_id = :s "
                                  "ORDER BY airtable_record_id"), {"s": session_id}).scalars())


def make(user_id: int, public_id: str, kind: str, *, day: str = "", clock: str = "", site_id: str = "") -> dict:
    """kind: cancel, time (a new date and/or start time) or place (another location in the same city)."""
    _guard()
    from .integrations import airtable_sync
    s = db.fetch_one("""SELECT s.id, s.status, s.metro_id, s.site_id, s.airtable_status, s.starts_at, s.time_zone
                          FROM sessions s WHERE s.public_id = CAST(:p AS uuid)""", p=public_id) \
        if re.fullmatch(r"[0-9a-fA-F-]{36}", public_id or "") else None
    if s is None:
        raise TestDataError("Pick a class.")
    if s["status"] != "scheduled":
        raise TestDataError("That class isn't on any more.")
    fields: dict = {}
    if kind == "cancel":
        fields["status"] = [x for x in (s["airtable_status"] or []) if not x.lower().startswith("cancelled")] \
            + [CANCEL_STATUS]
    elif kind == "time":
        d = day.strip()
        t = clock.strip()
        if not d and not t:
            raise TestDataError("Give a new date, a new start time, or both.")
        if d:
            try:
                when = date.fromisoformat(d)
            except ValueError:
                raise TestDataError("The date should look like 2027-01-20.") from None
            if when <= date.today():
                raise TestDataError("Pick a date after today.")
            fields["date"] = when.isoformat()
        if t:
            try:
                fields["start_time"] = datetime.strptime(t, "%H:%M").strftime("%-I:%M %p")
            except ValueError:
                raise TestDataError("The start time should look like 10:30.") from None
    elif kind == "place":
        site = db.fetch_one("""SELECT id, name, airtable_record_id FROM sites WHERE id = :i AND metro_id = :m
                                 AND airtable_record_id IS NOT NULL""",
                            i=int(site_id) if str(site_id).isdigit() else 0, m=s["metro_id"])
        if site is None or site["id"] == s["site_id"]:
            raise TestDataError("Pick another place in the same city (a class can't change city).")
        fields["location"] = [site["airtable_record_id"]]
        fields["location_name"] = site["name"]
    else:
        raise TestDataError("Pick what to change.")
    with db.transaction() as conn:
        records = _records(conn, s["id"])
        if not records:
            raise TestDataError("That class didn't come from Airtable.")
        earlier = {r: f for r, f in conn.execute(text(
            "SELECT airtable_record_id, fields FROM airtable_practice_changes WHERE airtable_record_id = ANY(:r)"),
            {"r": records}).all()}
        for rid in records:                    # every row of the class (A&P and Adult rows), so they agree
            conn.execute(text("""
                INSERT INTO airtable_practice_changes (airtable_record_id, session_id, fields, made_by_user_id)
                VALUES (:r, :s, CAST(:f AS jsonb), :u)
                ON CONFLICT (airtable_record_id) DO UPDATE
                   SET fields = airtable_practice_changes.fields || EXCLUDED.fields, made_by_user_id = :u,
                       updated_at = now()
            """), {"r": rid, "s": s["id"], "f": json.dumps(fields), "u": user_id})
        audit.record(conn, "test_data.airtable_practice_change", "session", s["id"],
                     after={"kind": kind, "fields": fields, "records": records})
    stats = airtable_sync.run("manual", user_id=user_id, record_id=records[0])
    after = _after(s["id"])
    took = {"cancel": after["status"] == "cancelled",
            "time": after["starts_at"] != s["starts_at"] or "date" not in fields and "start_time" not in fields,
            "place": after["site_id"] != s["site_id"]}[kind]
    if not took:
        # The engine refused it, as it would a real Airtable edit (another class in that room then, the instructor
        # teaching elsewhere, ...): put back what was there before and say why.
        why = db.fetch_value("""SELECT message FROM integration_issues WHERE source = 'airtable' AND resolved_at IS NULL
                                   AND external_ref = ANY(:r) ORDER BY last_seen_at DESC LIMIT 1""", r=records)
        from .integrations import runs
        with db.transaction() as conn:
            for rid in records:
                if rid in earlier:
                    conn.execute(text("UPDATE airtable_practice_changes SET fields = CAST(:f AS jsonb), updated_at = now() "
                                      "WHERE airtable_record_id = :r"), {"r": rid, "f": json.dumps(earlier[rid])})
                else:
                    conn.execute(text("DELETE FROM airtable_practice_changes WHERE airtable_record_id = :r"), {"r": rid})
                runs.resolve(conn, source="airtable", external_ref=rid)
        reason = (why or "").split(": ", 1)[-1] or "it broke one of the booking rules."
        raise TestDataError(f"The booking engine refused that change, as it would the same edit in Airtable: {reason} "
                            "Nothing was changed. Try another time or place.")
    return {"kind": kind, "stats": stats, **after}


def undo(user_id: int, session_id: int) -> dict:
    _guard()
    from .integrations import airtable_sync
    with db.transaction() as conn:
        records = list(conn.execute(text("DELETE FROM airtable_practice_changes WHERE session_id = :s "
                                         "RETURNING airtable_record_id"), {"s": session_id}).scalars())
        if not records:
            raise TestDataError("That change was already undone.")
        audit.record(conn, "test_data.airtable_practice_undo", "session", session_id, after={"records": records})
    stats = airtable_sync.run("manual", user_id=user_id, record_id=records[0])
    restored = _reset_class(session_id)
    return {"stats": stats, "restored": restored, **_after(session_id)}


def undo_all(user_id: int) -> int:
    """Undo every pretend change (Reset all). Returns how many classes were put back."""
    _guard()
    sessions = [r["session_id"] for r in db.fetch_all("SELECT DISTINCT session_id FROM airtable_practice_changes")]
    for sid in sessions:
        try:
            undo(user_id, sid)
        except TestDataError:
            pass                                 # undone meanwhile
    return len(sessions)


def _reset_class(session_id: int) -> dict:
    """After Undo (12/29), put the class back as it was before the pretend change, so the same test can be run again:
    seats a pretend cancellation sent to 'Pick a new class' are booked in it again, its released instructors are
    assigned again, and the emails already sent for it may be sent again next time (their send records are kept,
    renamed, instead of blocking a repeat)."""
    out = {"seats": 0, "instructors": 0}
    with db.transaction() as conn:
        s = conn.execute(text("SELECT id, status FROM sessions WHERE id = :s FOR NO KEY UPDATE"),
                         {"s": session_id}).mappings().first()
        if s is None or s["status"] != "scheduled":
            return out
        out["seats"] = len(conn.execute(text("""
            UPDATE registrations SET status = 'confirmed'
             WHERE session_id = :s AND status = 'displaced' RETURNING id"""), {"s": session_id}).scalars().all())
        for aid in conn.execute(text("""SELECT id FROM assignments WHERE session_id = :s AND status = 'removed'
                                         AND release_reason = 'class_cancelled' ORDER BY id"""),
                                {"s": session_id}).scalars().all():
            try:
                with conn.begin_nested():        # the instructor may have taken another class at that time since
                    conn.execute(text("""UPDATE assignments SET status = 'assigned', released_at = NULL,
                                                released_by = NULL, release_reason = NULL WHERE id = :a"""), {"a": aid})
                out["instructors"] += 1
            except Exception:                    # noqa: BLE001 - the database refused it: leave that one released
                pass
        conn.execute(text("UPDATE sessions SET cancel_notified_at = NULL WHERE id = :s"), {"s": session_id})
        aids = [str(a) for a in conn.execute(text("SELECT id FROM assignments WHERE session_id = :s"),
                                             {"s": session_id}).scalars()]
        conn.execute(text("""
            UPDATE outbox_jobs SET idempotency_key = idempotency_key || '#reset-' || id::text
             WHERE status NOT IN ('pending', 'running')
               AND (idempotency_key LIKE :c OR idempotency_key LIKE :m
                    OR idempotency_key = ANY(:ic) OR split_part(idempotency_key, '-', 5) = ANY(:aids)
                       AND idempotency_key LIKE 'ghl-airtable-instr-moved-%')
               AND idempotency_key NOT LIKE '%#reset-%'
        """), {"c": f"ghl-cancelled-{session_id}-%", "m": f"ghl-airtable-moved-{session_id}-%",
               "ic": [f"ghl-instr-cancelled-{a}" for a in aids], "aids": aids or ["0"]})
        audit.record(conn, "test_data.airtable_practice_reset", "session", session_id, after=out)
    return out


def _after(session_id: int) -> dict:
    """What the class looks like now and what was queued for it, for the message on the page."""
    s = db.fetch_one("SELECT status, starts_at, time_zone, site_id FROM sessions WHERE id = :s", s=session_id) or {}
    told = db.fetch_value("""
        SELECT count(*) FROM outbox_jobs WHERE created_at > now() - interval '2 minutes'
           AND (idempotency_key LIKE :a OR idempotency_key LIKE 'ghl-airtable-instr-moved-%')""",
        a=f"ghl-airtable-moved-{session_id}-%") or 0
    return {"status": s.get("status"), "starts_at": s.get("starts_at"), "time_zone": s.get("time_zone"),
            "site_id": s.get("site_id"), "queued": int(told)}


def lay_over(records: list[dict], m: dict) -> int:
    """airtable_sync: lay the pretend edits over the rows just read from Airtable (test site only). Returns how many
    rows were changed."""
    ids = [r["id"] for r in records]
    if not ids:
        return 0
    found = {row["airtable_record_id"]: row["fields"] for row in db.fetch_all(
        "SELECT airtable_record_id, fields FROM airtable_practice_changes WHERE airtable_record_id = ANY(:ids)",
        ids=ids)}
    n = 0
    for r in records:
        f = found.get(r["id"])
        if not f:
            continue
        r["fields"] = dict(r.get("fields") or {})
        for logical, value in f.items():
            actual = m["fields"].get(logical)
            if actual:                          # location_name is only for the page
                r["fields"][actual] = value
        n += 1
    return n


def class_today(user_id: int, instructor_email: str) -> dict:
    """12/31: move one of a testing instructor's classes to today, under way now, so the class-day screens can be tried
    (attendance, verify roster, class over, finish). Their next class they lead with students is moved to the top of
    the current hour today in its own time zone, keeping its length, room and students; the assignment stays confirmed.
    It's kept as a pretend Airtable edit, so syncs keep it there and "Undo" on this page puts the real time back. No
    emails: nothing about the class changes for its students except the clock."""
    _guard()
    # Practice students on their classes first (a class can't be booked once it has started), so the class that
    # moves has a roster to mark.
    from .demo import _fill_instructor
    iid = db.fetch_value("""SELECT i.id FROM instructors i JOIN user_accounts a ON a.id = i.user_account_id
                             WHERE lower(a.email) = lower(:e)""", e=instructor_email)
    if iid:
        _fill_instructor(user_id, iid)
    picks = db.fetch_all("""
        SELECT s.id, s.public_id, s.starts_at, s.ends_at, s.time_zone, si.name AS site, x.id AS assignment_id,
               (SELECT count(*) FROM registrations r WHERE r.session_id = s.id AND r.status = 'confirmed') AS students
          FROM assignments x JOIN instructors i ON i.id = x.instructor_id JOIN user_accounts a ON a.id = i.user_account_id
          JOIN sessions s ON s.id = x.session_id JOIN sites si ON si.id = s.site_id
         WHERE lower(a.email) = lower(:e) AND x.role = 'lead' AND x.status = 'assigned' AND s.status = 'scheduled'
           AND s.starts_at > now()
           AND EXISTS (SELECT 1 FROM session_airtable_records sar WHERE sar.session_id = s.id)
           AND NOT EXISTS (SELECT 1 FROM airtable_practice_changes c WHERE c.session_id = s.id)
         ORDER BY (SELECT count(*) FROM registrations r WHERE r.session_id = s.id AND r.status = 'confirmed') > 0 DESC,
                  s.starts_at
         LIMIT 10""", e=instructor_email)
    picks = [p for p in picks if p["students"] > 0] or picks
    if not picks:
        raise TestDataError("That instructor has no upcoming class they lead (from Airtable) to move to today.")
    why = ""
    # The top of the current hour first; if its room is busy then, an hour or two earlier or later, still today.
    tries = [(s, h) for s in picks for h in (0, -1, 1, -2, 2, -3)]
    for s, h in tries:
        try:
            with db.transaction() as conn:
                row = conn.execute(text("""
                    UPDATE sessions s
                       SET starts_at = (date_trunc('hour', now() AT TIME ZONE s.time_zone) + make_interval(hours => :h))
                                       AT TIME ZONE s.time_zone,
                           ends_at = ((date_trunc('hour', now() AT TIME ZONE s.time_zone) + make_interval(hours => :h))
                                      AT TIME ZONE s.time_zone) + (s.ends_at - s.starts_at)
                     WHERE s.id = :s
                       AND (date_trunc('hour', now() AT TIME ZONE s.time_zone) + make_interval(hours => :h))::date
                           = (now() AT TIME ZONE s.time_zone)::date
                 RETURNING s.starts_at, s.ends_at, (s.starts_at AT TIME ZONE s.time_zone) AS local_start"""),
                                   {"s": s["id"], "h": h}).mappings().first()
                if row is None:
                    continue
                conn.execute(text("UPDATE assignments SET confirmed_at = COALESCE(confirmed_at, now()) WHERE id = :a"),
                             {"a": s["assignment_id"]})
                fields = {"date": row["local_start"].date().isoformat(),
                          "start_time": row["local_start"].strftime("%-I:%M %p")}
                for rid in _records(conn, s["id"]):
                    conn.execute(text("""
                        INSERT INTO airtable_practice_changes (airtable_record_id, session_id, fields, made_by_user_id)
                        VALUES (:r, :s, CAST(:f AS jsonb), :u)
                        ON CONFLICT (airtable_record_id) DO UPDATE
                           SET fields = airtable_practice_changes.fields || EXCLUDED.fields, made_by_user_id = :u,
                               updated_at = now()"""), {"r": rid, "s": s["id"], "f": json.dumps(fields), "u": user_id})
                audit.record(conn, "test_data.class_today", "session", s["id"],
                             before={"starts_at": s["starts_at"].isoformat()},
                             after={"starts_at": row["starts_at"].isoformat(), "instructor": instructor_email})
            return {"public_id": str(s["public_id"]), "site": s["site"], "students": s["students"],
                    "was": s["starts_at"], "starts_at": row["starts_at"], "ends_at": row["ends_at"],
                    "time_zone": s["time_zone"]}
        except Exception as exc:  # noqa: BLE001 - the room or the instructor is busy today: try their next class
            why = str(getattr(exc, "orig", exc)).splitlines()[0][:200]
    raise TestDataError(f"None of their classes could move to today ({why}).")


# 12/31: who Enrollware has teaching its online classes (read there, 12/31): their test accounts come first.
ONLINE_INSTRUCTORS = ("recita mitchell", "simone douglas", "amberley boyd", "julie walters")


def online_class(user_id: int) -> dict:
    """12/31: a testing instructor with an online (Zoom) class, so the class's Zoom link can be tried: they paste it
    on the class page and the class's students see it on their booking and in their confirmation. The next online
    class nobody leads gets a test instructor as its lead, kept as a pretend Airtable edit (ASSIGN INSTRUCTOR), so
    syncs keep it and "Undo" on this page takes it off again; then practice students are put in it. Instructors
    Enrollware has on its online classes are picked first. Nothing is written to Airtable or Enrollware."""
    _guard()
    from .demo import _fill_instructor
    from .integrations import airtable_sync
    from .testdata import INSTRUCTOR_DOMAIN
    domain = "%@" + INSTRUCTOR_DOMAIN
    have = db.fetch_one("""
        SELECT s.id, s.public_id, s.starts_at, s.time_zone, a.email, i.id AS instructor_id, i.full_name
          FROM assignments x JOIN sessions s ON s.id = x.session_id
          JOIN instructors i ON i.id = x.instructor_id JOIN user_accounts a ON a.id = i.user_account_id
         WHERE s.delivery_mode = 'virtual' AND s.status = 'scheduled' AND s.starts_at > now()
           AND x.role = 'lead' AND x.status = 'assigned' AND a.email LIKE :d AND a.status = 'active'
           AND EXISTS (SELECT 1 FROM airtable_practice_changes c WHERE c.session_id = s.id
                        AND c.fields ? 'lead_instructor')
         ORDER BY s.starts_at LIMIT 1""", d=domain)
    if have:
        _fill_instructor(user_id, have["instructor_id"])
        return {**_online_result(have), "already": True}
    classes = db.fetch_all("""
        SELECT s.id, s.public_id, s.starts_at, s.ends_at, s.time_zone FROM sessions s
         WHERE s.delivery_mode = 'virtual' AND s.status = 'scheduled' AND s.is_published
           AND s.starts_at > now() + interval '1 day'
           AND EXISTS (SELECT 1 FROM session_airtable_records sar WHERE sar.session_id = s.id)
           AND NOT EXISTS (SELECT 1 FROM airtable_practice_changes c WHERE c.session_id = s.id)
           AND NOT EXISTS (SELECT 1 FROM assignments x WHERE x.session_id = s.id AND x.role = 'lead'
                            AND x.status = 'assigned')
         ORDER BY s.starts_at LIMIT 3""")
    if not classes:
        raise TestDataError("There's no upcoming online class without an instructor to give a test instructor.")
    people = db.fetch_all("""
        SELECT i.id, i.full_name, a.email FROM instructors i JOIN user_accounts a ON a.id = i.user_account_id
         WHERE a.email LIKE :d AND a.status = 'active' AND i.source_deleted_at IS NULL
           AND coalesce(trim(i.full_name), '') <> ''
           AND (SELECT count(*) FROM instructors o WHERE lower(o.full_name) = lower(i.full_name)
                   AND o.source_deleted_at IS NULL) = 1
         ORDER BY array_position(CAST(:pref AS text[]), lower(i.full_name)) NULLS LAST, i.id
         LIMIT 12""", d=domain, pref=list(ONLINE_INSTRUCTORS))
    tries = 0
    for c in classes:
        for p in people:
            busy = db.fetch_value("""
                SELECT EXISTS (SELECT 1 FROM assignments x JOIN sessions s ON s.id = x.session_id
                                WHERE x.instructor_id = :i AND x.status = 'assigned' AND s.status = 'scheduled'
                                  AND tstzrange(s.starts_at, s.ends_at) && tstzrange(:a, :b))""",
                                  i=p["id"], a=c["starts_at"], b=c["ends_at"])
            if busy:
                continue
            if tries >= 3:
                break
            tries += 1
            fields = {"lead_instructor": p["full_name"], "instructor_assigned": True}
            with db.transaction() as conn:
                records = _records(conn, c["id"])
                for rid in records:
                    conn.execute(text("""
                        INSERT INTO airtable_practice_changes (airtable_record_id, session_id, fields, made_by_user_id)
                        VALUES (:r, :s, CAST(:f AS jsonb), :u)
                        ON CONFLICT (airtable_record_id) DO UPDATE
                           SET fields = airtable_practice_changes.fields || EXCLUDED.fields, made_by_user_id = :u,
                               updated_at = now()"""), {"r": rid, "s": c["id"], "f": json.dumps(fields), "u": user_id})
                audit.record(conn, "test_data.online_class", "session", c["id"],
                             after={"instructor": p["email"], "fields": fields, "records": records})
            airtable_sync.run("manual", user_id=user_id, record_id=records[0])
            if db.fetch_value("""SELECT EXISTS (SELECT 1 FROM assignments WHERE session_id = :s AND instructor_id = :i
                                    AND role = 'lead' AND status = 'assigned')""", s=c["id"], i=p["id"]):
                _fill_instructor(user_id, p["id"])
                return {**_online_result({**c, "email": p["email"], "full_name": p["full_name"]}), "already": False}
            with db.transaction() as conn:            # the engine didn't take it: put the class back
                conn.execute(text("DELETE FROM airtable_practice_changes WHERE session_id = :s"), {"s": c["id"]})
            airtable_sync.run("manual", user_id=user_id, record_id=records[0])
    raise TestDataError("No test instructor could be given an online class (each was busy then, or the sync didn't "
                        "take it). Bring the test instructor accounts up to date and try again.")


def _online_result(row: dict) -> dict:
    students = db.fetch_value("SELECT count(*) FROM registrations WHERE session_id = :s AND status = 'confirmed'",
                              s=row["id"]) or 0
    return {"public_id": str(row["public_id"]), "starts_at": row["starts_at"], "time_zone": row["time_zone"],
            "email": row["email"], "name": row["full_name"], "students": int(students)}
