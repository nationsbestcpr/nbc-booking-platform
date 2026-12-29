"""Team alerts, instructor confirm reminders, Airtable write-back of approved changes, manager reports, the student
community link, and Enrollware's history (migration 0025)."""

from __future__ import annotations

import io
import uuid

from app import alerts, confirm_reminders, db, enrollware_history, instructor_writeback
from tests.test_api import api, make_key  # noqa: F401  (fixture)
from tests.test_desk import leave_the_demo_as_found, new_class, paid_seat, post, q, run, text_of  # noqa: F401
from tests.test_without_enrollware import assign, future_class


def ghl_jobs(q, operation: str, entity_id: int) -> list[dict]:
    return q("SELECT payload, status FROM outbox_jobs WHERE operation = :op AND entity_id = :e",
             op=operation, e=entity_id)


def alert(q, key: str) -> dict | None:
    rows = q("SELECT * FROM team_alerts WHERE dedupe_key = :k", k=key)
    return rows[0] if rows else None


# --- Confirm reminders and the 36-hour alert -----------------------------------------------------------------------

def test_an_unconfirmed_instructor_is_reminded_once_a_day_then_vendor_relations_is_alerted(app, run, q):
    c = future_class(run, days=3)
    aid = assign(run, c["id"], "priya.raman@example.test")
    with app.app_context():
        confirm_reminders.tick()
        confirm_reminders.tick()                       # the same day: no second reminder
    assert len(ghl_jobs(q, "instructor_confirm_reminder", aid)) == 1
    assert q("SELECT confirm_reminders_sent FROM assignments WHERE id = :a", a=aid)[0]["confirm_reminders_sent"] == 1
    assert not q("SELECT 1 FROM team_alerts WHERE session_id = :s", s=c["id"])          # 3 days out: no alert yet

    run("UPDATE assignments SET last_confirm_reminder_at = now() - interval '21 hours' WHERE id = :a", a=aid)
    run("""UPDATE sessions SET starts_at = now() + interval '30 hours', ends_at = now() + interval '34 hours'
            WHERE id = :s""", s=c["id"])
    with app.app_context():
        confirm_reminders.tick()
        confirm_reminders.tick()
    assert len(ghl_jobs(q, "instructor_confirm_reminder", aid)) == 2
    raised = q("SELECT * FROM team_alerts WHERE session_id = :s AND kind = 'instructor_unconfirmed'", s=c["id"])
    assert len(raised) == 1 and raised[0]["desk"] == "vendor_relations" and "hasn't confirmed" in raised[0]["title"]

    # Once confirmed, nothing more goes out.
    run("UPDATE assignments SET confirmed_at = now(), last_confirm_reminder_at = now() - interval '2 days' WHERE id = :a",
        a=aid)
    with app.app_context():
        confirm_reminders.tick()
    assert len(ghl_jobs(q, "instructor_confirm_reminder", aid)) == 2


def test_cant_teach_raises_an_alert_for_vendor_relations(client, sign_in, run, q):
    c = future_class(run, days=4)
    aid = assign(run, c["id"], "priya.raman@example.test")
    sign_in("priya.raman@example.test")
    page = f"/teach/classes/{c['public_id']}"
    post(client, f"{page}/cant-teach", f"{page}/cant-teach", {"reason": "Car trouble"})
    rid = q("SELECT id FROM instructor_requests WHERE assignment_id = :a", a=aid)[0]["id"]
    a = alert(q, f"instructor_cant_teach:{rid}")
    assert a and a["desk"] == "vendor_relations" and "Car trouble" in a["detail"]


# --- The alerts page and API ---------------------------------------------------------------------------------------

