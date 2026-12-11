"""Instructor applicants: a temporary account that sees only its applications until it's validated (12/11), and
the applicant's own view of their document checks."""

from __future__ import annotations

from sqlalchemy import text

from test_vendor_apply import answers, dbq, files, send  # noqa: F401  (dbq is a fixture)
from test_vendor_checks import apply_and_check, claude, reading, run_checks  # noqa: F401  (claude: fixture)


def _set(app, sql, **params):
    from app import db
    with app.app_context():
        with db.transaction() as conn:
            conn.execute(text(sql), params)


def test_an_applicant_sees_only_their_applications_and_password(client):
    send(client, answers(), files())                               # signs in
    page = client.get("/my/vendor-application").get_data(as_text=True)
    nav = page[page.index('<nav aria-label="Your application"'):]
    nav = nav[:nav.index("</nav>")]
    assert "Your applications" in nav and "Associate Partner application" in nav and "Password" in nav
    assert "Profile" not in nav and "Dashboard" not in nav
    for path in ("/my", "/account/profile", "/dashboard"):
        r = client.get(path)
        assert r.status_code == 302 and r.headers["Location"].endswith("/my/vendor-application"), path
    assert client.get("/account/settings").status_code == 200
    assert client.get("/become-a-vendor").status_code == 200       # public pages stay open
    assert client.get("/").status_code in (200, 302)


def test_a_validated_applicant_gets_the_full_account(client, app, dbq):
    data = answers()
    send(client, data, files())
    _set(app, "UPDATE vendor_applications SET status = 'active' WHERE email = :e", e=data["email"])
    assert client.get("/my").status_code == 200
    assert "Profile" in client.get("/my/vendor-application").get_data(as_text=True)


def test_a_student_who_also_applies_keeps_the_full_account(client, app, dbq):
    data = answers()
    send(client, data, files())
    uid = dbq.fetch_value("SELECT id FROM user_accounts WHERE email = :e", e=data["email"])
    _set(app, "INSERT INTO user_roles (user_account_id, role_code) VALUES (:u, 'student')", u=uid)
    assert client.get("/my").status_code == 200


def test_the_sign_in_ends_30_days_after_every_application_closed(client, app, dbq):
    data = answers()
    send(client, data, files())
    _set(app, "UPDATE vendor_applications SET status = 'withdrawn' WHERE email = :e", e=data["email"])
    _set(app, "UPDATE associate_applications SET status = 'withdrawn' WHERE email = :e", e=data["email"])
    assert client.get("/my/vendor-application").status_code == 200   # can still read the outcome
    _set(app, "UPDATE vendor_applications SET status_changed_at = now() - interval '31 days' WHERE email = :e", e=data["email"])
    _set(app, "UPDATE associate_applications SET status_changed_at = now() - interval '31 days' WHERE email = :e", e=data["email"])
    r = client.get("/my/vendor-application")
    assert r.status_code == 302 and "/sign-in" in r.headers["Location"]
    assert client.get("/my/vendor-application").status_code == 302       # signed out


def test_the_applicant_sees_what_was_checked_on_each_document(client, app, dbq, claude):
    a, docs, _, _ = apply_and_check(client, app, dbq, claude,
                                    {"W-9": reading(is_irs_w9=True, name_filled=True, tin_filled=False, signed=True)})
    page = client.get("/my/vendor-application").get_data(as_text=True)
    assert "Your document checks" in page and "checked</strong>" in page
    assert "Your name matches your application" in page and "Not expired: expires" in page
    assert 'class="cl-bad"' in page and "SSN or EIN filled in" in page
    assert "registry_listing" not in page and "date_of_birth" not in page


def test_an_admin_viewing_as_an_applicant_can_return_to_their_account(client, app, dbq, sign_in):
    from test_view_as import stop, view_as
    data = answers()
    send(client, data, files())
    applicant = dbq.fetch_value("SELECT id FROM user_accounts WHERE email = :e", e=data["email"])
    sign_in("admin@example.test")
    assert view_as(client, applicant).status_code == 302
    page = client.get("/my/vendor-application").get_data(as_text=True)
    assert "Return to my account" in page and "Your document checks" in page
    res = stop(client)
    assert res.status_code == 302 and res.headers["Location"] == f"/admin/users/{applicant}"
    assert "Viewing as" not in client.get("/admin").get_data(as_text=True)


def test_staff_can_tie_an_application_to_an_account_that_already_exists(client, app, dbq, sign_in):
    data = answers()
    send(client, data, files())
    app_id = dbq.fetch_value("SELECT id FROM vendor_applications WHERE email = :e", e=data["email"])
    _set(app, "UPDATE vendor_applications SET user_account_id = NULL WHERE id = :a", a=app_id)
    sign_in("admin@example.test")
    page = client.get(f"/vendor-applications/{app_id}").get_data(as_text=True)
    assert "Tie to this account" in page
    from tests.conftest import csrf_from
    token = csrf_from(client, f"/vendor-applications/{app_id}")
    r = client.post(f"/vendor-applications/{app_id}/account", data={"email": "nobody@example.test", "csrf_token": token})
    assert r.status_code == 302
    assert dbq.fetch_value("SELECT user_account_id FROM vendor_applications WHERE id = :a", a=app_id) is None
    r = client.post(f"/vendor-applications/{app_id}/account", data={"email": data["email"].upper(), "csrf_token": token})
    owner = dbq.fetch_value("SELECT id FROM user_accounts WHERE lower(email) = lower(:e)", e=data["email"])
    assert dbq.fetch_value("SELECT user_account_id FROM vendor_applications WHERE id = :a", a=app_id) == owner
    assert dbq.fetch_value("SELECT count(*) FROM audit_log WHERE action = 'vendor_application.link_account' "
                           "AND entity_id = :a", a=app_id) == 1
