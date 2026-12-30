"""Instructor bids (migration 0013): classes open for requests, instructors requesting them in the portal, NBC
choosing through /api/v1, Airtable's assignment awarding the class, and the instructors' notices through GHL.

The database's own rules (who qualifies, the HUB window, who may choose) are checked in db/tests/schema_checks.sql;
these tests go through the app. Each test makes its own classes at night (02:00 UTC), when no demo class runs, so
nobody is blocked by a clash with a class they already teach.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta

import pytest
from sqlalchemy.exc import IntegrityError

from app import bidding, db
from app.integrations import ghl, outbox
from tests.test_api import api, make_key  # noqa: F401  (fixture)
from tests.test_desk import leave_the_demo_as_found, paid_seat, post, q, run, text_of  # noqa: F401
from tests.test_integrations import fake  # noqa: F401  (fixture)
from tests.test_without_enrollware import assign, future_class

FA = "ARC_FA_CPR_AED_INSTRUCTOR_R25"
EARLY = datetime.now(bidding.ET).replace(hour=3)          # before the notice hour: tick() queues no daily notice


def instructor_id(q, email: str) -> int:
    return q("""SELECT i.id FROM instructors i JOIN user_accounts u ON u.id = i.user_account_id
                 WHERE u.email = :e""", e=email)[0]["id"]


def night_class(run, days: int) -> dict:
    """A class about `days` from now at night, on a night its room is free."""
    for _ in range(30):
        try:
            return future_class(run, days=days + random.randint(0, 9), hour_utc=2)
        except IntegrityError:          # another test's class has the room that night
            continue
    raise AssertionError("no free night for a test class")


def tick(app, now=EARLY) -> dict:
    with app.app_context():
        return bidding.tick(now)


def offer_for(q, session_id: int, role: str = "lead") -> dict:
    return q("SELECT * FROM class_offers WHERE session_id = :s AND role = :r ORDER BY id DESC LIMIT 1",
             s=session_id, r=role)[0]


@pytest.fixture(autouse=True)
def certified(app, run, q):
    """Priya and Marcus hold a current First Aid instructor certification (the demo's are an older kind); the offers
    and certifications a test made are closed and removed afterwards."""
    started = q("SELECT now() AS t")[0]["t"]
    made = run("""INSERT INTO instructor_certs (instructor_id, cert_type, expires_on)
                  SELECT i.id, :c, current_date + 400 FROM instructors i JOIN user_accounts u ON u.id = i.user_account_id
                   WHERE u.email IN ('priya.raman@example.test', 'marcus.hale@example.test')
                  RETURNING id""", c=FA)
    yield
    run("""UPDATE class_offer_requests SET status = 'closed', decided_at = now()
            WHERE requested_at >= :t AND status IN ('pending', 'chosen')""", t=started)
    run("""UPDATE class_offers SET status = 'cancelled', closed_at = now(), closed_reason = 'Test finished.'
            WHERE status IN ('open', 'chosen') AND (opened_at >= :t
                  OR session_id IN (SELECT id FROM sessions WHERE created_at >= :t))""", t=started)
    run("DELETE FROM instructor_certs WHERE id = ANY(:ids)", ids=[m["id"] for m in made])
    run("UPDATE instructors SET status = 'inactive' WHERE created_at >= :t AND user_account_id IS NULL", t=started)


def outsider(run) -> int:
    """A Richmond instructor who isn't one of Richmond's HUB instructors (no portal account)."""
    iid = run("""INSERT INTO instructors (first_name, last_name, full_name, home_metro_id, email)
                 SELECT 'Olive', 'Outside', 'Olive Outside', id, :e FROM metros WHERE slug = 'richmond-va'
                 RETURNING id""", e=f"olive-{random.randint(0, 10**8)}@example.test")[0]["id"]
    run("INSERT INTO instructor_certs (instructor_id, cert_type, expires_on) VALUES (:i, :c, current_date + 400)",
        i=iid, c=FA)
    return iid


# --- Opening, the HUB window, and the instructor's requests ----------------------------------------------

def test_a_class_without_a_lead_opens_for_requests_and_the_hub_goes_first(app, client, sign_in, run, q):
    c = night_class(run, 20)
    tick(app)
    offer = offer_for(q, c["id"])
    assert offer["status"] == "open" and offer["priority_until"] is not None      # Richmond has HUB instructors
    assert tick(app).get("opened", 0) == 0 or offer_for(q, c["id"])["id"] == offer["id"]   # opened once
    olive = outsider(run)
    with app.app_context():
        assert offer["id"] not in [o["offer_id"] for o in bidding.open_for(olive)]
        assert bidding.hub_only_count(olive) >= 1
        with pytest.raises(bidding.BidError, match="HUB instructors only"):
            bidding.request_class(olive, offer["id"])

    # A HUB instructor sees it on the dashboard and on Open classes, and requests it.
    sign_in("priya.raman@example.test")
    assert "Classes open for bidding (" in text_of(client.get("/teach"))
    page = text_of(client.get("/teach/open-classes"))
    assert f"/teach/open-classes/{offer['id']}/request" in page
    res = post(client, "/teach/open-classes", f"/teach/open-classes/{offer['id']}/request", {})
    assert res.status_code == 302
    priya = instructor_id(q, "priya.raman@example.test")
    req = q("SELECT * FROM class_offer_requests WHERE class_offer_id = :o AND instructor_id = :i",
            o=offer["id"], i=priya)[0]
    assert req["status"] == "pending" and req["rank_inputs"]["hub_member"] is True
    page = text_of(client.get("/teach/open-classes"))
    assert f"/teach/open-classes/{offer['id']}/request" not in page and "Requested" in page
    with app.app_context(), pytest.raises(bidding.BidError, match="already requested"):
        bidding.request_class(priya, offer["id"])

    # Withdrawn, the class is back on the list; asking again reuses the same request.
    post(client, "/teach/open-classes", f"/teach/bids/{req['id']}/withdraw", {})
    assert q("SELECT status FROM class_offer_requests WHERE id = :r", r=req["id"])[0]["status"] == "withdrawn"
    assert f"/teach/open-classes/{offer['id']}/request" in text_of(client.get("/teach/open-classes"))
    post(client, "/teach/open-classes", f"/teach/open-classes/{offer['id']}/request", {})
    assert q("SELECT status FROM class_offer_requests WHERE id = :r", r=req["id"])[0]["status"] == "pending"
    # Someone else's request can't be withdrawn.
    sign_in("marcus.hale@example.test")
    post(client, "/teach/open-classes", f"/teach/bids/{req['id']}/withdraw", {})
    assert q("SELECT status FROM class_offer_requests WHERE id = :r", r=req["id"])[0]["status"] == "pending"

    # After the HUB's week, every qualified instructor may ask.
    run("UPDATE class_offers SET priority_until = now() - interval '1 minute' WHERE id = :o", o=offer["id"])
    with app.app_context():
        assert offer["id"] in [o["offer_id"] for o in bidding.open_for(olive)]
        assert bidding.request_class(olive, offer["id"])


# --- NBC chooses; Airtable's assignment awards ---------------------------------------------------------

def test_nbc_chooses_a_lead_and_airtable_s_assignment_awards_the_class(app, client, sign_in, api, run, q):
    c = night_class(run, 35)
    tick(app)
    offer = offer_for(q, c["id"])
    priya, marcus = instructor_id(q, "priya.raman@example.test"), instructor_id(q, "marcus.hale@example.test")
    with app.app_context():
        r_priya = bidding.request_class(priya, offer["id"])
        r_marcus = bidding.request_class(marcus, offer["id"])
    other = night_class(run, 36)
    tick(app)
    with app.app_context():
        r_elsewhere = bidding.request_class(priya, offer_for(q, other["id"])["id"])

    key = make_key(client, sign_in)
    res = api("GET", "/feeds/bids?status=live&limit=1000", key, who="ops@example.test")
    assert res.status_code == 200, res.json
    row = next(r for r in res.json["data"] if r["offer_id"] == offer["id"])
    assert row["class_id"] == c["public_id"] and row["role"] == "lead" and row["status"] == "open"
    assert [r["request_id"] for r in row["requests"]] == [r_priya, r_marcus]
    assert row["requests"][0]["facts"]["hub_member"] is True and row["requests"][0]["name"].startswith("Priya")
    assert api("GET", "/feeds/bids?status=nope", key, who="ops@example.test").status_code == 400
    assert api("GET", "/feeds/bids", key, who="manager@example.test").status_code == 200   # all customer service
    assert api("POST", f"/class-offers/{offer['id']}/choose", key, who="cs@example.test",
               json={"request_id": r_priya}).status_code == 403                          # a role without it can't
    assert api("GET", "/feeds/bids", key, who="cs@example.test").status_code == 403

    # Choosing: a request for another class is refused; the right one waits for Airtable.
    res = api("POST", f"/class-offers/{offer['id']}/choose", key, who="ops@example.test",
              json={"request_id": r_elsewhere})
    assert res.status_code == 400, res.json
    assert api("POST", f"/class-offers/{offer['id']}/choose", key, who="ops@example.test",
               json={"request_id": "x"}).status_code == 400
    res = api("POST", f"/class-offers/{offer['id']}/choose", key, who="ops@example.test", json={"request_id": r_marcus})
    assert res.status_code == 200, res.json
    assert res.json["data"]["status"] == "chosen" and "ASSIGN INSTRUCTOR" in res.json["data"]["message"]
    # Changing the choice: the first one is pending again.
    res = api("POST", f"/class-offers/{offer['id']}/choose", key, who="ops@example.test", json={"request_id": r_priya})
    assert res.status_code == 200, res.json
    assert {r["id"]: r["status"] for r in q("SELECT id, status FROM class_offer_requests WHERE class_offer_id = :o",
                                             o=offer["id"])} == {r_priya: "chosen", r_marcus: "pending"}
    assert q("SELECT action FROM audit_log WHERE entity_type = 'class_offer' AND entity_id = :o ORDER BY id DESC LIMIT 1",
             o=str(offer["id"]))[0]["action"] == "bid.choose"
    # Undo and choose again.
    assert api("POST", f"/class-offers/{offer['id']}/unchoose", key, who="ops@example.test").json["data"]["status"] == "open"
    assert api("POST", f"/class-offers/{offer['id']}/unchoose", key, who="ops@example.test").status_code == 400
    api("POST", f"/class-offers/{offer['id']}/choose", key, who="ops@example.test", json={"request_id": r_priya})
    sign_in("priya.raman@example.test")
    assert "Chosen (being confirmed)" in text_of(client.get("/teach/open-classes"))

    # The sync stays open while Airtable is empty, and the chosen name arriving there doesn't close it.
    tick(app)
    assert offer_for(q, c["id"])["status"] == "chosen"
    run("UPDATE sessions SET airtable_lead_instructor = 'Priya Raman' WHERE id = :s", s=c["id"])
    tick(app)
    assert offer_for(q, c["id"])["status"] == "chosen"
    # The sync assigns her: the class is awarded, Marcus is told no, and her notice is queued.
    aid = assign(run, c["id"], "priya.raman@example.test")
    o = offer_for(q, c["id"])
    assert o["status"] == "awarded"
    assert q("SELECT class_offer_request_id FROM assignments WHERE id = :a", a=aid)[0]["class_offer_request_id"] == r_priya
    assert {r["id"]: r["status"] for r in q("SELECT id, status FROM class_offer_requests WHERE class_offer_id = :o",
                                             o=offer["id"])} == {r_priya: "awarded", r_marcus: "declined"}
    assert tick(app).get("winners", 0) >= 1
    assert q("SELECT 1 FROM outbox_jobs WHERE operation = 'instructor_class_awarded' AND payload->>'request_id' = :r",
             r=str(r_priya))
    assert tick(app).get("winners", 0) == 0 or not q(
        "SELECT 1 FROM class_offer_requests WHERE id = :r AND awarded_notice_at IS NULL", r=r_priya)
    assert "You got this class" in text_of(client.get("/teach/open-classes"))
    sign_in("marcus.hale@example.test")
    assert "Not chosen" in text_of(client.get("/teach/open-classes"))


def test_naming_someone_else_in_airtable_or_cancelling_the_class_closes_the_offer(app, run, q):
    c = night_class(run, 50)
    tick(app)
    run("UPDATE sessions SET airtable_lead_instructor = 'Someone Else' WHERE id = :s", s=c["id"])
    tick(app)
    o = offer_for(q, c["id"])
    assert o["status"] == "cancelled" and o["closed_reason"] == "An instructor is named in Airtable."
    tick(app)
    assert offer_for(q, c["id"])["id"] == o["id"]                     # not opened again while Airtable names someone

    d = night_class(run, 51)
    tick(app)
    priya = instructor_id(q, "priya.raman@example.test")
    with app.app_context():
        rid = bidding.request_class(priya, offer_for(q, d["id"])["id"])
    run("UPDATE sessions SET is_published = false WHERE id = :s", s=d["id"])
    tick(app)
    assert offer_for(q, d["id"])["closed_reason"] == "The class was taken off sale."
    assert q("SELECT status FROM class_offer_requests WHERE id = :r", r=rid)[0]["status"] == "closed"


def test_staff_close_an_offer_and_open_one_by_hand(app, client, sign_in, api, run, q):
    c = night_class(run, 65)
    tick(app)
    offer = offer_for(q, c["id"])
    key = make_key(client, sign_in)
    res = api("POST", f"/class-offers/{offer['id']}/close", key, who="ops@example.test", json={"reason": "Dana covers it"})
    assert res.status_code == 200 and res.json["data"]["reason"] == "Closed by NBC staff: Dana covers it"
    assert api("POST", f"/class-offers/{offer['id']}/close", key, who="ops@example.test").status_code == 400
    tick(app)
    assert offer_for(q, c["id"])["id"] == offer["id"]                 # a staff-closed class isn't reopened by itself
    assert api("POST", f"/classes/{c['public_id']}/offers", key, who="ops@example.test",
               json={"role": "boss"}).status_code == 400
    assert api("POST", "/classes/not-a-class/offers", key, who="ops@example.test", json={"role": "lead"}).status_code == 404
    res = api("POST", f"/classes/{c['public_id']}/offers", key, who="ops@example.test", json={"role": "lead"})
    assert res.status_code == 201, res.json
    assert offer_for(q, c["id"])["id"] == res.json["data"]["offer_id"] != offer["id"]
    res = api("POST", f"/classes/{c['public_id']}/offers", key, who="ops@example.test", json={"role": "lead"})
    assert res.status_code == 400 and "already open" in res.json["error"]["message"]
    assert api("POST", f"/classes/{c['public_id']}/offers", key, who="cs@example.test",
               json={"role": "lead"}).status_code == 403


# --- Helper instructors ---------------------------------------------------------------------------------

def test_a_full_two_instructor_class_opens_a_helper_slot_and_choosing_assigns_at_once(app, client, sign_in, api,
                                                                                     run, q):
    c = night_class(run, 80)
    run("""UPDATE sessions SET location_type = 'co_instructor', room_max_student_count = 6, capacity = 6
            WHERE id = :s""", s=c["id"])
    assign(run, c["id"], "dana.whitfield@example.test")
    tick(app)
    assert not q("SELECT 1 FROM class_offers WHERE session_id = :s AND role = 'co'", s=c["id"])   # not full yet
    for _ in range(3):                                                # full at the one-instructor size (3)
        paid_seat(run, q, c["id"])
    tick(app)
    offer = offer_for(q, c["id"], "co")
    assert offer["status"] == "open"
    priya = instructor_id(q, "priya.raman@example.test")
    with app.app_context():
        rid = bidding.request_class(priya, offer["id"])
    key = make_key(client, sign_in)
    res = api("POST", f"/class-offers/{offer['id']}/choose", key, who="ops@example.test", json={"request_id": rid})
    assert res.status_code == 200, res.json
    assert res.json["data"]["status"] == "awarded" and "co-instructor" in res.json["data"]["message"]
    a = q("SELECT role, source, status, class_offer_request_id FROM assignments WHERE session_id = :s AND role = 'co'",
          s=c["id"])[0]
    assert a == {"role": "co", "source": "console", "status": "assigned", "class_offer_request_id": rid}
    sign_in("priya.raman@example.test")
    assert "Co" in text_of(client.get("/teach?tab=assignments"))


# --- Notices through GHL --------------------------------------------------------------------------------

def test_instructors_hear_about_new_open_classes_once_a_day_through_ghl(app, run, q, fake):
    fake.ghl_contact_fields += ["nbc_open_classes", "nbc_awarded_class", "nbc_portal_link"]
    c = night_class(run, 95)
    tick(app)
    offer = offer_for(q, c["id"])
    priya = instructor_id(q, "priya.raman@example.test")
    run("UPDATE app_settings SET value = 'null' WHERE key = 'bids_notice_last_on'")
    day = datetime.now(bidding.ET).replace(hour=10) + timedelta(days=random.randint(400, 40000))   # a day of its own
    assert "notices" not in tick(app, day.replace(hour=8))           # before the notice hour
    assert tick(app, day).get("notices", 0) >= 1
    assert tick(app, day + timedelta(hours=2)).get("notices", 0) == 0          # once a day
    key = f"bids-notice:{priya}:{day.date().isoformat()}"
    job = q("SELECT payload FROM outbox_jobs WHERE idempotency_key = :k", k=key)[0]
    assert offer["id"] in job["payload"]["offer_ids"]
    assert q("SELECT 1 FROM class_offer_notices WHERE class_offer_id = :o AND instructor_id = :i", o=offer["id"], i=priya)

    with app.app_context():
        ghl.load_custom_fields()
        assert outbox.deliver_now(key) == "succeeded"
    contact = fake.ghl_contacts["priya.raman@example.test"]
    assert (contact, "nbc-instructor-open-classes") in fake.ghl_tag_events
    listed = fake.ghl_contact_values[contact]["cf-contact-nbc_open_classes"]
    assert "First Aid" in listed and "Lead instructor" in listed and "Richmond" in listed
    assert fake.ghl_contact_values[contact]["cf-contact-nbc_portal_link"].endswith("/teach/open-classes")
    assert q("SELECT status FROM notifications WHERE kind = 'instructor_open_classes' AND dedupe_key = :k",
             k=f"ghl:{key}")[0]["status"] == "sent"

    # The winner's notice.
    with app.app_context():
        rid = bidding.request_class(priya, offer["id"])
    run("""UPDATE class_offers SET status = 'chosen', chosen_request_id = :r, chosen_at = now(),
                  chosen_by_user_id = (SELECT id FROM user_accounts WHERE email = 'ops@example.test') WHERE id = :o""",
        r=rid, o=offer["id"])
    assign(run, c["id"], "priya.raman@example.test")
    tick(app)
    with app.app_context():
        assert outbox.deliver_now(f"bids-awarded:{rid}") == "succeeded"
    assert (contact, "nbc-instructor-class-awarded") in fake.ghl_tag_events
    assert "Lead instructor" in fake.ghl_contact_values[contact]["cf-contact-nbc_awarded_class"]


def test_the_open_classes_notice_needs_its_ghl_field(app, run, q, fake):
    c = night_class(run, 105)
    tick(app)
    priya = instructor_id(q, "priya.raman@example.test")
    with app.app_context(), db.transaction() as conn:
        outbox.enqueue(conn, "ghl", "instructor_open_classes", key=f"t-bids-{c['id']}", entity_type="instructor",
                       entity_id=priya, payload={"instructor_id": priya, "offer_ids": [offer_for(q, c["id"])["id"]]})
    with app.app_context():
        ghl.load_custom_fields()                                      # the fake GHL hasn't got NBC Open Classes
    run("""UPDATE app_settings SET value = value - 'contact_open_classes'
            WHERE key = 'ghl_custom_field_ids' AND jsonb_typeof(value) = 'object'""")   # nor kept from before
    with app.app_context():
        result = outbox.deliver_now(f"t-bids-{c['id']}")
    err = q("SELECT status, last_error FROM outbox_jobs WHERE idempotency_key = :k", k=f"t-bids-{c['id']}")[0]
    assert result == "dead" and "Create missing fields in GHL" in err["last_error"], (result, err)