def test_customer_service_sees_alerts_and_marks_them_handled(app, client, sign_in, run, q):
    c = new_class(run, seats=3)
    key = f"test-{uuid.uuid4().hex[:8]}"
    with app.app_context(), db.transaction() as conn:
        alerts.raise_alert(conn, "certificate_late", key, "No certificate link for Test Person",
                           detail="Check RCLC.", metro_id=q("SELECT metro_id FROM sessions WHERE id = :s", s=c["id"])[0]["metro_id"], session_id=c["id"])
        assert alerts.raise_alert(conn, "certificate_late", key, "Again") is None          # raised once
    sign_in("admin@example.test")                                                    # customer service
    assert "Team alerts" in text_of(client.get("/console"))                              # in their sidebar
    page = text_of(client.get("/admin/alerts?desk=class_processing"))            # 0026: Class processing gets it
    assert "No certificate link for Test Person" in page and "Handled" in page
    aid = alert(q, key)["id"]
    res = post(client, "/admin/alerts", f"/admin/alerts/{aid}/handled", {"note": "Emailed Red Cross"})
    assert res.status_code == 302
    done = alert(q, key)
    assert done["handled_at"] and done["handled_note"] == "Emailed Red Cross"
    from tests.conftest import csrf_from
    again = client.post(f"/admin/alerts/{aid}/handled", data={"csrf_token": csrf_from(client, "/admin/alerts")},
                        follow_redirects=True)
    assert "Someone already marked" in text_of(again)


def test_the_ops_hub_reads_and_handles_alerts_through_the_api(app, client, sign_in, api, run, q):
    c = new_class(run, seats=3)
    key = f"api-{uuid.uuid4().hex[:8]}"
    with app.app_context(), db.transaction() as conn:
        alerts.raise_alert(conn, "paid_without_seat", key, "Paid, no seat", metro_id=q("SELECT metro_id FROM sessions WHERE id = :s", s=c["id"])[0]["metro_id"])
    k = make_key(client, sign_in, permissions=["alerts.view"])
    got = api("GET", "/alerts?desk=customer_service", k, "manager@example.test").get_json()
    mine = [a for a in got["data"] if a["title"] == "Paid, no seat"]
    assert mine and got["open"].get("customer_service", 0) >= 1
    res = api("POST", f"/alerts/{mine[0]['id']}/handled", k, "manager@example.test", json={"note": "Called them"})
    assert res.status_code == 200 and alert(q, key)["handled_at"]


# --- Approved instructor changes to Airtable -----------------------------------------------------------------------

def test_an_approved_change_is_written_to_airtable_when_switched_on(app, client, sign_in, api, run, q, monkeypatch):
    from app.integrations import airtable
    run("""INSERT INTO airtable_records (record_id, base_id, table_name, fields_hash)
           SELECT 'recTEST' || id, 'appTEST', 'Instructors', '\\x00' FROM instructors
            WHERE email = 'priya.raman@example.test' AND airtable_record_id IS NULL
           ON CONFLICT DO NOTHING""")
    iid = run("""UPDATE instructors SET airtable_record_id = coalesce(airtable_record_id, 'recTEST' || id)
                  WHERE email = 'priya.raman@example.test' RETURNING id""")[0]["id"]
    uid = q("SELECT id FROM user_accounts WHERE email = 'priya.raman@example.test'")[0]["id"]
    note = f"note {uuid.uuid4().hex[:6]}"
    # The instructor's own days and times (no clash with their classes), 4 a month, a week away in 2035.
    rid = run("""INSERT INTO instructor_requests (instructor_id, kind, details, created_by_user_id)
                 SELECT i.id, 'availability',
                        jsonb_build_object('available_days', to_jsonb(i.available_days),
                                           'available_times', to_jsonb(i.available_times), 'classes_per_month', 4,
                                           'away_from', '2035-02-01', 'away_to', '2035-02-05', 'note', CAST(:n AS text),
                                           'classes', '{}'::jsonb), :u
                   FROM instructors i WHERE i.id = :i RETURNING id""", i=iid, u=uid, n=note)[0]["id"]
    days = q("SELECT available_days FROM instructors WHERE id = :i", i=iid)[0]["available_days"]
    k = make_key(client, sign_in, permissions=["instructor.requests"])
    off = api("POST", f"/instructor-requests/{rid}/approve", k, "manager@example.test", json={})
    assert off.status_code == 400 and "switched off" in off.get_json()["error"]["message"]

    run("UPDATE app_settings SET value = 'true'::jsonb WHERE key = 'airtable_instructor_writeback'")
    try:
        res = api("POST", f"/instructor-requests/{rid}/approve", k, "manager@example.test", json={"note": "OK by Kim"})
        assert res.status_code == 202
        job = q("SELECT payload FROM outbox_jobs WHERE operation = 'instructor_availability' AND entity_id = :r", r=rid)
        assert job and job[0]["payload"]["request_id"] == rid
        sent = {}
        monkeypatch.setattr(airtable, "read_schema", lambda: {"Instructors": {}})
        monkeypatch.setattr(airtable, "resolve", lambda schema: {"instructors": {"table": "Instructors", "fields": {
            "days": "Available Days", "times": "Times", "per_month": "Classes per Month", "avail_notes": "Availability Notes",
            "avail_updated": "Availability Updated", "avail_by": "Availability Updated By"}}})
        monkeypatch.setattr(airtable, "patch_record", lambda table, rec, fields: sent.update(fields) or {})
        with app.app_context():
            instructor_writeback.write_availability({"payload": {"request_id": rid}})
        assert sent["Available Days"] == list(days or []) and sent["Classes per Month"] == 4
        assert "Away 2035-02-01 to 2035-02-05" in sent["Availability Notes"] and note in sent["Availability Notes"]
        done = q("SELECT status, handled_note, airtable_written_at FROM instructor_requests WHERE id = :r", r=rid)[0]
        assert done["status"] == "done" and done["handled_note"] == "OK by Kim" and done["airtable_written_at"]
    finally:
        run("UPDATE app_settings SET value = 'false'::jsonb WHERE key = 'airtable_instructor_writeback'")


