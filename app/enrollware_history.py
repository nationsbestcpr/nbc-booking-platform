"""Enrollware's history: every class and registration from Enrollware's exports, past years included (b-history-import,
0025). Superadmin → Enrollware history.

Unlike the cutover import (app/enrollware_import.py), which turns upcoming registrations into real seats, history is
kept as Enrollware had it, in its own tables (enrollware_history_classes and _seats): nothing here becomes a seat,
a payment or a message. It's for:

  * a student's history (the Ops Hub's customer history, GET /api/v1/history?email=, and the page here);
  * the cross-check before launch (12/7): each Enrollware class is matched to the class here at the same location
    and start time, and the instructor Enrollware names is compared with the lead instructor here. What doesn't
    match is listed, so nothing is left behind.

The same Enrollware registration export is used (any date range; several exports can be loaded, one after another:
a student's row is kept once and updated by a newer export). Bre's course and location mapping files can be loaded
first (two columns: Enrollware's name, then the name here); they're used wherever Enrollware's names differ.

"Check the file" runs the whole load and undoes it, like the cutover import.
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections import Counter
from dataclasses import dataclass, field

from sqlalchemy import text
from sqlalchemy.engine import Connection

from . import audit, db
from .enrollware_import import (EMAIL, ImportFileError, _cents, _classes_at, _norm, _Places, _text, _when, course_of,
                                phone_e164, row_key)

INSTRUCTOR_COLUMNS = ("Instructor", "Instructors", "Instructor(s)", "Instructor Name", "Lead Instructor")
GROUPS = {
    "completed": ("complete", "completed", "passed", "pass", "attended"),
    "no_show": ("no show", "no-show", "noshow", "absent"),
    "cancelled": ("cancelled", "canceled", "refunded", "transferred", "cancel"),
    "booked": ("pending", "registered", "confirmed", "enrolled", "paid"),
    "waitlisted": ("waitlisted", "waitlist", "wait list"),
}
GROUP_LABELS = {"completed": "Completed", "no_show": "No show", "cancelled": "Cancelled", "booked": "Booked",
                "waitlisted": "Waiting list", "other": "Other"}


class _DryRun(Exception):
    pass


def status_group(raw: str) -> str:
    t = (raw or "").strip().lower()
    for group, words in GROUPS.items():
        if t in words or any(t.startswith(w) for w in words):
            return group
    return "other"


# --- Name maps (Bre's mapping files) ----------------------------------------------------------------------------

def read_map(name: str, data: bytes) -> list[tuple[str, str]]:
    """Two columns: Enrollware's name, then the name here. A header row is skipped when it names the columns."""
    lower = (name or "").lower()
    rows: list[list[str]] = []
    if lower.endswith((".xlsx", ".xlsm")):
        import openpyxl
        try:
            wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception as exc:
            raise ImportFileError("That file isn't a readable Excel workbook.") from exc
        rows = [[_text(v) for v in r] for r in wb.worksheets[0].iter_rows(values_only=True)]
    elif lower.endswith(".csv"):
        try:
            rows = [[c.strip() for c in r] for r in csv.reader(io.StringIO(data.decode("utf-8-sig")))]
        except UnicodeDecodeError as exc:
            raise ImportFileError("Save the CSV as UTF-8 and try again.") from exc
    else:
        raise ImportFileError("Choose a mapping file: .xlsx or .csv, two columns (Enrollware's name, the name here).")
    rows = [[c for c in r if c] for r in rows]
    rows = [r for r in rows if len(r) >= 2]
    if rows and re.search(r"enrollware|name|course|location", " ".join(rows[0]).lower()) \
            and not re.search(r"\d", " ".join(rows[0])):
        rows = rows[1:]
    pairs = [(r[0], r[1]) for r in rows if r[0] and r[1]]
    if not pairs:
        raise ImportFileError("No pairs found: the file needs two columns, Enrollware's name and the name here.")
    return pairs


