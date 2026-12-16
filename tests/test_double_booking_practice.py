"""The test site's double-booking practice set (Superadmin → Test data → Double booking): it makes the classes
around one test instructor, the instructor's pages show the overlaps handled, and every "Try" is refused."""

from __future__ import annotations

import html

import pytest
from sqlalchemy import text

from app import db
from tests.conftest import csrf_from

EMAIL = "dana.whitfield@example.test"
TEST_EMAIL = "dana.whitfield.dbl@instructors.example.test"


def run(app, sql: str, **params):
    with app.app_context():
        with db.engine().begin() as conn:
            res = conn.execute(text(sql), params)
            return [dict(r) for r in res.mappings()] if res.returns_rows else None


def post(client, data: dict):
    return client.post("/admin/test-data", data={**data, "csrf_token": csrf_from(client, "/admin/test-data")})


@pytest.fixture()
def dana(app):
    """Dana (a demo instructor) as a test-site instructor: an @instructors.example.test sign-in and a current
    First Aid / CPR / AED instructor certification. Put back afterwards."""
    run(app, "UPDATE user_accounts SET email = :t WHERE email = :e", t=TEST_EMAIL, e=EMAIL)
    added = run(app, """
        INSERT INTO instructor_certs (instructor_id, cert_type, expires_on)
        SELECT i.id, 'ARC_FA_CPR_AED_INSTRUCTOR_R25', current_date + 400
          FROM instructors i JOIN user_accounts a ON a.id = i.user_account_id
         WHERE a.email = :t
           AND NOT EXISTS (SELECT 1 FROM instructor_certs c WHERE c.instructor_id = i.id
                             AND c.cert_type = 'ARC_FA_CPR_AED_INSTRUCTOR_R25' AND c.expires_on >= current_date + 100)
        RETURNING id""", t=TEST_EMAIL)
    try:
        yield TEST_EMAIL
    finally:
        run(app, "DELETE FROM instructor_certs WHERE id = ANY(:ids)", ids=[r["id"] for r in added])
        run(app, "UPDATE user_accounts SET email = :e WHERE email = :t", t=TEST_EMAIL, e=EMAIL)


def test_the_double_booking_set_shows_each_overlap_handled(app, client, sign_in, dana):
    sign_in("admin@example.test")
    try:
        res = post(client, {"do": "double_booking", "who": "Dana Whitfield"})
        assert res.status_code == 302
        page = html.unescape(client.get("/admin/test-data").get_data(as_text=True))
        assert "Double booking" in page and dana in page
        rows = run(app, "SELECT slug, id FROM sessions WHERE slug LIKE 'nbc-dbl-%' ORDER BY starts_at, slug")
        keys = [r["slug"][len("nbc-dbl-")] for r in rows]
        assert keys == ["a", "b", "c", "e", "f"]

        for what, says in (("assign_b", "already teach another class at that time"),
                           ("request_b", "already teach another class at that time"),
                           ("choose_f", "Already chosen for another class at that time")):
            post(client, {"do": "double_booking_try", "what": what})
            page = html.unescape(client.get("/admin/test-data").get_data(as_text=True))
            assert says in page and "The database allowed it" not in page, what
        # nothing a Try did was kept
        assert run(app, """SELECT count(*) AS n FROM assignments a JOIN sessions s ON s.id = a.session_id
                            WHERE s.slug LIKE 'nbc-dbl-%' AND a.status = 'assigned'""")[0]["n"] == 1

        # what the instructor sees: B (overlaps A) isn't offered, C (back to back) is, E is chosen, F requested
        with app.app_context():
            from app import bidding
            iid = db.fetch_value("""SELECT i.id FROM instructors i JOIN user_accounts a ON a.id = i.user_account_id
                                     WHERE a.email = :e""", e=dana)
            open_slugs = {db.fetch_value("SELECT slug FROM sessions s JOIN class_offers o ON o.session_id = s.id "
                                         "WHERE o.id = :o", o=o["offer_id"]) for o in bidding.open_for(iid)}
        practice = {s[len("nbc-dbl-")] for s in open_slugs if s and s.startswith("nbc-dbl-")}
        assert practice == {"c"}

        # making it again replaces the set; Remove takes it all away
        assert post(client, {"do": "double_booking", "who": dana}).status_code == 302
        assert len(run(app, "SELECT id FROM sessions WHERE slug LIKE 'nbc-dbl-%'")) == 5
    finally:
        post(client, {"do": "double_booking_remove"})
    assert run(app, "SELECT id FROM sessions WHERE slug LIKE 'nbc-dbl-%'") == []
    assert run(app, "SELECT id FROM rooms WHERE name LIKE 'Practice room (double booking)%'") == []


def test_an_instructor_who_doesnt_qualify_gets_a_plain_answer(client, sign_in):
    sign_in("admin@example.test")
    post(client, {"do": "double_booking", "who": "nobody-like-this"})
    page = html.unescape(client.get("/admin/test-data").get_data(as_text=True))
    assert "No active test instructor account matches" in page
