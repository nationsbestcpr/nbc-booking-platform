"""Test setup.

App tests need a database loaded with db/schema.sql, db/seed.sql and
db/demo.sql. Point TEST_DATABASE_URL at it:

    createdb nbc_test
    psql nbc_test -f db/schema.sql -f db/seed.sql -f db/demo.sql
    TEST_DATABASE_URL=postgresql:///nbc_test pytest

Without TEST_DATABASE_URL the database tests are skipped. Tests that create
accounts use unique emails, so the database can be reused between runs.
"""

from __future__ import annotations

import os
import re

import pytest

from app import create_app

DEMO_PASSWORD = "demo-password"


@pytest.fixture(scope="session")
def database_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set")
    return url


# People hold Superadmin, Instructor or Student (0031); customer service works in the Ops Hub, whose own account
# holds the Customer service role (no sign-in). So that the permission checks themselves keep being tested,
# cs@example.test holds a test-only role with the desk's old, narrower permissions (in policy, no approvals) and
# viewer@example.test one that only looks. manager@, ops@ and the other demo staff keep the Ops Hub's role: they act
# through the API as the hub would, and can't sign in.
LIMITED_DESK = ["booking.cancel", "booking.create_invoice", "booking.create_phone", "booking.transfer",
                "booking.transfer_bulk", "class.view", "payment.charge_saved_card", "payment.view", "refund.issue",
                "shipping.manage", "student.edit", "student.note", "student.view", "waitlist.manage", "waitlist.view"]
LOOK_ONLY = ["class.view", "report.view", "teaching.coverage_view", "waitlist.view"]


@pytest.fixture(scope="session", autouse=True)
def limited_test_roles(database_url):
    from sqlalchemy import create_engine, text
    engine = create_engine(database_url.replace("postgresql://", "postgresql+psycopg://", 1))
    with engine.begin() as conn:
        for code, name, perms, email in (("test_desk_limited", "Desk, limited (test)", LIMITED_DESK, "cs@example.test"),
                                         ("test_look_only", "Look only (test)", LOOK_ONLY, "viewer@example.test")):
            conn.execute(text("""
                INSERT INTO roles (code, name, description, dashboard_key, sign_in_method, is_staff, is_scopable,
                                   sort_order)
                VALUES (:c, :n, 'test role', 'customer_service', 'microsoft', true, true, 90)
                ON CONFLICT (code) DO NOTHING"""), {"c": code, "n": name})
            conn.execute(text("""INSERT INTO role_permissions (role_code, permission_code)
                                 SELECT :c, unnest(CAST(:p AS text[])) ON CONFLICT DO NOTHING"""),
                         {"c": code, "p": perms})
            conn.execute(text("""
                INSERT INTO user_roles (user_account_id, role_code)
                SELECT a.id, :c FROM user_accounts a WHERE a.email = :e
                   AND NOT EXISTS (SELECT 1 FROM user_roles ur WHERE ur.user_account_id = a.id AND ur.role_code = :c
                                      AND ur.revoked_at IS NULL)"""), {"c": code, "e": email})
    engine.dispose()


@pytest.fixture()
def app(database_url):
    # The old desk and admin pages are a Superadmin-only fallback now (app/areas.py); the tests
    # open them to staff so the desk's rules keep being tested on them. tests/test_api.py checks the
    # real setting and the same rules through /api/v1.
    return create_app({"APP_ENV": "local", "DATABASE_URL": database_url, "TESTING": True,
                       "FALLBACK_OPEN_TO": "staff"})


@pytest.fixture()
def client(app):
    return app.test_client()


def csrf_from(client, path: str) -> str:
    html = client.get(path).get_data(as_text=True)
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


@pytest.fixture()
def post_form(client):
    """POST a form the way a browser would: load the page first for its CSRF token."""
    def _post(path: str, data: dict, **kwargs):
        return client.post(path, data={**data, "csrf_token": csrf_from(client, path)}, **kwargs)
    return _post


@pytest.fixture()
def sign_in(client, post_form):
    """Sign in as someone (signing out whoever was signed in first)."""
    def _sign_in(email: str, password: str = DEMO_PASSWORD):
        with client.session_transaction() as sess:
            sess.clear()
        return post_form("/sign-in", {"email": email, "password": password})
    return _sign_in