def load_map(kind: str, pairs: list[tuple[str, str]], user_id: int) -> int:
    with db.transaction() as conn:
        for enrollware_name, maps_to in pairs:
            conn.execute(text("""
                INSERT INTO enrollware_name_maps (kind, enrollware_name, maps_to, loaded_by_user_id)
                VALUES (:k, :e, :m, :u)
                ON CONFLICT (kind, enrollware_name) DO UPDATE SET maps_to = EXCLUDED.maps_to,
                       loaded_by_user_id = EXCLUDED.loaded_by_user_id, loaded_at = now()
            """), {"k": kind, "e": enrollware_name[:300], "m": maps_to[:300], "u": user_id})
        audit.record(conn, "enrollware.name_map", "enrollware_name_map", None, after={"kind": kind, "pairs": len(pairs)})
    return len(pairs)


def _maps(conn: Connection) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {"course": {}, "location": {}}
    for r in conn.execute(text("SELECT kind, enrollware_name, maps_to FROM enrollware_name_maps")).mappings():
        out[r["kind"]][_norm(r["enrollware_name"])] = r["maps_to"]
    return out


def map_counts() -> dict[str, int]:
    return {r["kind"]: r["n"] for r in db.fetch_all("SELECT kind, count(*) AS n FROM enrollware_name_maps GROUP BY kind")}


# --- The load ---------------------------------------------------------------------------------------------------

@dataclass
class Report:
    file_name: str
    rows_total: int = 0
    committed: bool = False
    import_id: int | None = None
    counts: Counter = field(default_factory=Counter)
    statuses: Counter = field(default_factory=Counter)
    years: Counter = field(default_factory=Counter)
    classes_new: int = 0
    classes_seen: int = 0
    classes_matched: int = 0
    no_location: list[dict] = field(default_factory=list)
    no_class_here: list[dict] = field(default_factory=list)
    instructor_mismatch: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)

    def summary(self) -> dict:
        return {"counts": dict(self.counts), "statuses": dict(self.statuses), "years": dict(sorted(self.years.items())),
                "classes_new": self.classes_new, "classes_seen": self.classes_seen,
                "classes_matched": self.classes_matched, "no_location": len(self.no_location),
                "no_class_here": len(self.no_class_here), "instructor_mismatch": len(self.instructor_mismatch)}


def _instructors(r: dict) -> str | None:
    for col in INSTRUCTOR_COLUMNS:
        v = _text(r.get(col))
        if v:
            return v[:500]
    return None


def _names(raw: str | None) -> set[str]:
    """'Smith, Jane; Bob Jones' -> {'jane smith', 'bob jones'} (order of first and last name ignored)."""
    out = set()
    for part in re.split(r"[;/&]|\band\b|\n", raw or ""):
        part = part.strip()
        if not part:
            continue
        if part.count(",") == 1:
            last, first = [p.strip() for p in part.split(",")]
            part = f"{first} {last}"
        out.add(" ".join(sorted(_norm(part).split())))
    return {n for n in out if n}


def run(rows: list[dict], *, file_name: str, user_id: int, commit: bool) -> Report:
    report = Report(file_name=file_name, rows_total=len(rows))
    try:
        with db.transaction() as conn:
            _load(conn, rows, report, user_id=user_id)
            if not commit:
                raise _DryRun()
    except _DryRun:
        report.import_id = None
    report.committed = commit
    return report


