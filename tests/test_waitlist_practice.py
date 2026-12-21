"""The test site's waiting-list practice set (Superadmin → Test data → Waiting list): two full classes, a list
with saved cards on the co-instructor one, the "free a seat" button enrolling the next person, and the tries the
rules refuse."""

from __future__ import annotations

import html

from sqlalchemy import text

from app import db
from tests.conftest import csrf_from


def page_text(res) -> str:
    return html.unescape(res.get_data(as_text=True))


def post(client, data: dict):
    return client.post("/admin/test-data", data={**data, "csrf_token": csrf_from(client, "/admin/test-data")})


def run(app, sql: str, **params):
    with app.app_context():
        with db.engine().begin() as conn:
            res = conn.execute(text(sql), params)
            return [dict(r) for r in res.mappings()] if res.returns_rows else None


def statuses(app) -> dict:
    rows = run(app, """SELECT w.first_name, w.status FROM waitlist_entries w JOIN sessions s ON s.id = w.session_id
                        WHERE s.slug LIKE 'nbc-wl-%'""")
    return {r["first_name"]: r["status"] for r in rows}


def test_the_waiting_list_set_shows_each_rule(app, client, sign_in):
    sign_in("admin@example.test")
    try:
        assert post(client, {"do": "waitlist_practice"}).status_code == 302
        page = page_text(client.get("/admin/test-data"))
        assert "Class W's waiting list" in page and "One-instructor location: no waiting list" in page
        classes = {r["slug"][len("nbc-wl-")]: r for r in run(app, """
            SELECT slug, location_type, waitlist_limit FROM sessions WHERE slug LIKE 'nbc-wl-%'""")}
        assert classes["w"]["location_type"] == "co_instructor" and classes["w"]["waitlist_limit"] == 4
        assert classes["n"]["location_type"] == "one_instructor" and classes["n"]["waitlist_limit"] == 0
        assert statuses(app) == {"Avery": "waiting", "Jordan": "waiting", "Casey": "card_declined", "Morgan": "left"}

        post(client, {"do": "waitlist_practice_free"})                  # Avery is charged (test card) and booked
        assert "charged (test card, no money) and booked" in page_text(client.get("/admin/test-data"))
        assert statuses(app)["Avery"] == "converted"
        post(client, {"do": "waitlist_practice_free"})                  # 1 seat: the group of 2 waits
        assert statuses(app)["Jordan"] == "waiting"
        post(client, {"do": "waitlist_practice_free"})                  # 2 seats: the group gets both
        assert statuses(app)["Jordan"] == "converted"
        assert run(app, """SELECT count(*) AS n FROM registrations r JOIN sessions s ON s.id = r.session_id
                            WHERE s.slug LIKE 'nbc-wl-w%' AND r.waitlist_entry_id IS NOT NULL
                              AND r.status = 'confirmed'""")[0]["n"] == 3
        assert not run(app, """SELECT 1 FROM payments p JOIN registrations r ON r.order_id = p.order_id
                                JOIN sessions s ON s.id = r.session_id WHERE s.slug LIKE 'nbc-wl-%'""")

        for what, says in (("join_one_instructor", "no waiting list"), ("join_same_course", "18 months")):
            post(client, {"do": "waitlist_practice_try", "what": what})
            page = page_text(client.get("/admin/test-data"))
            assert says in page and "The rules allowed it" not in page, what
    finally:
        post(client, {"do": "waitlist_practice_remove"})
    assert run(app, "SELECT id FROM sessions WHERE slug LIKE 'nbc-wl-%'") == []
    assert run(app, "SELECT id FROM rooms WHERE name LIKE 'Practice room (waiting list)%'") == []
