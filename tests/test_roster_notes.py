"""12/30 meeting (mt1230-37/38, migration 0044): a per-student note on the roster, picked from a list in Business
settings. A noted student is held from certificate processing (left out of the Red Cross list, no late-certificate
alert) until the office resolves it; the rest of the roster still processes."""

from __future__ import annotations

from tests.test_desk import leave_the_demo_as_found, mark, paid_seat, post, q, run, text_of, today_class  # noqa: F401


def test_a_noted_student_is_held_until_the_office_resolves_it(client, sign_in, q, today_class):
    s, (one, two) = today_class, today_class["seats"]
    page = f"/teach/classes/{s['public_id']}"
    sign_in("priya.raman@example.test")
    html = text_of(client.get(page))
    assert "Left early: count as a no show" in html and "Save note" in html and "Details (optional)" in html
    # Only notes from the list.
    post(client, page, f"{page}/roster-note", {"seat": one["public_id"], "note": "Something else"})
    assert "Pick a note from the list." in text_of(client.get(page))
    post(client, page, f"{page}/roster-note", {"seat": one["public_id"], "note": "Left early: wants Adult only",
                                               "detail": "Left at 11:15 before the pediatric part"})
    row = q("SELECT roster_note, roster_note_detail, roster_note_at, roster_note_by_user_id FROM registrations "
            "WHERE id = :r", r=one["id"])[0]
    assert row["roster_note"] == "Left early: wants Adult only" and row["roster_note_detail"].startswith("Left at")
    assert row["roster_note_at"] and row["roster_note_by_user_id"]
    html = text_of(client.get(page))
    assert "1 student held" in html and "the office checks it" in html
    alert = q("SELECT desk, title, session_id FROM team_alerts WHERE kind = 'roster_note' AND registration_id = :r",
              r=one["id"])
    assert alert and alert[0]["desk"] == "class_processing" and "Left early: wants Adult only" in alert[0]["title"]
    assert q("SELECT 1 FROM audit_log WHERE action = 'attendance.roster_note' AND entity_id = :r", r=one["id"])
    mark(client, s, one, "complete")
    mark(client, s, two, "complete")
    # The Red Cross list leaves the held student out; the other one processes.
    sign_in("admin@example.test")
    console = f"/console/classes/{s['public_id']}"
    body = client.get(f"{console}/class-list.csv").get_data(as_text=True)
    assert one["attendee_email"] not in body and two["attendee_email"] in body
    html = text_of(client.get(console))
    assert "press Resolve" in html and ">Resolve</button>" in html
    post(client, console, f"{console}/roster-note/resolve", {"seat": one["public_id"]})
    row = q("SELECT roster_note, roster_note_resolved_at, roster_note_resolved_by_user_id FROM registrations "
            "WHERE id = :r", r=one["id"])[0]
    assert row["roster_note"] and row["roster_note_resolved_at"] and row["roster_note_resolved_by_user_id"]
    assert q("SELECT handled_at FROM team_alerts WHERE kind = 'roster_note' AND registration_id = :r",
             r=one["id"])[0]["handled_at"]
    body = client.get(f"{console}/class-list.csv").get_data(as_text=True)
    assert one["attendee_email"] in body and two["attendee_email"] in body
    assert "Resolved" in text_of(client.get(console))


def test_an_instructor_can_take_a_note_back_but_not_resolve_it(client, sign_in, q, today_class):
    s, (one, _) = today_class, today_class["seats"]
    page = f"/teach/classes/{s['public_id']}"
    sign_in("priya.raman@example.test")
    post(client, page, f"{page}/roster-note", {"seat": one["public_id"], "note": "Stayed and wants Pediatric added"})
    res = post(client, page, f"/console/classes/{s['public_id']}/roster-note/resolve", {"seat": one["public_id"]})
    assert res.status_code == 403
    assert q("SELECT roster_note_resolved_at FROM registrations WHERE id = :r", r=one["id"])[0]["roster_note_resolved_at"] is None
    post(client, page, f"{page}/roster-note", {"seat": one["public_id"], "note": ""})
    assert q("SELECT roster_note, roster_note_at FROM registrations WHERE id = :r", r=one["id"])[0] == \
        {"roster_note": None, "roster_note_at": None}


def test_the_options_are_edited_one_per_line_in_business_settings(client, sign_in, q):
    sign_in("admin@example.test")
    before = q("SELECT value FROM app_settings WHERE key = 'roster_note_options'")[0]["value"]
    try:
        html = text_of(client.get("/admin/settings"))
        assert 'name="value" rows="5"' in html and "Left early: count as a no show" in html
        post(client, "/admin/settings", "/admin/settings",
             {"key": "roster_note_options", "value": "Left early: no show\n\n  Wants Adult only  \nLeft early: no show"})
        assert q("SELECT value FROM app_settings WHERE key = 'roster_note_options'")[0]["value"] == \
            ["Left early: no show", "Wants Adult only"]
    finally:
        import json
        from app import db
        from sqlalchemy import text
        with client.application.app_context():
            with db.transaction() as conn:
                conn.execute(text("UPDATE app_settings SET value = CAST(:v AS jsonb) WHERE key = 'roster_note_options'"),
                             {"v": json.dumps(before)})