def _load(conn: Connection, rows: list[dict], report: Report, *, user_id: int) -> None:
    places = _Places(conn)
    maps = _maps(conn)
    import_id = conn.execute(text("""
        INSERT INTO enrollware_history_imports (file_name, rows_total, imported_by_user_id)
        VALUES (:f, :n, :u) RETURNING id
    """), {"f": report.file_name[:200], "n": len(rows), "u": user_id}).scalar_one()
    report.import_id = import_id
    classes: dict[str, int] = {}
    leads: dict[int, set[str]] = {}
    # The first class the booking engine has (from Airtable): Enrollware classes before it can't have a match here.
    first_here = conn.execute(text("SELECT min(timezone(time_zone, starts_at)) FROM sessions")).scalar()

    for r in rows:
        ref = _text(r.get("Class ID"))
        when = _when(r.get("Course Date"))
        first, last = _text(r.get("First Name")), _text(r.get("Last Name")) or "-"
        if not ref or when is None or not first:
            report.counts["skipped"] += 1
            report.skipped.append({"row": r["_row"], "why": "No class id, class date or first name."})
            continue
        report.years[str(when.year)] += 1
        if ref not in classes:
            course = _text(r.get("Course"))
            location = _text(r.get("Course Location"))
            family = course_of(maps["course"].get(_norm(course), course))[0] or course_of(course)[0]
            site_id = places.site(maps["location"].get(_norm(location), location)) or places.site(location)
            session_id = None
            if site_id:
                found = [c for c in _classes_at(conn, site_id, when) if not family or c["family"] == family]
                session_id = found[0]["id"] if found else None
            names = _instructors(r)
            cid, new = conn.execute(text("""
                INSERT INTO enrollware_history_classes (enrollware_class_ref, course_name, course_family_code,
                                                        location_name, site_id, starts_local, instructor_names,
                                                        session_id, first_import_id, updated_import_id)
                VALUES (:ref, :c, :fam, :loc, :site, :when, :ins, :sess, :imp, :imp)
                ON CONFLICT (enrollware_class_ref) DO UPDATE SET course_name = EXCLUDED.course_name,
                       course_family_code = EXCLUDED.course_family_code, location_name = EXCLUDED.location_name,
                       site_id = EXCLUDED.site_id, starts_local = EXCLUDED.starts_local,
                       instructor_names = coalesce(EXCLUDED.instructor_names, enrollware_history_classes.instructor_names),
                       session_id = EXCLUDED.session_id, updated_import_id = EXCLUDED.updated_import_id
                RETURNING id, (xmax = 0) AS new
            """), {"ref": ref[:60], "c": course[:300] or "(no course)", "fam": family, "loc": location[:300] or "(no location)",
                   "site": site_id, "when": when, "ins": names, "sess": session_id, "imp": import_id}).one()
            classes[ref] = cid
            report.classes_seen += 1
            report.classes_new += bool(new)
            item = {"ref": ref, "course": course, "location": location, "when": when}
            if site_id is None:
                report.no_location.append(item)
            elif session_id is None:
                if first_here is not None and when >= first_here:
                    report.no_class_here.append(item)
            else:
                report.classes_matched += 1
                if names:
                    if session_id not in leads:
                        leads[session_id] = _names(" ; ".join(conn.execute(text("""
                            SELECT coalesce(i.full_name, i.first_name || ' ' || i.last_name)
                              FROM assignments a JOIN instructors i ON i.id = a.instructor_id
                             WHERE a.session_id = :s AND a.role = 'lead' AND a.status IN ('assigned', 'completed')
                        """), {"s": session_id}).scalars().all()))
                    if leads[session_id] and not (_names(names) & leads[session_id]):
                        here = conn.execute(text("SELECT public_id FROM sessions WHERE id = :s"), {"s": session_id}).scalar()
                        report.instructor_mismatch.append({**item, "enrollware": names,
                                                           "here": ", ".join(sorted(leads[session_id])) or "nobody",
                                                           "session_public_id": str(here)})
        raw = _text(r.get("Status"))
        group = status_group(raw)
        report.statuses[group] += 1
        email = _text(r.get("Email")).lower()
        email = email if EMAIL.match(email) else None
        person = conn.execute(text("""SELECT id FROM people WHERE email = :e AND merged_into_person_id IS NULL
                                       ORDER BY id LIMIT 1"""), {"e": email}).scalar() if email else None
        reg_at = r.get("Reg. Date") if hasattr(r.get("Reg. Date"), "year") else _when(r.get("Reg. Date"))
        new = conn.execute(text("""
            INSERT INTO enrollware_history_seats (class_id, row_key, first_name, last_name, email, phone_e164,
                                                  enrollware_status, status_group, price_cents, total_cents,
                                                  balance_due_cents, registered_at, promo_code, options, comments,
                                                  person_id, first_import_id, updated_import_id)
            VALUES (:c, :k, :f, :l, :e, :ph, :st, :g, :price, :total, :due, :reg, :promo, :opt, :com, :p, :imp, :imp)
            ON CONFLICT (row_key) DO UPDATE SET class_id = EXCLUDED.class_id, first_name = EXCLUDED.first_name,
                   last_name = EXCLUDED.last_name, email = EXCLUDED.email, phone_e164 = EXCLUDED.phone_e164,
                   enrollware_status = EXCLUDED.enrollware_status, status_group = EXCLUDED.status_group,
                   price_cents = EXCLUDED.price_cents, total_cents = EXCLUDED.total_cents,
                   balance_due_cents = EXCLUDED.balance_due_cents, registered_at = EXCLUDED.registered_at,
                   promo_code = EXCLUDED.promo_code, options = EXCLUDED.options, comments = EXCLUDED.comments,
                   person_id = coalesce(EXCLUDED.person_id, enrollware_history_seats.person_id),
                   updated_import_id = EXCLUDED.updated_import_id
            RETURNING (xmax = 0) AS new
        """), {"c": classes[ref], "k": row_key(r), "f": first[:200], "l": last[:200], "e": email,
               "ph": phone_e164(r.get("Phone")) or phone_e164(r.get("Alt Phone")), "st": raw[:100] or "(blank)",
               "g": group, "price": _cents(r.get("Class Price")), "total": _cents(r.get("Order Total")),
               "due": _cents(r.get("Balance Due")), "reg": reg_at, "promo": _text(r.get("Promo Code"))[:100] or None,
               "opt": _text(r.get("Options"))[:500] or None, "com": _text(r.get("Comments"))[:2000] or None,
               "p": person, "imp": import_id}).scalar_one()
        report.counts["new" if new else "updated"] += 1

    conn.execute(text("UPDATE enrollware_history_imports SET summary = CAST(:s AS jsonb) WHERE id = :i"),
                 {"s": json.dumps(report.summary()), "i": import_id})
    audit.record(conn, "enrollware.history_import", "enrollware_history_import", import_id,
                 after={"file": report.file_name, **report.summary()})