# --- Reports -------------------------------------------------------------------------------------------------------

def test_reports_for_the_superadmin_with_csv_downloads(client, sign_in, run, q):
    c = new_class(run, seats=3)
    paid_seat(run, q, c["id"])
    sign_in("admin@example.test")
    page = text_of(client.get("/admin/reports?from=2026-01-01&to=2031-12-31"))
    assert "Seats sold" in page and "By city" in page and "How seats were booked" in page and "<svg" in page
    res = client.get("/admin/reports?from=2026-01-01&to=2031-12-31&export=city")
    assert res.status_code == 200 and res.mimetype == "text/csv" and "City,Classes,Seats sold" in res.get_data(as_text=True)
    sign_in("marcus.hale@example.test")
    assert client.get("/admin/reports").status_code == 403


# --- Community link ------------------------------------------------------------------------------------------------

def test_the_community_link_shows_on_the_student_page_once_set(client, sign_in, run):
    from tests.test_waitlist import student
    sign_in("admin@example.test")
    bad = post(client, "/admin/integrations", "/admin/integrations/community", {"community_url": "not a link"})
    assert bad.status_code == 302
    post(client, "/admin/integrations", "/admin/integrations/community",
         {"community_url": "https://community.example.test/nbc"})
    try:
        student(client)
        page = text_of(client.get("/my"))
        assert "Join the NBC community" in page and "https://community.example.test/nbc" in page
    finally:
        run("UPDATE app_settings SET value = '\"\"'::jsonb WHERE key = 'community_url'")


# --- Enrollware's history ------------------------------------------------------------------------------------------

def export_csv(rows: list[dict]) -> bytes:
    head = ["First Name", "Last Name", "Email", "Course", "Class ID", "Course Date", "Course Location", "Status",
            "Order Total", "Balance Due", "Instructor"]
    out = io.StringIO()
    out.write(",".join(head) + "\n")
    for r in rows:
        out.write(",".join(f'"{r.get(h, "")}"' for h in head) + "\n")
    return out.getvalue().encode()


