"""An instructor's first sign-in on the live site: GHL emails a one-time link to choose a password
(app/password_setup.py). Off on the test site, where test instructors share the test password."""

from __future__ import annotations

import html
import re
import uuid

import pytest
from sqlalchemy import text

from app import db
from app.integrations import ghl, outbox
from tests.conftest import csrf_from
from tests.test_integrations import fake, leave_ledgers_as_found, q  # noqa: F401  (fixtures)

pytestmark = pytest.mark.usefixtures("leave_ledgers_as_found")


def text_of(res) -> str:
    return html.unescape(res.get_data(as_text=True))


def post(client, page: str, path: str, data: dict):
    return client.post(path, data={**data, "csrf_token": csrf_from(client, page)})


def new_instructor(client, sign_in, q) -> dict:
    email = f"newinst-{uuid.uuid4().hex[:8]}@example.test"
    sign_in("admin@example.test")
    role = "instructor"
    res = post(client, "/admin/users/new", "/admin/users/new",
               {"first_name": "Nia", "last_name": "New", "email": email, "role_code": role, "city_id": ""})
    assert res.status_code == 302, text_of(res)
    return q("SELECT id, email FROM user_accounts WHERE email = :e", e=email)[0]


def test_on_the_live_site_a_new_instructor_chooses_a_password_from_the_emailed_link(app, client, sign_in, q, fake):
    app.config["PASSWORD_SETUP_LINKS"] = True                   # as on the live site
    fake.ghl_contact_fields += ["nbc_password_link"]
    acct = new_instructor(client, sign_in, q)
    job = q("""SELECT idempotency_key FROM outbox_jobs WHERE operation = 'instructor_password_link'
                AND entity_id = :u""", u=acct["id"])
    assert len(job) == 1
    with app.app_context():
        ghl.load_custom_fields()
        assert outbox.deliver_now(job[0]["idempotency_key"]) == "succeeded"
    contact = fake.ghl_contacts[acct["email"]]
    assert (contact, "nbc-instructor-set-password") in fake.ghl_tag_events
    link = fake.ghl_contact_values[contact]["cf-contact-nbc_password_link"]
    path = "/welcome/" + link.rsplit("/welcome/", 1)[1]
    assert not q("SELECT 1 FROM action_tokens WHERE token_hash = :h", h=path.encode())    # only a hash is kept

    with client.session_transaction() as sess:
        sess.clear()
    page = text_of(client.get(path))
    assert "Choose your password" in page and acct["email"] in page
    res = post(client, path, path, {"password": "short", "confirm_password": "short"})
    assert res.status_code == 400 and "at least" in text_of(res)
    res = post(client, path, path, {"password": "a-good-password-1", "confirm_password": "another-one-123"})
    assert res.status_code == 400 and "don't match" in text_of(res)
    res = post(client, path, path, {"password": "a-good-password-1", "confirm_password": "a-good-password-1"})
    assert res.status_code == 302
    assert client.get("/teach").status_code == 200                                # signed in as the instructor
    assert q("SELECT email_verified_at FROM user_accounts WHERE id = :u", u=acct["id"])[0]["email_verified_at"]
    # The link works once; the password works from now on.
    with client.session_transaction() as sess:
        sess.clear()
    assert client.get(path).status_code == 404
    res = post(client, "/sign-in", "/sign-in", {"email": acct["email"], "password": "a-good-password-1"})
    assert res.status_code == 302
    # An admin can send a fresh link; the earlier unused one stops working.
    sign_in("admin@example.test")
    page = text_of(client.get(f"/admin/users/{acct['id']}"))
    assert "Email a new password link" in page
    post(client, f"/admin/users/{acct['id']}", f"/admin/users/{acct['id']}/password-link", {})
    assert len(q("SELECT 1 FROM outbox_jobs WHERE operation = 'instructor_password_link' AND entity_id = :u",
                 u=acct["id"])) == 2
    assert "Emailed a new link" in text_of(client.get(f"/admin/users/{acct['id']}"))


def test_on_the_test_site_nothing_is_emailed_and_the_link_page_is_off(app, client, sign_in, q):
    app.config.pop("PASSWORD_SETUP_LINKS", None)                # test site default (APP_ENV is not production)
    acct = new_instructor(client, sign_in, q)
    assert not q("SELECT 1 FROM outbox_jobs WHERE operation = 'instructor_password_link' AND entity_id = :u",
                 u=acct["id"])
    assert "Email a new password link" not in text_of(client.get(f"/admin/users/{acct['id']}"))
    res = post(client, f"/admin/users/{acct['id']}", f"/admin/users/{acct['id']}/password-link", {})
    assert res.status_code == 302 and not q(
        "SELECT 1 FROM outbox_jobs WHERE operation = 'instructor_password_link' AND entity_id = :u", u=acct["id"])
    assert client.get("/welcome/" + "x" * 43).status_code == 404


def test_an_instructor_who_already_signs_in_gets_no_link(app, client, sign_in, q):
    app.config["PASSWORD_SETUP_LINKS"] = True
    email = f"hasway-{uuid.uuid4().hex[:8]}@example.test"
    with app.app_context(), db.transaction() as conn:
        uid = conn.execute(text("INSERT INTO user_accounts (email, display_name, status) VALUES (:e, 'Has Way', 'active') "
                                "RETURNING id"), {"e": email}).scalar_one()
        conn.execute(text("INSERT INTO user_roles (user_account_id, role_code) VALUES (:u, 'student')"), {"u": uid})
        conn.execute(text("""INSERT INTO user_identities (user_account_id, provider, subject)
                             VALUES (:u, 'google', :s)"""), {"u": uid, "s": re.sub(r"\W", "", email)})
    sign_in("admin@example.test")
    post(client, f"/admin/users/{uid}", f"/admin/users/{uid}/roles", {"role_code": "instructor"})
    assert not q("SELECT 1 FROM outbox_jobs WHERE operation = 'instructor_password_link' AND entity_id = :u", u=uid)
