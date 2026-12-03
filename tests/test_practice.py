"""Practice students on the real schedule (app/practice.py): what's loaded, that the database's rules hold, that
nothing about them reaches GHL or Stripe (loading, or acting on them later), and that Remove takes it all away."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from app import db, practice, testdata
from app.integrations import checkout, ghl, http, outbox
from tests.conftest import csrf_from


@pytest.fixture()
def q(app):
    def _q(sql: str, **params):
        with app.app_context():
            with db.engine().connect() as conn:
                return [dict(r) for r in conn.execute(text(sql), params).mappings()]
    return _q


@pytest.fixture()
def no_calls_out(monkeypatch):
    """Any call to GHL, Stripe or Airtable fails the test."""
    calls = []

    def refuse(method, url, **kw):
        calls.append((method, url))
        raise AssertionError(f"Nothing should be sent, but {method} {url} was")
    monkeypatch.setattr(http, "transport", refuse)
    return calls


@pytest.fixture()
def loaded(app, q, no_calls_out):
    with app.app_context():
        uid = testdata.default_admin()
        practice.remove(uid)
        jobs_before = q("SELECT coalesce(max(id), 0) AS m FROM outbox_jobs")[0]["m"]
        r = practice.load(uid, days_back=60, days_ahead=120, per_city=30)
    yield {"result": r, "uid": uid, "jobs_before": jobs_before}
    with app.app_context():
        practice.remove(uid)


def test_practice_students_fill_real_classes_without_breaking_the_rules(loaded, q, no_calls_out):
    r = loaded["result"]
    assert not r["skipped"] and r["seats"] > 0 and r["classes"] > 0
    assert r["skipped_classes"] == 0, r.get("first_refusal")
    # every practice person is made up: .test addresses, 555-01xx phones
    assert not q("SELECT 1 FROM orders o JOIN registrations r ON r.order_id = o.id "
                 "WHERE r.attendee_email LIKE :d AND o.buyer_email NOT LIKE :d", d="%@" + practice.DOMAIN)
    phones = q("SELECT DISTINCT buyer_phone_e164 AS p FROM orders WHERE buyer_email LIKE :d", d="%@" + practice.DOMAIN)
    assert phones and all(p["p"].startswith("+15555550") or p["p"].startswith("+15555551") for p in phones)
    # on the real schedule, not on invented test classes, and never over the seat limit
    assert not q("SELECT 1 FROM registrations r JOIN sessions s ON s.id = r.session_id "
                 "WHERE r.attendee_email LIKE :d AND s.slug LIKE 'nbc-test-%'", d="%@" + practice.DOMAIN)
    assert not q("""SELECT 1 FROM session_availability av WHERE av.seats_left < 0 AND av.session_id IN
                    (SELECT session_id FROM registrations WHERE attendee_email LIKE :d)""", d="%@" + practice.DOMAIN)
    # finished classes have attendance, upcoming ones are booked and paid (or invoiced)
    states = {x["status"] for x in q("""SELECT DISTINCT r.status FROM registrations r JOIN sessions s ON s.id = r.session_id
                                         WHERE r.attendee_email LIKE :d""", d="%@" + practice.DOMAIN)}
    assert "confirmed" in states
    past = q("""SELECT r.status, (SELECT count(*) FROM attendance_marks m WHERE m.registration_id = r.id) AS marks
                  FROM registrations r JOIN sessions s ON s.id = r.session_id
                 WHERE r.attendee_email LIKE :d AND s.starts_at < now() AND s.status <> 'cancelled'""",
             d="%@" + practice.DOMAIN)
    if past:
        assert {p["status"] for p in past} <= {"completed", "no_show", "cancelled", "forfeited"}
        assert all(p["marks"] == 1 for p in past if p["status"] in ("completed", "no_show"))
    # money adds up: each paid order's payments equal what it charged
    assert not q("""SELECT o.id FROM orders o WHERE o.buyer_email LIKE :d AND o.status IN ('paid', 'partially_refunded', 'refunded')
                      AND o.amount_paid_cents <> (SELECT coalesce(sum(amount_cents), 0) FROM payments p WHERE p.order_id = o.id)""",
                 d="%@" + practice.DOMAIN)
    # nothing queued for GHL or Stripe, and nothing called out
    assert not q("SELECT 1 FROM outbox_jobs WHERE id > :m", m=loaded["jobs_before"])
    assert no_calls_out == []


def test_loading_again_changes_nothing_unless_asked(app, loaded, q):
    with app.app_context():
        again = practice.load(loaded["uid"])
        assert again["skipped"] and again["seats"] == loaded["result"]["seats"]
        fresh = practice.load(loaded["uid"], days_back=60, days_ahead=120, per_city=30, again=True)
    assert not fresh["skipped"] and fresh["removed_before"] == loaded["result"]["seats"]
    assert fresh["seats"] == loaded["result"]["seats"]          # same classes, same students


def test_ghl_is_never_sent_a_practice_address(app, loaded, q, no_calls_out, monkeypatch):
    monkeypatch.setenv("GHL_API_TOKEN", "test-token")
    monkeypatch.setenv("GHL_LOCATION_ID", "test-location")
    with pytest.raises(outbox.NotSent):
        ghl.upsert_contact("Avery", "Quinn", "avery.quinn.1x1@" + practice.DOMAIN, "+15555550101")
    reg = q("SELECT id FROM registrations WHERE attendee_email LIKE :d AND status = 'confirmed' LIMIT 1",
            d="%@" + practice.DOMAIN)[0]
    with app.app_context():
        with db.transaction() as conn:
            outbox.enqueue(conn, "ghl", "sync_registration", key=f"practice-test:{reg['id']}",
                           entity_type="registration", entity_id=reg["id"], payload={"registration_id": reg["id"]})
        job = q("SELECT * FROM outbox_jobs WHERE idempotency_key = :k", k=f"practice-test:{reg['id']}")[0]
        assert outbox._run_one(job) == "cancelled"
    done = q("SELECT status, last_error FROM outbox_jobs WHERE id = :i", i=job["id"])[0]
    assert done["status"] == "cancelled" and "made-up" in done["last_error"]
    assert no_calls_out == []
    # a real address still goes (to the fake GHL here)
    assert not outbox.is_practice_address("someone@example.com")
    assert outbox.is_practice_address("x@" + practice.DOMAIN) and outbox.is_practice_address("y@instructors.example.test")


def test_a_practice_refund_is_settled_here_not_at_stripe(app, loaded, q, no_calls_out):
    row = q("""SELECT r.id, r.order_id, p.id AS payment_id FROM registrations r JOIN payments p ON p.order_id = r.order_id
                WHERE r.attendee_email LIKE :d AND r.status = 'confirmed' AND p.status = 'succeeded' LIMIT 1""",
            d="%@" + practice.DOMAIN)[0]
    with app.app_context():
        with db.transaction() as conn:
            fid = conn.execute(text("""
                INSERT INTO refunds (order_id, payment_id, registration_id, amount_cents, reason, source, status,
                                     requested_by_user_id)
                VALUES (:o, :p, :r, 500, 'goodwill', 'console', 'approved', :u) RETURNING id
            """), {"o": row["order_id"], "p": row["payment_id"], "r": row["id"], "u": loaded["uid"]}).scalar_one()
        checkout._refund_job({"payload": {"refund_id": fid}})
    assert q("SELECT status FROM refunds WHERE id = :f", f=fid)[0]["status"] == "succeeded"
    assert q("SELECT amount_refunded_cents FROM registrations WHERE id = :r", r=row["id"])[0]["amount_refunded_cents"] == 500
    assert no_calls_out == []


def test_remove_takes_it_all_away_and_keeps_the_classes(app, loaded, q):
    classes = [x["session_id"] for x in q("SELECT DISTINCT session_id FROM registrations WHERE attendee_email LIKE :d",
                                           d="%@" + practice.DOMAIN)]
    with app.app_context():
        r = practice.remove(loaded["uid"])
        after = practice.summary()
    assert r["removed"] and not any(after.values())
    assert not q("SELECT 1 FROM people WHERE email LIKE :d", d="%@" + practice.DOMAIN)
    assert not q("SELECT 1 FROM addons WHERE code IN (:k, :l)", k=practice.KIT, l=practice.LAMCARD)
    assert len(q("SELECT id FROM sessions WHERE id = ANY(:ids)", ids=classes)) == len(classes)


def test_never_on_the_live_site(app, monkeypatch):
    with app.app_context():
        monkeypatch.setitem(app.config, "APP_ENV", "production")
        with pytest.raises(testdata.TestDataError):
            practice.load(1)
        with pytest.raises(testdata.TestDataError):
            practice.remove(1)


def test_the_admin_page_loads_and_removes_them(client, sign_in, app, q, no_calls_out):
    sign_in("admin@example.test")
    page = client.get("/admin/test-data").get_data(as_text=True)
    assert "Practice students on the real schedule" in page
    try:
        res = client.post("/admin/test-data", data={"do": "practice", "csrf_token": csrf_from(client, "/admin/test-data")})
        assert res.status_code == 302
        assert q("SELECT count(*) AS n FROM registrations WHERE attendee_email LIKE :d", d="%@" + practice.DOMAIN)[0]["n"]
        assert "Remove the practice students" in client.get("/admin/test-data").get_data(as_text=True)
    finally:
        client.post("/admin/test-data", data={"do": "practice_remove",
                                              "csrf_token": csrf_from(client, "/admin/test-data")})
    assert not q("SELECT 1 FROM registrations WHERE attendee_email LIKE :d", d="%@" + practice.DOMAIN)