def test_enrollware_history_is_checked_then_loaded_and_looked_up(app, client, sign_in, q):
    tag = uuid.uuid4().hex[:6]
    email = f"history-{tag}@example.test"
    data = export_csv([
        {"First Name": "Hana", "Last Name": "Old", "Email": email, "Course": "BLS Provider - Blended",
         "Class ID": f"CLS-{tag}-1", "Course Date": "03/14/2023 9:00 AM", "Course Location": f"VA - Nowhere - Old Hall {tag}",
         "Status": "Complete", "Order Total": "88.00", "Balance Due": "0", "Instructor": "Smith, Jane"},
        {"First Name": "Hana", "Last Name": "Old", "Email": email, "Course": "BLS Provider - Blended",
         "Class ID": f"CLS-{tag}-2", "Course Date": "05/02/2024 1:00 PM", "Course Location": f"VA - Nowhere - Old Hall {tag}",
         "Status": "No Show", "Order Total": "88.00", "Balance Due": "0"},
    ])
    sign_in("admin@example.test")
    from tests.conftest import csrf_from
    res = client.post("/admin/enrollware-history/import", data={
        "csrf_token": csrf_from(client, "/admin/enrollware-history"), "action": "check",
        "file": (io.BytesIO(data), "export.csv")}, content_type="multipart/form-data")
    page = text_of(res)
    assert res.status_code == 200 and "Nothing has been saved yet" in page and "location this app doesn" in page
    assert not q("SELECT 1 FROM enrollware_history_seats WHERE email = :e", e=email)          # a check saves nothing
    token = page.split('name="token" value="')[1].split('"')[0]
    client.post("/admin/enrollware-history/import", data={
        "csrf_token": csrf_from(client, "/admin/enrollware-history"), "action": "import", "token": token})
    seats = q("""SELECT s.status_group, c.starts_local, c.instructor_names FROM enrollware_history_seats s
                  JOIN enrollware_history_classes c ON c.id = s.class_id WHERE s.email = :e ORDER BY c.starts_local""", e=email)
    assert [s["status_group"] for s in seats] == ["completed", "no_show"] and seats[0]["instructor_names"] == "Smith, Jane"
    look = text_of(client.get(f"/admin/enrollware-history?email={email}"))
    assert "BLS Provider - Blended" in look and "No show" in look and "Completed" in look
    # Loading the same export again updates, never duplicates.
    client.post("/admin/enrollware-history/import", data={
        "csrf_token": csrf_from(client, "/admin/enrollware-history"), "action": "import",
        "file": (io.BytesIO(data), "export.csv")}, content_type="multipart/form-data")
    assert len(q("SELECT 1 FROM enrollware_history_seats WHERE email = :e", e=email)) == 2
    assert q("""SELECT summary -> 'counts' ->> 'updated' AS n FROM enrollware_history_imports
                 ORDER BY id DESC LIMIT 1""")[0]["n"] == "2"


def test_a_location_map_matches_enrollware_names(app, client, sign_in, q):
    tag = uuid.uuid4().hex[:6]
    site = q("SELECT si.name FROM sites si JOIN sessions s ON s.site_id = si.id ORDER BY s.id LIMIT 1")[0]["name"]
    sign_in("admin@example.test")
    from tests.conftest import csrf_from
    res = client.post("/admin/enrollware-history/map", data={
        "csrf_token": csrf_from(client, "/admin/enrollware-history"), "kind": "location",
        "file": (io.BytesIO(f"Enrollware name,Name here\nOld name {tag},{site}\n".encode()), "map.csv")},
        content_type="multipart/form-data", follow_redirects=True)
    assert "Loaded 1 location name" in text_of(res)
    with app.app_context():
        from app.enrollware_import import _norm, _Places
        with db.transaction() as conn:
            m = enrollware_history._maps(conn)["location"]
            assert _Places(conn).site(m[_norm(f"Old name {tag}")]) is not None


def test_customer_service_looks_up_history_through_the_api(client, sign_in, api):
    k = make_key(client, sign_in, permissions=["history.view"])
    res = api("GET", "/history?email=nobody-here@example.test", k, "manager@example.test")
    assert res.status_code == 200 and res.get_json()["data"] == []
    assert api("GET", "/history", k, "manager@example.test").status_code == 400
