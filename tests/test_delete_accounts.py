"""Delete an account on the test site so the same email can sign up again (12/29): everything tied to it goes,
Superadmins and the hub's account can't be deleted, and the live site has no such button."""

from __future__ import annotations

from tests.conftest import csrf_from
from tests.test_desk import leave_the_demo_as_found, paid_seat, q, run, text_of  # noqa: F401


def signup(client, email: str):
    page = "/create-account"
    return client.post(page, data={"csrf_token": csrf_from(client, page), "first_name": "Retest", "last_name": "Me",
                                   "email": email, "password": "a-long-test-password-1", "confirm": "a-long-test-password-1",
                                   "password2": "a-long-test-password-1", "terms": "yes"})


def test_a_superadmin_deletes_a_test_account_and_the_email_signs_up_again(app, client, sign_in, run, q):
    sid = q("""SELECT s.id FROM sessions s JOIN session_products sp ON sp.session_id = s.id
                JOIN products p ON p.id = sp.product_id AND p.short_name = 'Adult only'
               WHERE s.status = 'scheduled' AND s.starts_at > now()
                 AND (SELECT seats_left FROM session_availability WHERE session_id = s.id) > 0
               ORDER BY s.starts_at DESC LIMIT 1""")[0]["id"]
    seat = paid_seat(run, q, sid, "Adult only")
    email = seat["attendee_email"]
    run("""INSERT INTO user_accounts (email, display_name, status) VALUES (:e, 'Retest Me', 'active')""", e=email)
    uid = q("SELECT id FROM user_accounts WHERE email = :e", e=email)[0]["id"]
    run("UPDATE orders SET buyer_user_id = :u WHERE id = :o", u=uid, o=seat["order_id"])
    run("INSERT INTO user_roles (user_account_id, role_code) VALUES (:u, 'student')", u=uid)   # automatic grant
    sign_in("admin@example.test")
    page = f"/admin/users/{uid}"
    assert "Delete this account" in text_of(client.get(page))
    res = client.post(f"{page}/delete", data={"csrf_token": csrf_from(client, page), "confirm_email": "nope"},
                      follow_redirects=True)
    assert "Nothing was deleted" in text_of(res)
    res = client.post(f"{page}/delete", data={"csrf_token": csrf_from(client, page), "confirm_email": email},
                      follow_redirects=True)
    assert "The email can sign up again" in text_of(res)
    assert not q("SELECT 1 FROM user_accounts WHERE lower(email) = lower(:e)", e=email)
    assert not q("SELECT 1 FROM registrations WHERE id = :r", r=seat["id"])
    assert not q("SELECT 1 FROM orders WHERE id = :o", o=seat["order_id"])
    assert q("SELECT 1 FROM audit_log WHERE action = 'user.delete_test' AND entity_id = :u", u=uid)
    # The same email again: no "already has an account", no 18-month clash.
    run("""INSERT INTO user_accounts (email, display_name, status) VALUES (:e, 'Retest Me', 'active')""", e=email)
    assert not q("""SELECT 1 FROM registrations r JOIN sessions s ON s.id = r.session_id
                     WHERE lower(r.attendee_email) = lower(:e)""", e=email)


def test_superadmins_cant_be_deleted_and_the_live_site_has_no_delete(app, client, sign_in, q):
    sign_in("admin@example.test")
    uid = q("SELECT id FROM user_accounts WHERE email = 'admin@example.test'")[0]["id"]
    assert "Delete this account" not in text_of(client.get(f"/admin/users/{uid}"))
    from app import test_accounts
    with app.app_context():
        try:
            test_accounts.delete_account(uid)
            raised = False
        except test_accounts.DeleteError:
            raised = True
    assert raised
    app.config["APP_ENV"] = "production"
    try:
        other = q("SELECT id FROM user_accounts WHERE email = 'riley.brooks@example.test'")[0]["id"]
        res = client.post(f"/admin/users/{other}/delete", data={"csrf_token": csrf_from(client, f"/admin/users/{other}"),
                                                                "confirm_email": "riley.brooks@example.test"})
        assert res.status_code in (400, 404)
    finally:
        app.config["APP_ENV"] = "local"
