"""Temporary, limited sign-in for instructor applicants (Recruiting, 12/11).

Sending a vendor or Associate Partner application makes an account, so the applicant can follow it. Until they're
validated, that account is an applicant account:

* it sees only its applications (the Vendor and Associate Partner tabs) and its password, nothing else of the
  dashboard; other account pages send it back to its application;
* it is temporary: once every application it has is closed (not eligible, declined, withdrawn, not moving forward),
  it can still sign in for CLOSED_ACCESS_DAYS to read the outcome, then sign-in ends with a message to contact us.

It becomes a full account when it is validated: an application is active (an active vendor instructor or Associate
Partner), or it holds any role beyond the basic one (student, from a paid seat; instructor or staff, from an admin).
Nothing is deleted or changed in the database: this is decided on every request from the account's roles and its
applications.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from flask import Flask, flash, g, redirect, request, url_for

from . import auth, db

CLOSED_ACCESS_DAYS = 30

# What an applicant account may open (besides public pages): its applications, its password, signing out, and
# (for an admin using "View as" on it) the way back to the admin's own account.
_ALLOWED = {"me.settings", "me.dashboard", "admin.view_as_stop"}
_BLOCKED_BLUEPRINTS = {"me", "teach", "console", "admin"}


def state(user) -> dict | None:
    """None for a full account; else {"open": any application still in progress, "closed_until": when sign-in
    ends (all closed), "endpoint": the application page to show}. Once per request."""
    if user is None:
        return None
    if hasattr(g, "_applicant_state"):
        return g._applicant_state
    g._applicant_state = None
    if any(r["code"] != "user" for r in user.roles):
        return None                                   # a student, instructor or staff account: full access
    row = db.fetch_one("""
        SELECT
          (SELECT count(*) FROM vendor_applications a JOIN vendor_application_statuses s ON s.code = a.status
            WHERE a.user_account_id = :u) AS vendor,
          (SELECT count(*) FROM vendor_applications a JOIN vendor_application_statuses s ON s.code = a.status
            WHERE a.user_account_id = :u AND s.stage = 'active') AS vendor_active,
          (SELECT count(*) FROM vendor_applications a JOIN vendor_application_statuses s ON s.code = a.status
            WHERE a.user_account_id = :u AND s.stage <> 'closed') AS vendor_open,
          (SELECT max(a.status_changed_at) FROM vendor_applications a
             JOIN vendor_application_statuses s ON s.code = a.status
            WHERE a.user_account_id = :u AND s.stage = 'closed') AS vendor_closed_at,
          (SELECT count(*) FROM associate_applications WHERE user_account_id = :u) AS partner,
          (SELECT count(*) FROM associate_applications WHERE user_account_id = :u AND status = 'active') AS partner_active,
          (SELECT count(*) FROM associate_applications
            WHERE user_account_id = :u AND status NOT IN ('not_approved', 'withdrawn')) AS partner_open,
          (SELECT max(status_changed_at) FROM associate_applications
            WHERE user_account_id = :u AND status IN ('not_approved', 'withdrawn')) AS partner_closed_at
    """, u=user.id)
    if not (row["vendor"] or row["partner"]) or row["vendor_active"] or row["partner_active"]:
        return None                                   # no application, or validated: a full account
    is_open = bool(row["vendor_open"] or row["partner_open"])
    closed_at = max((t for t in (row["vendor_closed_at"], row["partner_closed_at"]) if t), default=None)
    g._applicant_state = {
        "open": is_open,
        "closed_until": None if is_open or closed_at is None else closed_at + timedelta(days=CLOSED_ACCESS_DAYS),
        "endpoint": "vendors.my_application" if row["vendor"] else "associates.my_application",
    }
    return g._applicant_state


def limited(user) -> bool:
    return state(user) is not None


def init_app(app: Flask) -> None:
    @app.before_request
    def applicant_accounts_see_only_their_applications():
        endpoint = request.endpoint or ""
        if endpoint == "static" or endpoint.startswith("account."):
            return None
        user = auth.current_user()
        st = state(user)
        if st is None:
            return None
        if st["closed_until"] and datetime.now(timezone.utc) > st["closed_until"]:
            auth.sign_out()
            flash("Your application is closed, so this sign-in has ended. To apply again, contact Vendor "
                  "Relations at 434-200-8442 or vendorrelations@nationsbestcpr.com.", "error")
            return redirect(url_for("account.sign_in"))
        if endpoint in _ALLOWED:
            return None
        if endpoint.split(".", 1)[0] in _BLOCKED_BLUEPRINTS:
            flash("Your account opens fully once your application is approved. Until then, this is where "
                  "your application stands.", "ok")
            return redirect(url_for(st["endpoint"]))
        return None
