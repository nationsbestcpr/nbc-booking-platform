"""Instructor assignments (Kim's desk, 12/17): the engine blocks double booking, and a class can have a lead, a
helper instructor and certified helpers (migration 0021).

The database's own rules are checked in db/tests/schema_checks.sql; these tests go through the app: the Ops Hub's
API, choosing in the bids flow, and what a certified helper sees in the portal. Classes are made at night (02:00 UTC)
on random days, so nobody clashes with a demo class.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.exc import DBAPIError, IntegrityError

from tests.test_api import api, make_key  # noqa: F401  (fixture)
from tests.test_desk import leave_the_demo_as_found, new_class, q, run, text_of  # noqa: F401
from tests.test_without_enrollware import assign

FA = "ARC_FA_CPR_AED_INSTRUCTOR_R25"
OPS = "ops@example.test"


def night(run, q, *, course: str = "FA_CPR_AED", days: int = 60, at: datetime | None = None) -> dict:
    """A class at night, `days` or more from now (or exactly at `at`), like a demo class of that course."""
    like = q("""SELECT s.id FROM sessions s JOIN course_families cf ON cf.id = s.course_family_id
                 WHERE cf.code = :c ORDER BY s.id LIMIT 1""", c=course)[0]["id"]
    for _ in range(30):
        start = at or (datetime.now(timezone.utc) + timedelta(days=days + random.randint(0, 300))).replace(
            hour=2, minute=random.randint(0, 50), second=0, microsecond=0)
        try:
            return new_class(run, seats=6, starts_at=start, like=like)
        except IntegrityError:          # another class has the room then
            if at:
                raise
    raise AssertionError("no free night for a test class")


def twin(run, session_id: int, *, shift: str = "0 hours") -> int:
    """A class at the same site, in another room, starting `shift` after the given one (overlapping unless shifted
    past its end)."""
    room = run("""INSERT INTO rooms (site_id, name, max_student_count)
                  SELECT site_id, 'Test room ' || substr(md5(random()::text), 1, 8), 12 FROM sessions WHERE id = :s
                  RETURNING id""", s=session_id)[0]["id"]
    return run("""INSERT INTO sessions (metro_id, site_id, room_id, course_family_id, delivery_mode, starts_at, ends_at,
                                        time_zone, slug, status, is_published, one_instructor_max,
                                        room_max_student_count, capacity)
                  SELECT metro_id, site_id, :room, course_family_id, delivery_mode, starts_at + CAST(:sh AS interval),
                         ends_at + CAST(:sh AS interval), time_zone, slug || '-' || substr(md5(random()::text), 1, 6),
                         'scheduled', true, 6, 12, 6
                    FROM sessions WHERE id = :s RETURNING id""", s=session_id, room=room, sh=shift)[0]["id"]


def instructor(q, email: str) -> dict:
    return q("""SELECT i.id, i.public_id::text AS public_id FROM instructors i
                  JOIN user_accounts u ON u.id = i.user_account_id WHERE u.email = :e""", e=email)[0]


@pytest.fixture(autouse=True)
def certified(run):
    """Priya and Marcus hold a current First Aid instructor certification for these tests."""
    made = run("""INSERT INTO instructor_certs (instructor_id, cert_type, expires_on)
                  SELECT i.id, :c, current_date + 800 FROM instructors i JOIN user_accounts u ON u.id = i.user_account_id
                   WHERE u.email IN ('priya.raman@example.test', 'marcus.hale@example.test') RETURNING id""", c=FA)
    yield
    run("DELETE FROM instructor_certs WHERE id = ANY(:ids)", ids=[m["id"] for m in made])


# --- Double booking ---------------------------------------------------------------------------

def test_an_instructor_cant_be_on_two_classes_at_the_same_time(run, q):
    a = night(run, q)
    assign(run, a["id"], "priya.raman@example.test")
    with pytest.raises(DBAPIError, match="assignments_no_instructor_clash"):
        assign(run, twin(run, a["id"], shift="1 hour"), "priya.raman@example.test")     # overlaps by 3 hours
    assign(run, twin(run, a["id"], shift="4 hours"), "priya.raman@example.test")         # starts as the first ends


def test_nbc_cant_choose_someone_already_chosen_for_another_class_then(client, sign_in, api, run, q):
    priya = instructor(q, "priya.raman@example.test")
    a = night(run, q)
    b = [{"id": twin(run, a["id"])}]
    offers = [run("""INSERT INTO class_offers (session_id, role, rate_cents) VALUES (:s, 'lead', 9000) RETURNING id""",
                  s=sid)[0]["id"] for sid in (a["id"], b[0]["id"])]
    reqs = [run("""INSERT INTO class_offer_requests (class_offer_id, instructor_id) VALUES (:o, :i) RETURNING id""",
                o=o, i=priya["id"])[0]["id"] for o in offers]
    key = make_key(client, sign_in)
    first = api("POST", f"/class-offers/{offers[0]}/choose", key, who=OPS, json={"request_id": reqs[0]})
    assert first.status_code == 200, first.json
    second = api("POST", f"/class-offers/{offers[1]}/choose", key, who=OPS, json={"request_id": reqs[1]})
    assert second.status_code == 400 and "Already chosen for another class at that time" in second.json["error"]["message"]
    # Undoing the first choice frees them.
    assert api("POST", f"/class-offers/{offers[0]}/unchoose", key, who=OPS).status_code == 200
    assert api("POST", f"/class-offers/{offers[1]}/choose", key, who=OPS,
               json={"request_id": reqs[1]}).status_code == 200


# --- Certified helpers --------------------------------------------------------------------------

def test_the_ops_hub_adds_and_removes_a_certified_helper(client, sign_in, api, run, q):
    it = night(run, q, course="IT")
    fa = night(run, q)
    marcus = instructor(q, "marcus.hale@example.test")
    key = make_key(client, sign_in)
    path = f"/classes/{it['public_id']}/certified-helpers"

    # Only Instructor Training classes, only people who may add helpers, only real instructor records.
    res = api("POST", f"/classes/{fa['public_id']}/certified-helpers", key, who=OPS, json={"instructor_id": marcus["public_id"]})
    assert res.status_code == 400 and "only for Instructor Training" in res.json["error"]["message"]
    assert api("POST", path, key, who="cs@example.test", json={"instructor_id": marcus["public_id"]}).status_code == 403
    assert api("POST", path, key, who=OPS, json={}).status_code == 400
    assert api("POST", path, key, who=OPS, json={"airtable_record_id": "recNOTANYONE00000"}).status_code == 404

    res = api("POST", path, key, who=OPS, json={"instructor_id": marcus["public_id"], "note": "Found by Kim"})
    assert res.status_code == 201, res.json
    added = res.json["data"]
    assert added["rate_cents"] == 5000 and "certified helper" in added["message"]
    row = q("SELECT role, status, source, rate_cents FROM assignments WHERE id = :a", a=added["assignment_id"])[0]
    assert row == {"role": "certified_helper", "status": "assigned", "source": "console", "rate_cents": 5000}
    assert q("""SELECT 1 FROM audit_log WHERE action = 'teaching.certified_helper_add' AND entity_id = :a""",
             a=added["assignment_id"])

    # Adding the same person again is a double booking.
    again = api("POST", path, key, who=OPS, json={"instructor_id": marcus["public_id"]})
    assert again.status_code == 400 and "another class at that time" in again.json["error"]["message"]

    listed = api("GET", path, key, who=OPS).json["data"]
    assert [h["instructor_id"] for h in listed] == [marcus["public_id"]]
    day = q("SELECT local_date::text AS d FROM sessions WHERE id = :s", s=it["id"])[0]["d"]
    found = [c for c in api("GET", f"/classes?course=IT&from={day}&to={day}", key, who=OPS).json["data"]
             if c["public_id"] == it["public_id"]]
    assert [i["role"] for i in found[0]["instructors"]] == ["certified_helper"]

    removed = api("POST", f"/certified-helpers/{added['assignment_id']}/remove", key, who=OPS, json={"reason": "Not needed"})
    assert removed.status_code == 200 and removed.json["data"]["status"] == "removed"
    assert api("POST", f"/certified-helpers/{added['assignment_id']}/remove", key, who=OPS).status_code == 400
    assert api("GET", path, key, who=OPS).json["data"][0]["status"] == "removed"


def test_a_certified_helper_sees_the_class_but_not_its_class_list(client, sign_in, api, run, q):
    it = night(run, q, course="IT")
    marcus = instructor(q, "marcus.hale@example.test")
    key = make_key(client, sign_in)
    assert api("POST", f"/classes/{it['public_id']}/certified-helpers", key, who=OPS,
               json={"instructor_id": marcus["public_id"]}).status_code == 201
    sign_in("marcus.hale@example.test")
    page = client.get(f"/teach/classes/{it['public_id']}")
    assert page.status_code == 200
    body = text_of(page)
    assert "Certified helper" in body and "You're the certified helper" in body and "Class list" not in body
    for sub in ("sign", "signed-roster", "class-list.csv"):
        assert client.get(f"/teach/classes/{it['public_id']}/{sub}").status_code in (404, 405)
    home = text_of(client.get("/teach?tab=assignments"))
    assert "Certified helper" in home                       # each upcoming class says the instructor's role
