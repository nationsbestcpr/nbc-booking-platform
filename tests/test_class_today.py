"""Test data: move a testing instructor's class to today (12/31), kept as a pretend Airtable edit."""
from datetime import datetime
from zoneinfo import ZoneInfo

from tests.conftest import csrf_from
from tests.test_integrations import q  # noqa: F401


def test_a_testing_instructor_class_moves_to_today(client, sign_in, q, app):
    from sqlalchemy import text
    from app import db
    lead = q("""SELECT a.email, s.id, s.time_zone FROM assignments x JOIN instructors i ON i.id = x.instructor_id
                  JOIN user_accounts a ON a.id = i.user_account_id JOIN sessions s ON s.id = x.session_id
                 WHERE x.role = 'lead' AND x.status = 'assigned' AND s.status = 'scheduled'
                   AND s.starts_at > now() + interval '20 days'
                 ORDER BY s.starts_at DESC LIMIT 1""")
    assert lead
    with app.app_context(), db.transaction() as conn:     # as if this class came from Airtable
        conn.execute(text("""INSERT INTO airtable_records (record_id, base_id, table_name, fields_hash)
                             VALUES ('recTODAY1231', 'appTest', 'Class Schedule', '\\x00') ON CONFLICT DO NOTHING"""))
        conn.execute(text("""INSERT INTO session_airtable_records (airtable_record_id, session_id)
                             VALUES ('recTODAY1231', :s) ON CONFLICT DO NOTHING"""), {"s": lead[0]["id"]})
    sign_in("admin@example.test")
    res = client.post("/admin/test-data", data={"csrf_token": csrf_from(client, "/admin/test-data"),
                                                "do": "class_today", "instructor": lead[0]["email"]})
    assert res.status_code == 302
    moved = q("""SELECT s.local_date, s.time_zone FROM sessions s JOIN airtable_practice_changes c ON c.session_id = s.id
                  JOIN audit_log l ON l.entity_id = s.id AND l.action = 'test_data.class_today' LIMIT 1""")
    assert moved and moved[0]["local_date"] == datetime.now(ZoneInfo(moved[0]["time_zone"])).date()
