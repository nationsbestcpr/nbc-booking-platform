"""12/31: NBC's shared Zoom room for online classes (as Enrollware sends it), and the Test data button that gives a
test instructor an online class so the Zoom link can be tried."""

from tests.conftest import csrf_from
from tests.test_desk import leave_the_demo_as_found, q, run, text_of  # noqa: F401
from tests.test_virtual import virtual_class


def test_a_class_without_its_own_link_uses_nbcs_zoom_room(client, sign_in, run, q, app):
    from app import virtual
    c = virtual_class(run, days=240)
    room = "https://zoom.us/j/111222333"
    run("UPDATE app_settings SET value = to_jsonb(CAST(:v AS text)) WHERE key = 'virtual_join_url'", v=room)
    try:
        with app.app_context():
            j = virtual.join_info(c["id"])
            assert j["url"] == room and j["own"] is None and j["notes"] == ""
        run("""INSERT INTO assignments (session_id, instructor_id, role, source, rate_cents)
               SELECT :s, i.id, 'lead', 'airtable', 9000 FROM instructors i JOIN user_accounts u ON u.id = i.user_account_id
                WHERE u.email = 'priya.raman@example.test'""", s=c["id"])
        sign_in("priya.raman@example.test")
        page = f"/teach/classes/{c['public_id']}"
        html = text_of(client.get(page))
        assert "NBC's Zoom room" in html and room in html
        client.post(f"{page}/join", data={"csrf_token": csrf_from(client, page), "join_url": "https://zoom.us/j/999"})
        with app.app_context():
            j = virtual.join_info(c["id"])
            assert j["url"] == "https://zoom.us/j/999" and j["own"] == "https://zoom.us/j/999"
        client.post(f"{page}/join", data={"csrf_token": csrf_from(client, page), "join_url": ""})
        with app.app_context():
            assert virtual.join_info(c["id"])["url"] == room           # back to the room
    finally:
        run("UPDATE app_settings SET value = '\"\"'::jsonb WHERE key = 'virtual_join_url'")
    with app.app_context():
        assert virtual.join_info(c["id"])["url"] is None                # no room: the how-to-join text
        assert virtual.join_info(c["id"])["notes"]


def test_the_zoom_room_is_a_business_setting(client, sign_in, q):
    sign_in("admin@example.test")
    page = "/admin/settings"
    client.post(page, data={"csrf_token": csrf_from(client, page), "key": "virtual_join_url", "value": "zoom.us/j/1"})
    assert q("SELECT value #>> '{}' AS v FROM app_settings WHERE key = 'virtual_join_url'")[0]["v"] == ""
    client.post(page, data={"csrf_token": csrf_from(client, page), "key": "virtual_join_url",
                            "value": "https://zoom.us/j/444"})
    assert q("SELECT value #>> '{}' AS v FROM app_settings WHERE key = 'virtual_join_url'")[0]["v"] == \
        "https://zoom.us/j/444"
    client.post(page, data={"csrf_token": csrf_from(client, page), "key": "virtual_join_url", "value": ""})


def test_a_test_instructor_gets_an_online_class(client, sign_in, run, q, app, monkeypatch):
    from sqlalchemy import text
    from app import db, testdata
    from app.integrations import airtable_sync
    c = virtual_class(run, days=250)
    rec = "recONL" + c["public_id"].replace("-", "")[:11]
    with app.app_context(), db.transaction() as conn:     # as if this class came from Airtable
        conn.execute(text("""INSERT INTO airtable_records (record_id, base_id, table_name, fields_hash)
                             VALUES (:r, 'appTest', 'Class Schedule', '\\x00') ON CONFLICT DO NOTHING"""), {"r": rec})
        conn.execute(text("""INSERT INTO session_airtable_records (airtable_record_id, session_id)
                             VALUES (:r, :s)"""), {"r": rec, "s": c["id"]})
    run("""UPDATE user_accounts SET email = 'online.tester@' || :d
            WHERE id = (SELECT user_account_id FROM instructors i JOIN user_accounts u ON u.id = i.user_account_id
                         WHERE u.email = 'priya.raman@example.test')""", d=testdata.INSTRUCTOR_DOMAIN)
    run("""UPDATE instructors SET full_name = 'Online Tester Twelve' WHERE user_account_id =
             (SELECT id FROM user_accounts WHERE email = 'online.tester@' || :d)""", d=testdata.INSTRUCTOR_DOMAIN)
    # only this one test-domain account counts here
    hidden = [r["id"] for r in q("""SELECT id FROM user_accounts WHERE email LIKE :d AND email <> 'online.tester@' || :x
                                     AND status = 'active'""", d="%@" + testdata.INSTRUCTOR_DOMAIN, x=testdata.INSTRUCTOR_DOMAIN)]
    if hidden:
        run("UPDATE user_accounts SET status = 'deactivated' WHERE id = ANY(:i)", i=hidden)

    def fake_sync(trigger, user_id=None, record_id=None):   # what the Airtable sync does with ASSIGN INSTRUCTOR
        rows = db.fetch_all("""SELECT c.session_id, c.fields ->> 'lead_instructor' AS name
                                 FROM airtable_practice_changes c WHERE c.airtable_record_id = :r""", r=record_id)
        with db.transaction() as conn:
            for r in rows:
                conn.execute(text("""INSERT INTO assignments (session_id, instructor_id, role, source)
                                     SELECT :s, id, 'lead', 'airtable' FROM instructors WHERE full_name = :n
                                     ON CONFLICT DO NOTHING"""), {"s": r["session_id"], "n": r["name"]})
        return {}
    monkeypatch.setattr(airtable_sync, "run", fake_sync)
    monkeypatch.setattr(testdata, "refused", lambda: None)
    import app.airtable_practice as ap
    monkeypatch.setattr(ap, "refused", lambda: None)
    try:
        sign_in("admin@example.test")
        res = client.post("/admin/test-data", data={"csrf_token": csrf_from(client, "/admin/test-data"),
                                                    "do": "online_class"}, follow_redirects=True)
        said = text_of(res)
        lead = q("""SELECT a.email FROM assignments x JOIN instructors i ON i.id = x.instructor_id
                      JOIN user_accounts a ON a.id = i.user_account_id
                     WHERE x.session_id = :s AND x.role = 'lead' AND x.status = 'assigned'""", s=c["id"])
        assert lead and lead[0]["email"].endswith("@" + testdata.INSTRUCTOR_DOMAIN), [l for l in said.splitlines() if "notice" in l or "flash" in l or "Ready" in l or "online class" in l][:15]
        assert q("SELECT 1 FROM audit_log WHERE action = 'test_data.online_class' AND entity_id = :s", s=c["id"])
        with app.app_context():
            from app import team_testing
            assert any(w == "Instructor with an online class" for w, _ in team_testing.instructor_picks())
    finally:
        run("DELETE FROM assignments WHERE session_id = :s", s=c["id"])
        run("DELETE FROM airtable_practice_changes WHERE session_id = :s", s=c["id"])
        run("""UPDATE instructors SET full_name = NULL WHERE full_name = 'Online Tester Twelve'""")
        run("""UPDATE user_accounts SET email = 'priya.raman@example.test'
                WHERE email = 'online.tester@' || :d""", d=testdata.INSTRUCTOR_DOMAIN)
        if hidden:
            run("UPDATE user_accounts SET status = 'active' WHERE id = ANY(:i)", i=hidden)