# --- Reading it -------------------------------------------------------------------------------------------------

def for_email(email: str) -> list[dict]:
    rows = db.fetch_all("""
        SELECT c.enrollware_class_ref AS class_ref, c.course_name, c.location_name, c.starts_local, c.instructor_names,
               s.first_name, s.last_name, s.email, s.enrollware_status, s.status_group, s.total_cents,
               s.balance_due_cents, s.registered_at, cs.public_id AS class_here
          FROM enrollware_history_seats s
          JOIN enrollware_history_classes c ON c.id = s.class_id
          LEFT JOIN sessions cs ON cs.id = c.session_id
         WHERE s.email = :e
         ORDER BY c.starts_local DESC
         LIMIT 500
    """, e=email.strip())
    for r in rows:
        r["status_label"] = GROUP_LABELS.get(r["status_group"], r["status_group"])
    return rows


def totals() -> dict:
    return db.fetch_one("""
        SELECT (SELECT count(*) FROM enrollware_history_classes) AS classes,
               (SELECT count(*) FROM enrollware_history_seats) AS seats,
               (SELECT count(DISTINCT email) FROM enrollware_history_seats) AS students,
               (SELECT min(starts_local) FROM enrollware_history_classes) AS first,
               (SELECT max(starts_local) FROM enrollware_history_classes) AS last,
               (SELECT count(*) FROM enrollware_history_classes WHERE session_id IS NOT NULL) AS matched
    """) or {}
