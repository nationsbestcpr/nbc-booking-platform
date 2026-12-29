"""The class-day checklist and "Finalize the Class" (migration 0034, build checklist item 8): roster and signatures,
roster verified (late arrivals can only be No show), class over, grades, notes, three review boxes, and a Finalize
button that shows only when everything is done. The database refuses a finalize with anything missing."""

from __future__ import annotations

import pytest
from sqlalchemy.exc import DBAPIError

from tests.test_desk import leave_the_demo_as_found, mark, paid_seat, post, q, run, text_of, today_class  # noqa: F401

PATH = "M10 10 L40 40 L80 30 L120 60 L150 20"


def sign(run, s, seat):
    run("""INSERT INTO roster_signatures (registration_id, session_id, signed_name, signature_path,
                                          collected_by_assignment_id)
           VALUES (:r, :s, 'Desk Test', :p, (SELECT id FROM assignments WHERE session_id = :s LIMIT 1))""",
        r=seat["id"], s=s["id"], p=PATH)
    run("UPDATE registrations SET checked_in_at = now() WHERE id = :r", r=seat["id"])


def test_the_instructor_works_through_the_checklist_and_finalizes(client, sign_in, run, q, today_class):
    s = today_class
    run("UPDATE sessions SET starts_at = starts_at + interval '3 days', ends_at = ends_at + interval '3 days' "
        "WHERE id = :s", s=s["id"])
    late = paid_seat(run, q, s["id"], channel="phone")             # booked before class, never shows up
    run("UPDATE sessions SET starts_at = starts_at - interval '3 days', ends_at = ends_at - interval '3 days' "
        "WHERE id = :s", s=s["id"])
    one, two = s["seats"]
    sign_in("priya.raman@example.test")
    page = f"/teach/classes/{s['public_id']}"
    html = text_of(client.get(page))
    assert "Class-day checklist" in html and "0 of 3 signed" in html
    assert "appears here once steps 1 to 4 are done" in html and 'name="review_graded"' not in html
    sign(run, s, one)
    sign(run, s, two)
    post(client, page, f"{page}/verify-roster", {})
    assert q("SELECT roster_verified_at FROM sessions WHERE id = :s", s=s["id"])[0]["roster_verified_at"]
    # Late: the third student never checked in, so they can't be marked Complete now (Red Cross rule).
    res = mark(client, s, late, "complete")
    assert "can't join the class" in text_of(client.get(page))
    assert q("SELECT status FROM registrations WHERE id = :r", r=late["id"])[0]["status"] == "confirmed"
    mark(client, s, late, "no_show")
    post(client, page, f"{page}/class-over", {})
    mark(client, s, one, "complete")
    html = text_of(client.get(page))
    assert "appears here once steps 1 to 4 are done" in html                   # two isn't graded yet
    mark(client, s, two, "complete")
    html = text_of(client.get(page))
    assert "Finalize the Class" in html and "The class was delivered according to American Red Cross guidelines" in html
    post(client, page, f"{page}/finalize", {"review_delivered": "yes", "review_roster": "yes"})
    assert "Tick all three review boxes" in text_of(client.get(page))
    post(client, page, f"{page}/finalize", {"review_delivered": "yes", "review_roster": "yes", "review_graded": "yes",
                                            "notes": "Projector was broken; used the handbook."})
    done = q("SELECT status, finalized_at, finalized_by_user_id, class_notes, finalize_review FROM sessions "
             "WHERE id = :s", s=s["id"])[0]
    assert done["status"] == "completed" and done["finalized_at"] and done["finalized_by_user_id"]
    assert done["class_notes"].startswith("Projector") and done["finalize_review"] == \
        {"delivered": True, "roster": True, "graded": True}
    assert q("SELECT count(*) AS n FROM pay_records WHERE session_id = :s", s=s["id"])[0]["n"] == 1
    assert "Finalized" in text_of(client.get(page))
    assert q("SELECT 1 FROM audit_log WHERE action = 'class.finalize' AND entity_id = :s", s=s["id"])


def test_the_database_refuses_a_finalize_with_a_signature_missing(run, q, today_class):
    s = today_class
    one, two = s["seats"]
    run("UPDATE sessions SET roster_verified_at = now(), class_over_at = now() WHERE id = :s", s=s["id"])
    run("UPDATE registrations SET status = 'completed', completed_at = now() WHERE id = ANY(:r)",
        r=[one["id"], two["id"]])
    sign(run, s, one)
    with pytest.raises(DBAPIError) as exc:
        run("""UPDATE sessions SET finalized_at = now(),
                      finalize_review = '{"delivered": true, "roster": true, "graded": true}' WHERE id = :s""", s=s["id"])
    assert "hasn't signed the roster" in str(exc.value)
    with pytest.raises(DBAPIError) as exc:
        run("UPDATE sessions SET finalized_at = now(), finalize_review = '{\"delivered\": true}' WHERE id = :s",
            s=s["id"])
    assert "review box" in str(exc.value)
