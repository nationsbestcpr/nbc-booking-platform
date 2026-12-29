"""The booking engine's side of the Ops Hub desks (migration 0026, Build checklist booking engine section, 12/28):
desk messages and password resets, refund approvers, a dispute's evidence, alert routing (Teams, email, groups),
the not-confirmed list, cancelled and changed classes, the Ops Hub's unassign time, the helper-instructor cutoff,
Red Cross class numbers everywhere, birth dates and the Bring a Friend price."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app import alerts, booking_setup, class_changes, db, refunds
from app.integrations import outbox
from tests.conftest import csrf_from
from tests.test_api import api, make_key  # noqa: F401  (fixture)
from tests.test_desk import leave_the_demo_as_found, new_class, paid_seat, post, q, run, text_of  # noqa: F401
from tests.test_integrations import fake  # noqa: F401  (fixture)
from tests.test_without_enrollware import assign, future_class


def jobs(q, operation: str, entity_id: int | None = None) -> list[dict]:
    if entity_id is None:
        return q("SELECT payload, status, entity_id FROM outbox_jobs WHERE operation = :op ORDER BY id", op=operation)
    return q("SELECT payload, status FROM outbox_jobs WHERE operation = :op AND entity_id = :e ORDER BY id",
             op=operation, e=entity_id)


def setting(run, key: str, value: str) -> None:
    run("UPDATE app_settings SET value = CAST(:v AS jsonb) WHERE key = :k", k=key, v=value)


@pytest.fixture(autouse=True)
def _restore_settings(run):
    yield
    for k, v in (("google_review_url", '""'), ("class_survey_url", '""'), ("require_birth_date", "false"),
                 ("bring_a_friend_price_cents", "null")):
        setting(run, k, v)
    run("DELETE FROM staff_group_members")
    run("""UPDATE alert_routes SET group_code = CASE kind WHEN 'certificate_late' THEN 'class_processing'
                                                        WHEN 'roster_missing' THEN 'class_processing'
                                                        WHEN 'instructor_drop_after_hours' THEN 'class_processing'
                                                        WHEN 'instructor_unconfirmed' THEN 'vendor_relations'
                                                        WHEN 'instructor_cant_teach' THEN 'vendor_relations'
                                                        WHEN 'co_instructor_released' THEN 'vendor_relations'
                                                        ELSE 'customer_service' END""")


# --- Desk messages and password resets (e16, e17) ------------------------------------------------------------------

def test_the_desk_sends_confirmations_receipts_review_and_survey_links(client, sign_in, api, run, q):
    c = new_class(run, seats=3)
    seat = paid_seat(run, q, c["id"])
    k = make_key(client, sign_in, permissions=["student.view", "student.edit"])
    who = "manager@example.test"
    b = f"/bookings/{seat['public_id']}"
    assert api("POST", f"{b}/resend-confirmation", k, who=who).status_code == 202
    assert api("POST", f"{b}/send-receipt", k, who=who).status_code == 202
    kinds = [j["payload"]["kind"] for j in jobs(q, "booking_message", seat["id"])]
    assert kinds == ["confirmation", "receipt"]
    # The review link: off while no link is set, and only after the class.
    res = api("POST", f"{b}/review-link", k, who=who)
    assert res.status_code == 400 and "No Google review link" in res.json["error"]["message"]
    setting(run, "google_review_url", '"https://g.page/r/nbc-review"')
    res = api("POST", f"{b}/review-link", k, who=who)
    assert res.status_code == 400 and "completed the class" in res.json["error"]["message"]
    run("UPDATE registrations SET status = 'completed', completed_at = now() WHERE id = :r", r=seat["id"])
    assert api("POST", f"{b}/review-link", k, who=who).status_code == 202
    # The survey link, filled in for this student.
    assert api("GET", f"{b}/survey-link", k, who=who).status_code == 404
    setting(run, "class_survey_url", '"https://forms.example.com/s?b={booking}&c={course}&n={first_name}"')
    url = api("GET", f"{b}/survey-link", k, who=who).json["data"]["url"]
    assert f"b={seat['public_id']}" in url and "c=First%20Aid" in url and "n=Desk" in url
    # A password reset for a student account.
    assert api("POST", "/students/password-reset", k, who=who, json={"email": "riley.brooks@example.test"}).status_code == 202
    assert api("POST", "/students/password-reset", k, who=who, json={"email": "nobody@example.test"}).status_code == 404
    acted = q("SELECT action FROM audit_log WHERE entity_id = :r AND entity_type = 'registration' ORDER BY id", r=seat["id"])
    assert {"booking.confirmation_resend", "booking.receipt_send", "booking.review_link_send"} <= {a["action"] for a in acted}


def test_ghl_gets_the_receipt_link_and_the_tag(fake, app, run, q):
    fake.ghl_contact_fields += ["nbc_receipt_link", "nbc_class_details", "nbc_booking_link"]
    c = new_class(run, seats=3)
    seat = paid_seat(run, q, c["id"])
    with app.app_context():
        from app.integrations import ghl
        ghl.load_custom_fields()
        with db.transaction() as conn:
            outbox.enqueue(conn, "ghl", "booking_message", key=f"t-{uuid.uuid4().hex}", entity_type="registration",
                           entity_id=seat["id"], payload={"registration_id": seat["id"], "kind": "receipt"})
        outbox.run_due(targets=["ghl"])
    contact = fake.ghl_contacts[seat["attendee_email"]]
    assert (contact, "nbc-send-receipt") in fake.ghl_tag_events
    assert fake.ghl_contact_values[contact]["cf-contact-nbc_receipt_link"].endswith("/receipt")


def test_students_reset_a_forgotten_password(client, app, run, q):
    run("DELETE FROM notifications WHERE kind = 'password_reset'")            # a fresh 10-minute window
    started = q("SELECT now() AS t")[0]["t"]
    page = text_of(client.get("/sign-in"))
    assert "Forgot your password?" in page
    res = client.post("/forgot-password", data={"csrf_token": csrf_from(client, "/forgot-password"),
                                                "email": "riley.brooks@example.test"})
    assert "Check your email" in text_of(res)
    again = client.post("/forgot-password", data={"csrf_token": csrf_from(client, "/forgot-password"),
                                                  "email": "riley.brooks@example.test"})
    assert "Check your email" in text_of(again)                       # same answer, but only one link queued
    unknown = client.post("/forgot-password", data={"csrf_token": csrf_from(client, "/forgot-password"),
                                                    "email": "nobody-here@example.test"})
    assert "Check your email" in text_of(unknown)
    uid = q("SELECT id FROM user_accounts WHERE email = 'riley.brooks@example.test'")[0]["id"]
    recent = q("""SELECT payload FROM outbox_jobs WHERE operation = 'password_reset' AND entity_id = :u
                   AND created_at >= :t""", u=uid, t=started)
    assert len(recent) == 1
    from app import password_setup
    with app.app_context(), db.transaction() as conn:
        link = password_setup.new_link(conn, uid).replace("/welcome/", "/reset/")
    path = link.split("://", 1)[1].split("/", 1)[1]
    form = text_of(client.get(f"/{path}"))
    assert "Choose a New Password" in form and "riley.brooks@example.test" in form
    res = client.post(f"/{path}", data={"csrf_token": csrf_from(client, f"/{path}"), "password": "a-new-password-26",
                                        "confirm_password": "a-new-password-26"})
    assert res.status_code == 302
    assert client.get(f"/{path}").status_code == 404                  # one use
    run("""UPDATE user_identities SET password_hash = (SELECT password_hash FROM user_identities i
             JOIN user_accounts a ON a.id = i.user_account_id WHERE a.email = 'admin@example.test' AND i.provider = 'password')
            WHERE user_account_id = :u AND provider = 'password'""", u=uid)          # back to the demo password


def test_a_student_asks_for_their_confirmation_again_and_sees_how_to_fix_a_name(client, sign_in, run, q):
    c = new_class(run, seats=3)
    seat = paid_seat(run, q, c["id"])
    run("UPDATE registrations SET attendee_email = 'riley.brooks@example.test' WHERE id = :r", r=seat["id"])
    run("UPDATE orders SET buyer_email = 'riley.brooks@example.test' WHERE id = :o", o=seat["order_id"])
    run("UPDATE user_accounts SET email_verified_at = coalesce(email_verified_at, now()) WHERE email = 'riley.brooks@example.test'")
    sign_in("riley.brooks@example.test")
    page = f"/my/bookings/{seat['public_id']}"
    assert "Email me the confirmation again" in text_of(client.get(page))
    res = post(client, page, f"{page}/resend", {})
    assert res.status_code == 302
    assert jobs(q, "booking_message", seat["id"])
    run("""UPDATE registrations SET status = 'completed', completed_at = now(),
                  certificate_url = 'https://certs.example.org/1', certificate_recorded_at = now() WHERE id = :r""",
        r=seat["id"])
    done = text_of(client.get(page))
    assert "Name spelled wrong on the certificate?" in done and "support@redcrosstraining.org" in done


# --- Refund approvers (e15) and a dispute's evidence (e25) ---------------------------------------------------------

def test_only_refund_approvers_approve_refunds(client, sign_in, api, app, run, q):
    """0026 + 0031: while Refund approvers has members, a refund the Ops Hub asks for waits; the hub (which checks that
    its person is an approver) or a Superadmin approves it; nobody else, and the database refuses anyone else too."""
    c = new_class(run, seats=3)
    seat = paid_seat(run, q, c["id"])
    k = make_key(client, sign_in, permissions=["alerts.settings", "refund.issue", "refund.approve_large"])
    res = api("PUT", "/alert-settings", k, who="admin@example.test",
              json={"groups": {"refund_approvers": ["celine.hub@example.test"]}})
    assert res.status_code == 200, res.json
    group = next(g for g in res.json["data"]["groups"] if g["code"] == "refund_approvers")
    assert [m["email"] for m in group["members"]] == ["celine.hub@example.test"]
    assert q("SELECT status, deactivated_reason FROM user_accounts WHERE email = 'celine.hub@example.test'")[0] == \
        {"status": "deactivated", "deactivated_reason": "ops_hub_staff"}          # Ops Hub staff: no sign-in here
    try:
        asked = api("POST", f"/bookings/{seat['public_id']}/refunds", k, who="ivy.hub@example.test",
                    json={"amount_cents": 1000, "reason": "customer_cancel"})
        assert asked.status_code in (200, 201) and asked.json["data"]["status"] == "requested"
        rid = asked.json["data"]["id"]
        # The database refuses an approver who is neither in the group nor a Superadmin nor the Ops Hub.
        riley = q("SELECT id FROM user_accounts WHERE email = 'riley.brooks@example.test'")[0]["id"]
        with pytest.raises(Exception, match="refund approver"):
            run("UPDATE refunds SET approved_by_user_id = :u, status = 'approved', approved_at = now() WHERE id = :r",
                u=riley, r=rid)
        yes = api("POST", f"/refunds/{rid}/approve", k, who="celine.hub@example.test")
        assert yes.status_code == 200 and yes.json["data"]["status"] in ("succeeded", "processing")
        log = q("SELECT after FROM audit_log WHERE action = 'refund.approve' ORDER BY id DESC LIMIT 1")[0]["after"]
        assert log["for"] == "Celine Hub"
        # Add-ons are never refunded: only the seat's own price can go back.
        left = q("SELECT amount_paid_cents FROM registrations WHERE id = :r", r=seat["id"])[0]["amount_paid_cents"]
        too_much = api("POST", f"/bookings/{seat['public_id']}/refunds", k, who="admin@example.test",
                       json={"amount_cents": left, "reason": "customer_cancel"})
        assert too_much.status_code == 400
    finally:
        run("DELETE FROM staff_group_members WHERE group_code = 'refund_approvers'")


def test_a_disputes_evidence_comes_in_one_call(client, sign_in, api, run, q):
    c = new_class(run, seats=3)
    seat = paid_seat(run, q, c["id"])
    run("""INSERT INTO roster_signatures (registration_id, session_id, signed_name, signature_path, collected_by_user_id, ip)
           SELECT :r, :s, 'Desk Test', 'M1 1 L2 2', id, '203.0.113.9' FROM user_accounts WHERE email = 'admin@example.test'""",
        r=seat["id"], s=c["id"])
    did = run("""INSERT INTO payment_disputes (stripe_dispute_id, order_id, amount_cents, reason, status, livemode, raw)
                 VALUES (:d, :o, 10800, 'fraudulent', 'needs_response', false, '{}') RETURNING id""",
              d=f"dp_{uuid.uuid4().hex[:12]}", o=seat["order_id"])[0]["id"]
    k = make_key(client, sign_in, permissions=["payment.view"])
    res = api("GET", f"/disputes/{did}/evidence", k, who="admin@example.test")
    assert res.status_code == 200
    d = res.json["data"]
    assert d["dispute"]["reason"] == "fraudulent" and d["order"]["buyer_email"] == seat["attendee_email"]
    s0 = d["seats"][0]
    assert s0["booking_id"] == str(seat["public_id"]) and s0["signed_name"] == "Desk Test"
    assert s0["signed_from_ip"].startswith("203.0.113.9")
    assert api("GET", "/disputes/999999/evidence", k, who="admin@example.test").status_code == 404


# --- Alert routing (e30, e31) and the not-confirmed list (e8) ------------------------------------------------------

def test_alerts_follow_their_route_to_teams_and_each_members_email(client, sign_in, api, app, run, q, monkeypatch):
    k = make_key(client, sign_in, permissions=["alerts.settings", "alerts.view"])
    res = api("PUT", "/alert-settings", k, who="admin@example.test", json={
        "routes": [{"kind": "paid_without_seat", "group": "class_processing", "urgent": True, "email": True}],
        "groups": {"class_processing": ["admin@example.test", "ella.hub@example.test"]}})
    assert res.status_code == 200, res.json
    bad = api("PUT", "/alert-settings", k, who="admin@example.test", json={"groups": {"class_processing": ["riley.brooks@example.test"]}})
    assert bad.status_code == 400 and "student or instructor account" in bad.json["error"]["message"]
    c = new_class(run, seats=2)
    metro = q("SELECT metro_id FROM sessions WHERE id = :s", s=c["id"])[0]["metro_id"]
    key = f"route-{uuid.uuid4().hex[:8]}"
    # 0032 (checklist 6): with the engine's switch off (the default) it records the alert and sends staff nothing.
    with app.app_context(), db.transaction() as conn:
        quiet = alerts.raise_alert(conn, "paid_without_seat", key + "-quiet", "Paid, no seat", metro_id=metro)
    assert q("SELECT kind FROM team_alerts WHERE id = :a", a=quiet)[0]["kind"] == "paid_without_seat"
    assert jobs(q, "teams_alert", quiet) == [] and jobs(q, "team_alert_email", quiet) == []
    run("UPDATE app_settings SET value = 'true' WHERE key = 'engine_staff_alerts'")
    try:
        with app.app_context(), db.transaction() as conn:
            aid = alerts.raise_alert(conn, "paid_without_seat", key, "Paid, no seat", metro_id=metro)
    finally:
        run("UPDATE app_settings SET value = 'false' WHERE key = 'engine_staff_alerts'")
    assert q("SELECT desk FROM team_alerts WHERE id = :a", a=aid)[0]["desk"] == "class_processing"
    assert len(jobs(q, "teams_alert", aid)) == 1
    assert len(jobs(q, "team_alert_email", aid)) == 2
    # Teams: waits quietly until the webhook is set; then posts a card.
    sent = []
    from app.integrations import http, teams
    monkeypatch.setattr(http, "request", lambda method, url, **kw: sent.append((url, kw["json"])) or {})
    monkeypatch.delenv("TEAMS_WEBHOOK_URL", raising=False)
    with app.app_context():
        teams.teams_alert({"payload": {"alert_id": aid}})          # switch off (0032): dropped, nothing posted
    assert sent == []
    run("UPDATE app_settings SET value = 'true' WHERE key = 'engine_staff_alerts'")
    try:
        with app.app_context():
            with pytest.raises(http.NotConfigured):
                teams.teams_alert({"payload": {"alert_id": aid}})
            monkeypatch.setenv("TEAMS_WEBHOOK_URL", "https://example.webhook.office.com/hook")
            teams.teams_alert({"payload": {"alert_id": aid}})
    finally:
        run("UPDATE app_settings SET value = 'false' WHERE key = 'engine_staff_alerts'")
    assert sent and "Paid, no seat" in str(sent[0][1])
    # The page for the same settings.
    sign_in("admin@example.test")
    page = text_of(client.get("/admin/alert-settings"))
    assert "Class processing" in page and "Refund approvers" in page and "ella.hub@example.test" in page


def test_after_hours_drops_go_to_class_processing(client, sign_in, run, q, monkeypatch):
    monkeypatch.setattr(alerts, "after_hours", lambda moment, tz: True)
    c = future_class(run, days=4)
    aid = assign(run, c["id"], "priya.raman@example.test")
    sign_in("priya.raman@example.test")
    page = f"/teach/classes/{c['public_id']}"
    post(client, f"{page}/cant-teach", f"{page}/cant-teach", {"reason": "Flat tyre"})
    rid = q("SELECT id FROM instructor_requests WHERE assignment_id = :a", a=aid)[0]["id"]
    late = q("SELECT desk, title FROM team_alerts WHERE dedupe_key = :k", k=f"instructor_drop_after_hours:{rid}")
    assert late and late[0]["desk"] == "class_processing" and "After hours" in late[0]["title"]


def test_after_hours_uses_the_class_time_zone(app):
    with app.app_context():
        tue_noon_ny = datetime(2027, 1, 12, 17, 0, tzinfo=timezone.utc)           # 12:00 in New York
        assert not alerts.after_hours(tue_noon_ny, "America/New_York")
        assert alerts.after_hours(tue_noon_ny + timedelta(hours=8), "America/New_York")    # 20:00
        assert alerts.after_hours(datetime(2027, 1, 16, 17, 0, tzinfo=timezone.utc), "America/New_York")  # Saturday


def test_rosters_still_open_a_day_after_class_are_flagged(app, run, q):
    c = new_class(run, seats=2)
    paid_seat(run, q, c["id"])
    run("UPDATE sessions SET starts_at = now() - interval '50 hours', ends_at = now() - interval '46 hours' WHERE id = :s",
        s=c["id"])
    with app.app_context():
        alerts.scan()
        alerts.scan()
    raised = q("SELECT desk FROM team_alerts WHERE dedupe_key = :k", k=f"roster_missing:{c['id']}")
    assert len(raised) == 1 and raised[0]["desk"] == "class_processing"
    run("UPDATE sessions SET starts_at = starts_at + interval '80 years', ends_at = ends_at + interval '80 years' WHERE id = :s",
        s=c["id"])


def test_the_daily_not_confirmed_list_for_kim(client, sign_in, api, run, q):
    c = future_class(run, days=2)
    assign(run, c["id"], "priya.raman@example.test")
    k = make_key(client, sign_in, permissions=["teaching.coverage_view"])
    rows = api("GET", "/unconfirmed?days=3", k, who="admin@example.test").json["data"]
    mine = [r for r in rows if r["class_id"] == c["public_id"]]
    assert mine and mine[0]["first_name"] == "Priya"
    csv = api("GET", "/unconfirmed?days=3&format=csv", k, who="admin@example.test")
    assert csv.mimetype == "text/csv" and csv.get_data(as_text=True).startswith("Phone,First Name,Last Name,Notes")
    assert "Priya" in csv.get_data(as_text=True)


# --- Cancelled and changed classes (e5, e6, e7), unassign time (e10) ------------------------------------------------

def test_a_cancelled_class_tells_its_students_instructors_and_the_location_desk(app, run, q):
    c = future_class(run, days=6)
    seat = paid_seat(run, q, c["id"])
    aid = assign(run, c["id"], "priya.raman@example.test")
    run("UPDATE sessions SET status = 'cancelled', cancelled_at = now(), cancel_reason = 'Cancelled in Airtable' WHERE id = :s",
        s=c["id"])
    with app.app_context():
        assert class_changes.notify_cancelled() >= 1
        class_changes.notify_cancelled()
    assert q("SELECT status FROM registrations WHERE id = :r", r=seat["id"])[0]["status"] == "displaced"
    assert len(jobs(q, "class_cancelled_notice", seat["id"])) == 1
    assert len(jobs(q, "instructor_class_notice", aid)) == 1
    # The Ops Hub tells the location now: no "email the location" alert (12/29)
    assert not q("SELECT 1 FROM team_alerts WHERE dedupe_key = :k", k=f"class_cancelled_location:{c['id']}")


def test_the_public_page_of_a_cancelled_class_shows_classes_nearby(client, run, q):
    c = future_class(run, days=6)
    run("UPDATE sessions SET status = 'cancelled', cancelled_at = now(), cancel_reason = 'x' WHERE id = :s", s=c["id"])
    path = q("""SELECT '/' || m.slug || '/' || cf.slug || '/' || s.slug || '/' AS p FROM sessions s
                  JOIN metros m ON m.id = s.metro_id JOIN course_families cf ON cf.id = s.course_family_id
                 WHERE s.id = :s""", s=c["id"])[0]["p"]
    res = client.get(path)
    if res.status_code == 404:
        pytest.skip("the demo city isn't open for public class pages")
    page = text_of(res)
    assert "This class is cancelled" in page and "classes nearby" in page and "Book this class" not in page


def test_a_class_change_is_accepted_from_the_link(client, sign_in, api, app, run, q):
    a = future_class(run, days=8)
    b = future_class(run, days=9)
    seat = paid_seat(run, q, a["id"])
    other = paid_seat(run, q, a["id"])
    k = make_key(client, sign_in, permissions=["class.change", "class.view"])
    res = api("POST", f"/classes/{a['public_id']}/replace", k, who="manager@example.test",
              json={"to_class": b["public_id"], "what_changed": "date", "note": "Room booked twice"})
    assert res.status_code == 201 and res.json["data"]["seats"] == 2
    assert len(jobs(q, "class_change_notice", seat["id"])) == 1
    change = q("SELECT id FROM class_changes WHERE from_session_id = :a", a=a["id"])[0]["id"]
    with app.app_context(), db.transaction() as conn:
        link = class_changes.new_link(conn, change, seat["id"])
        link2 = class_changes.new_link(conn, change, other["id"])
    path = "/" + link.split("://", 1)[1].split("/", 1)[1]
    page = text_of(client.get(path))
    assert "Your Class" in page and "Yes, book me in the new class" in page
    res = client.post(path, data={"csrf_token": csrf_from(client, path), "choice": "accept"})
    assert "You're booked in the new class" in text_of(res)
    assert q("SELECT session_id, status FROM registrations WHERE id = :r", r=seat["id"])[0]["session_id"] == b["id"]
    path2 = "/" + link2.split("://", 1)[1].split("/", 1)[1]
    client.post(path2, data={"csrf_token": csrf_from(client, path2), "choice": "decline"})
    assert q("SELECT session_id FROM registrations WHERE id = :r", r=other["id"])[0]["session_id"] == a["id"]
    answers = api("GET", f"/classes/{a['public_id']}/changes", k, who="manager@example.test").json["data"][0]["students"]
    assert sorted(s["answer"] for s in answers) == ["accepted", "declined"]
    bad = api("POST", f"/classes/{a['public_id']}/replace", k, who="manager@example.test",
              json={"to_class": a["public_id"], "what_changed": "date"})
    assert bad.status_code == 400


def test_the_ops_hubs_unassign_time_counts_for_the_24_hour_rule(client, sign_in, api, run, q):
    c = future_class(run, days=5)
    aid = assign(run, c["id"], "priya.raman@example.test")
    run("UPDATE assignments SET awarded_at = now() - interval '3 days' WHERE id = :a", a=aid)
    inst = q("SELECT i.public_id FROM instructors i JOIN assignments a ON a.instructor_id = i.id WHERE a.id = :a", a=aid)[0]
    k = make_key(client, sign_in, permissions=["teaching.award", "class.view"])
    at = datetime.now(timezone.utc) - timedelta(hours=1)
    res = api("POST", f"/classes/{c['public_id']}/unassigned", k, who="admin@example.test",
              json={"instructor_id": str(inst["public_id"]), "at": at.isoformat(), "reason": "Asked to be removed"})
    assert res.status_code == 200 and res.json["data"]["notice_24h"] is True
    # The Airtable sync notices later: the Ops Hub's time is kept.
    run("""UPDATE assignments SET status = 'removed', released_at = LEAST(coalesce(unassign_reported_at, now()), now()),
                  released_by = 'ops', release_reason = 'The lead instructor changed in Airtable.' WHERE id = :a""", a=aid)
    row = q("SELECT released_at, unassign_reported_at FROM assignments WHERE id = :a", a=aid)[0]
    assert abs((row["released_at"] - at).total_seconds()) < 2
    detail = api("GET", f"/classes/{c['public_id']}", k, who="admin@example.test").json["data"]
    hist = detail["instructor_history"][0]
    assert hist["unassign_reported_at"] and hist["notice_hours"] > 24
    future = api("POST", f"/classes/{c['public_id']}/unassigned", k, who="admin@example.test",
                 json={"instructor_id": str(inst["public_id"]), "at": (at + timedelta(days=2)).isoformat()})
    assert future.status_code == 400


# --- Helper instructors (e9) ---------------------------------------------------------------------------------------

def co_class(run, *, hours: float) -> dict:
    start = datetime.now(timezone.utc) + timedelta(hours=hours)
    c = new_class(run, seats=12, starts_at=start.replace(second=0, microsecond=0))
    run("UPDATE sessions SET room_max_student_count = 20 WHERE id = :s", s=c["id"])      # a two-instructor room
    return c


def test_a_helper_instructor_opens_the_room_and_is_released_at_the_cutoff(app, run, q):
    c = co_class(run, hours=72)
    assert q("SELECT location_type, capacity FROM sessions WHERE id = :s", s=c["id"])[0]["location_type"] == "co_instructor"
    assign(run, c["id"], "priya.raman@example.test")
    co = run("""INSERT INTO assignments (session_id, instructor_id, role, source, rate_cents)
                SELECT :s, i.id, 'co', 'console', 5000 FROM instructors i JOIN user_accounts u ON u.id = i.user_account_id
                 WHERE u.email = 'marcus.hale@example.test' RETURNING id""", s=c["id"])[0]["id"]
    s = q("SELECT capacity, capacity_basis FROM sessions WHERE id = :s", s=c["id"])[0]
    assert (s["capacity"], s["capacity_basis"]) == (20, "co_instructor")
    with app.app_context():
        assert class_changes.co_status(c["id"]) == "secured"
    paid_seat(run, q, c["id"])
    run("UPDATE sessions SET starts_at = now() + interval '30 hours', ends_at = now() + interval '34 hours' WHERE id = :s",
        s=c["id"])
    with app.app_context():
        assert class_changes.co_cutoff() >= 1
        assert class_changes.co_status(c["id"]) == "cancelled"
    s = q("SELECT capacity, co_cancelled_at FROM sessions WHERE id = :s", s=c["id"])[0]
    assert s["capacity"] == 12 and s["co_cancelled_at"]
    assert q("SELECT status, release_reason FROM assignments WHERE id = :a", a=co)[0]["release_reason"] == "low_enrollment"
    assert len(jobs(q, "instructor_class_notice")) >= 2
    assert q("SELECT 1 FROM team_alerts WHERE dedupe_key = :k", k=f"co_instructor_released:{c['id']}")
    run("UPDATE sessions SET starts_at = starts_at + interval '80 years', ends_at = ends_at + interval '80 years' WHERE id = :s",
        s=c["id"])


def test_no_helper_instructor_is_added_inside_24_hours(run):
    c = co_class(run, hours=20)
    with pytest.raises(Exception, match="within 24 hours"):
        run("""INSERT INTO assignments (session_id, instructor_id, role, source, rate_cents)
               SELECT :s, i.id, 'co', 'console', 5000 FROM instructors i JOIN user_accounts u ON u.id = i.user_account_id
                WHERE u.email = 'marcus.hale@example.test'""", s=c["id"])
    run("UPDATE sessions SET starts_at = starts_at + interval '80 years', ends_at = ends_at + interval '80 years' WHERE id = :s",
        s=c["id"])


def test_the_instructor_sees_the_helper_instructor_and_their_phone(client, sign_in, run, q):
    c = co_class(run, hours=96)
    assign(run, c["id"], "priya.raman@example.test")
    run("""INSERT INTO assignments (session_id, instructor_id, role, source, rate_cents)
           SELECT :s, i.id, 'co', 'console', 5000 FROM instructors i JOIN user_accounts u ON u.id = i.user_account_id
            WHERE u.email = 'marcus.hale@example.test'""", s=c["id"])
    sign_in("priya.raman@example.test")
    page = text_of(client.get(f"/teach/classes/{c['public_id']}"))
    assert "Teaching team" in page and "Marcus" in page


# --- Red Cross numbers (e11), birth dates (e19), Bring a Friend price (e23), name corrections (e20) -----------------

def test_red_cross_class_numbers_work_with_the_switch_off(app, client, sign_in, api, q):
    k = make_key(client, sign_in, permissions=["class.red_cross_number"])
    app.config["REPLACING_ENROLLWARE"] = False
    try:
        cid = str(q("SELECT public_id FROM sessions WHERE id = 1")[0]["public_id"])
        res = api("PUT", f"/classes/{cid}/red-cross-numbers", k, who="admin@example.test", json={"numbers": ["CLS-26001"]})
        assert res.status_code == 200
    finally:
        app.config["REPLACING_ENROLLWARE"] = True
    sign_in("admin@example.test")
    assert "CLS-26001" in text_of(client.get("/admin/classes/1"))
    api("PUT", f"/classes/{cid}/red-cross-numbers", k, who="admin@example.test", json={"numbers": []})


def test_birth_dates_are_asked_when_switched_on_and_under_18s_marked(app, client, sign_in, run, q):
    from app import attendance
    c = new_class(run, seats=3)
    seat = paid_seat(run, q, c["id"])
    start = q("SELECT starts_at FROM sessions WHERE id = :s", s=c["id"])[0]["starts_at"]
    run("UPDATE registrations SET attendee_birth_date = :d WHERE id = :r", d=(start - timedelta(days=365 * 16)).date(),
        r=seat["id"])
    with app.app_context():
        roster = attendance.roster(c["id"])
    assert [r["under_18"] for r in roster if r["id"] == seat["id"]] == [True]
    setting(run, "require_birth_date", "true")
    from app.blueprints.book import _birth_date
    assert _birth_date({"a0_dob": ""}, "a0_dob", "You", {"ask_birth_date": True})[1] == "You: enter the date of birth."
    assert _birth_date({"a0_dob": "2099-01-01"}, "a0_dob", "You", {"ask_birth_date": True})[1] == "You: check the date of birth."
    assert _birth_date({"a0_dob": "1990-05-04"}, "a0_dob", "You", {"ask_birth_date": True})[0].year == 1990


def test_the_bring_a_friend_price_is_a_setting(app, run):
    setting(run, "bring_a_friend_price_cents", "7500")
    with app.app_context():
        assert booking_setup.friend_price(10800) == 7500
        assert booking_setup.friend_price(6500) == 6500             # never above the class price
    setting(run, "bring_a_friend_price_cents", "null")
    with app.app_context():
        assert booking_setup.friend_price(10800) == 10800 - booking_setup.bring_a_friend()["discount_cents"]


def test_refunds_module_knows_its_approvers(app, run):
    with app.app_context():
        assert refunds.approvers() == []


# --- The payment desk (e14), add-ons after booking (e18), corporate codes (e13), the bidding directory (e37) --------

def addon(run, code: str, cents: int, per: str = "seat") -> int:
    return run("""INSERT INTO addons (code, name, price_cents, per, show_on_booking_page)
                  VALUES (:c, :n, :p, :per, true)
                  ON CONFLICT (code) DO UPDATE SET price_cents = EXCLUDED.price_cents, show_on_booking_page = true
                  RETURNING id""", c=code, n=f"Test {code}", p=cents, per=per)[0]["id"]


def test_extras_are_bought_after_booking_by_the_student_and_by_the_desk(client, sign_in, api, app, run, q):
    lam = addon(run, f"lam-{uuid.uuid4().hex[:4]}", 1500)
    c = new_class(run, seats=3)
    seat = paid_seat(run, q, c["id"])
    run("UPDATE registrations SET attendee_email = 'riley.brooks@example.test' WHERE id = :r", r=seat["id"])
    sign_in("riley.brooks@example.test")
    page = f"/my/bookings/{seat['public_id']}"
    assert "Add extras" in text_of(client.get(page))
    res = client.post(f"{page}/addons", data={"csrf_token": csrf_from(client, page), "addon_id": [str(lam)]})
    assert res.status_code == 302                                  # the test site records it as paid at once
    paid = q("""SELECT oa.status, oa.registration_id, o.channel, o.parent_order_id, o.status AS order_status
                  FROM order_addons oa JOIN orders o ON o.id = oa.order_id WHERE oa.addon_id = :a""", a=lam)
    assert paid and paid[0]["status"] == "paid" and paid[0]["registration_id"] == seat["id"]
    assert paid[0]["channel"] == "web" and paid[0]["parent_order_id"] == seat["order_id"]
    assert "Add extras" not in text_of(client.get(page)) or str(lam) not in text_of(client.get(page))
    # The desk adds one too (recorded as the seller).
    other = addon(run, f"kit-{uuid.uuid4().hex[:4]}", 2000, per="booking")
    k = make_key(client, sign_in, permissions=["student.view", "student.edit", "booking.create_phone"])
    opts = api("GET", f"/bookings/{seat['public_id']}/addon-options", k, who="manager@example.test").json["data"]
    assert other in [o["id"] for o in opts] and lam not in [o["id"] for o in opts]
    res = api("POST", f"/bookings/{seat['public_id']}/addons", k, who="manager@example.test", json={"addon_ids": [other]})
    assert res.status_code == 201 and res.json["data"]["total_cents"] == 2000
    sold = q("""SELECT o.channel, u.email FROM orders o JOIN order_addons oa ON oa.order_id = o.id
                  JOIN user_accounts u ON u.id = o.created_by_user_id WHERE oa.addon_id = :a""", a=other)[0]
    assert (sold["channel"], sold["email"]) == ("admin", "manager@example.test")
    run("UPDATE addons SET show_on_booking_page = false WHERE id IN (:a, :b)", a=lam, b=other)


def test_the_payment_desk_lists_what_is_still_due(client, sign_in, api, run, q):
    c = new_class(run, seats=3)
    seat = paid_seat(run, q, c["id"], paid=False, channel="invoice")
    run("""UPDATE orders SET status = 'awaiting_payment', invoice_due_on = current_date + 14,
                  buyer_company = 'Harbor Shipyard', amount_paid_cents = 0 WHERE id = :o""", o=seat["order_id"])
    k = make_key(client, sign_in, permissions=["payment.view"])
    rows = api("GET", "/payments-due", k, who="admin@example.test").json["data"]
    mine = [r for r in rows if r["buyer_email"] == seat["attendee_email"]]
    assert mine and mine[0]["buyer_company"] == "Harbor Shipyard" and mine[0]["status"] == "awaiting_payment"


def test_a_company_code_pays_for_whole_seats_and_its_contact_sees_who_used_them(client, sign_in, api, app, run, q):
    from datetime import date
    from app.integrations import checkout
    k = make_key(client, sign_in, permissions=["corporate.manage"])
    email = f"poc-{uuid.uuid4().hex[:6]}@example.test"
    res = api("POST", "/corporate-codes", k, who="manager@example.test", json={
        "company": "Harbor Shipyard", "poc_email": email, "poc_first_name": "Pat", "poc_last_name": "Lead",
        "seats": 2, "expires_on": (date.today() + timedelta(days=90)).isoformat(), "courses": ["FA_CPR_AED"]})
    assert res.status_code == 201, res.json
    code = res.json["data"]["code"]
    assert res.json["data"]["poc_account_created"]
    assert q("SELECT 1 FROM user_roles ur JOIN user_accounts a ON a.id = ur.user_account_id "
             "WHERE a.email = :e AND ur.role_code = 'student'", e=email)
    assert jobs(q, "password_reset")                                  # the contact gets a link to choose a password
    c = new_class(run, seats=4)
    product = q("SELECT product_id, price_cents FROM session_products WHERE session_id = :s ORDER BY price_cents DESC LIMIT 1",
                s=c["id"])[0]
    people = [checkout.Person("Ana", "One", f"a-{uuid.uuid4().hex[:6]}@example.test"),
              checkout.Person("Ben", "Two", f"b-{uuid.uuid4().hex[:6]}@example.test")]
    with app.test_request_context():
        made = checkout._start(session_public_id=c["public_id"], product_id=product["product_id"],
                               buyer=checkout.Person("Pat", "Lead", email), attendees=people,
                               base_url="http://localhost", credit_code=code.lower())
    order = q("SELECT status, total_cents, discount_cents, amount_paid_cents FROM orders WHERE id = :o", o=made["order_id"])[0]
    assert order["status"] == "paid" and order["total_cents"] == 0 and order["discount_cents"] == 2 * product["price_cents"]
    seats = q("SELECT status, discount_cents, amount_paid_cents FROM registrations WHERE order_id = :o", o=made["order_id"])
    assert all(s["status"] == "confirmed" and s["amount_paid_cents"] == 0 for s in seats)
    detail = api("GET", f"/corporate-codes/{code}", k, who="manager@example.test").json["data"]
    assert detail["seats_left"] == 0 and len(detail["uses"]) == 2
    # No seats left: the next booking is refused, and the database refuses a third seat on its own.
    with app.test_request_context(), pytest.raises(checkout.BookingError, match="no seats left"):
        checkout.start(session_public_id=c["public_id"], product_id=product["product_id"],
                       buyer=checkout.Person("Cy", "Three", f"c-{uuid.uuid4().hex[:6]}@example.test"),
                       attendees=[checkout.Person("Cy", "Three", f"c-{uuid.uuid4().hex[:6]}@example.test")],
                       base_url="http://localhost", credit_code=code)
    more = api("POST", f"/corporate-codes/{code}/seats", k, who="manager@example.test", json={"add": 3})
    assert more.json["data"]["seats_left"] == 3
    # The contact's page.
    run("""INSERT INTO user_identities (user_account_id, provider, subject, password_hash, password_changed_at)
           SELECT a.id, 'password', a.email, i.password_hash, now() FROM user_accounts a,
                  (SELECT password_hash FROM user_identities x JOIN user_accounts y ON y.id = x.user_account_id
                    WHERE y.email = 'admin@example.test' AND x.provider = 'password') i WHERE a.email = :e""", e=email)
    sign_in(email)
    assert "Your company's seats" in text_of(client.get("/my"))
    page = text_of(client.get("/my/company"))
    assert "Harbor Shipyard" in page and code in page and "Ana One" in page and "First Aid" in page


def test_credit_and_company_codes_never_share_a_code(run, q):
    code = q("SELECT code FROM credit_codes LIMIT 1")
    if not code:
        pytest.skip("no credit code in the demo")
    with pytest.raises(Exception, match="already taken"):
        run("""INSERT INTO corporate_codes (code, company_name, poc_user_id, seats_total, expires_at, livemode,
                                            created_by_user_id)
               SELECT :c, 'X', id, 1, now() + interval '1 day', false, id FROM user_accounts WHERE email = 'admin@example.test'""",
            c=code[0]["code"])


def test_instructors_search_every_open_class_by_zip_and_miles(client, sign_in, run, q):
    sign_in("priya.raman@example.test")
    page = text_of(client.get("/teach/open-classes"))
    assert "ZIP code" in page and "See every open class" in page
    zip_code = q("SELECT postal_code FROM sites WHERE latitude IS NOT NULL AND postal_code IS NOT NULL LIMIT 1")
    if zip_code:
        res = text_of(client.get(f"/teach/open-classes?zip={zip_code[0]['postal_code']}&miles=50"))
        assert "Open classes" in res and "Just the ones I can request" in res
    unknown = text_of(client.get("/teach/open-classes?zip=99999"))
    assert "don't have locations near ZIP 99999" in unknown
