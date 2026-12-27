"""Approved instructor availability changes, written to Airtable's Instructors table (b-instr-change-req, 0025).

An instructor asks for an availability change in the portal (app/instructor_portal.py). Once the team approves it
(the Ops Hub: POST /api/v1/instructor-requests/<id>/approve), the change is written to their Airtable record:

    Available Days, Times, Classes per Month, Notice Needed, Locations to Avoid  -> replaced by the new values
    Availability Notes                     -> the dates away and the instructor's note added under what's there
    Availability Updated / Updated By      -> today, "Instructor portal (approved by <name>)"

Then the request is closed as done, and the next Airtable sync brings the new values back here. If Airtable
refuses, the request stays open with the problem shown (airtable_problem) and the job can be retried.

Behind the airtable_instructor_writeback switch (Integrations page), off by default: the test site and the live
site read the same base, and Bre asked that nothing be written without team approval.
"""

from __future__ import annotations

import json
from datetime import date

from sqlalchemy import text

from . import audit, auth, db
from .integrations.outbox import enqueue, handler


class WritebackError(ValueError):
    pass


def enabled() -> bool:
    return db.fetch_value("SELECT value FROM app_settings WHERE key = 'airtable_instructor_writeback'") is True


def approve(request_id: int, note: str = "") -> dict:
    """The team approves an open availability change: it's queued to be written to Airtable."""
    user = auth.current_user()
    if not enabled():
        raise WritebackError("Writing to Airtable is switched off (Integrations → Airtable). Change it in Airtable by "
                             "hand, then close the request as done.")
    with db.transaction() as conn:
        r = conn.execute(text("""
            SELECT r.id, r.kind, r.status, r.details, i.airtable_record_id, i.full_name
              FROM instructor_requests r JOIN instructors i ON i.id = r.instructor_id
             WHERE r.id = :r FOR NO KEY UPDATE OF r"""), {"r": request_id}).mappings().first()
        if r is None or r["kind"] != "availability":
            raise WritebackError("No such availability change.")
        if r["status"] != "open":
            raise WritebackError(f"This request is already {r['status']}.")
        if not r["airtable_record_id"]:
            raise WritebackError(f"{r['full_name']} has no Airtable record to write to.")
        details = dict(r["details"] or {})
        details["approved"] = {"by_user_id": user.id, "by": user.display_name, "note": (note or "").strip()[:1000]}
        conn.execute(text("""UPDATE instructor_requests SET details = CAST(:d AS jsonb), airtable_problem = NULL
                              WHERE id = :r"""), {"d": json.dumps(details), "r": request_id})
        enqueue(conn, "airtable", "instructor_availability", key=f"airtable-availability-{request_id}",
                entity_type="instructor_request", entity_id=request_id, payload={"request_id": request_id})
        audit.record(conn, "instructor_request.approve", "instructor_request", request_id,
                     after={"note": (note or "").strip()[:200]})
    return {"id": request_id, "status": "queued"}


def fields_for(details: dict, current_notes: str | None, approver: str) -> dict[str, object]:
    """Logical Airtable fields (airtable.FIELDS['instructors']) and their new values."""
    out: dict[str, object] = {
        "days": details.get("available_days") or [],
        "times": details.get("available_times") or [],
        "per_month": details.get("classes_per_month"),
        "notice": details.get("notice_needed"),
        "avoid": details.get("locations_to_avoid"),
        "avail_updated": date.today().isoformat(),
        "avail_by": f"Instructor portal (approved by {approver})"[:200],
    }
    lines = []
    if details.get("away_from"):
        to = details.get("away_to") or details["away_from"]
        lines.append(f"Away {details['away_from']}" + (f" to {to}" if to != details["away_from"] else ""))
    if details.get("note"):
        lines.append(f"Note: {details['note']}")
    if lines:
        stamp = f"[{date.today().isoformat()}, instructor portal] " + "; ".join(lines)
        out["avail_notes"] = ((current_notes or "").rstrip() + "\n" + stamp).strip()[:10000]
    return out


@handler("airtable", "instructor_availability")
def write_availability(job: dict) -> None:
    from .integrations import airtable
    from .integrations.http import IntegrationError
    rid = job["payload"]["request_id"]
    r = db.fetch_one("""
        SELECT r.id, r.status, r.details, i.airtable_record_id, i.availability_notes
          FROM instructor_requests r JOIN instructors i ON i.id = r.instructor_id WHERE r.id = :r""", r=rid)
    if r is None or r["status"] != "open" or not enabled():
        return
    approved = (r["details"] or {}).get("approved") or {}
    try:
        m = airtable.resolve(airtable.read_schema())["instructors"]
        if not m["table"]:
            raise IntegrationError("Airtable: no Instructors table in the base.", retry=False)
        wanted = fields_for(r["details"] or {}, r["availability_notes"], approved.get("by") or "the team")
        fields = {m["fields"][k]: v for k, v in wanted.items() if k in m["fields"]}
        if not fields:
            raise IntegrationError("Airtable: none of the availability fields are in the Instructors table.",
                                   retry=False)
        airtable.patch_record(m["table"], r["airtable_record_id"], fields)
    except IntegrationError as exc:
        with db.transaction() as conn:
            conn.execute(text("UPDATE instructor_requests SET airtable_problem = :p WHERE id = :r"),
                         {"p": str(exc)[:1000], "r": rid})
        raise
    with db.transaction() as conn:
        conn.execute(text("""
            UPDATE instructor_requests SET status = 'done', handled_by_user_id = :u, handled_at = now(),
                   handled_note = :n, airtable_written_at = now(), airtable_problem = NULL
             WHERE id = :r AND status = 'open'
        """), {"u": approved.get("by_user_id"), "n": approved.get("note") or "Approved and changed in Airtable.",
               "r": rid})
