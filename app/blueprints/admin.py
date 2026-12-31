"""Superadmin area: user management (Overview, Users, Add a person, Roles & permissions, API keys),
plus the Integrations page (a fallback page; see areas.FALLBACK).

Open to staff accounts; each tab needs its own permission:
  * Users: 'user.manage' (grant and revoke roles, suspend and reactivate).
  * Roles & permissions: view with 'user.manage' or 'role.manage'; change with 'role.manage'.
  * Integrations: 'system.health_view'.
The admin role holds every permission. The database has the final say on
role grants (see trg_user_roles_guard and trg_keep_an_admin): the views catch
its refusals and explain them. Every change is written to audit_log in the
same transaction.
"""

from __future__ import annotations

import os

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from .. import areas, audit, auth, db, instructor_accounts, password_setup

bp = Blueprint("admin", __name__, url_prefix="/admin")


def _refusal_message(exc: DBAPIError) -> str | None:
    """Plain-English reason for a database refusal, or None if it's unexpected."""
    state = getattr(exc.orig, "sqlstate", None)
    detail = str(exc.orig)
    if state == "42501":
        if "granted automatically" in detail:
            return "Student and User are given automatically (a paid seat, a new account), not by hand."
        if "only an admin" in detail:
            return "Only a Superadmin can give or remove the Superadmin role."
        return "Your account isn't allowed to change roles."
    if state == "23001":
        return "At least one active Superadmin must remain. Make someone else a Superadmin first."
    if state == "23505":
        return "They already have that role."
    return None


def describe(entry: dict, role_names: dict[str, str], account_name: str | None = None) -> str:
    """One action-log row in plain English (noting "View as" when an admin acted as someone)."""
    text_ = _describe(entry, role_names, account_name)
    after = entry.get("after")
    if isinstance(after, dict) and after.get("viewing_as"):
        text_ += f" (while viewing as {after['viewing_as']})"
    if isinstance(after, dict) and after.get("for"):
        text_ += f" (in the Ops Hub, by {after['for']})"
    return text_


def _describe(entry: dict, role_names: dict[str, str], account_name: str | None = None) -> str:
    after, before = entry.get("after") or {}, entry.get("before") or {}
    who = f" for {account_name}" if account_name else ""
    action = entry["action"]
    if action == "user.role_grant":
        return f"Gave the {role_names.get(after.get('role'), after.get('role'))} role{who}"
    if action == "user.role_revoke":
        return f"Removed the {role_names.get(before.get('role'), before.get('role'))} role{who}"
    if action == "test_data.demo_load":
        return "Made the test site's demo sign-ins (one for each kind of user)"
    if action == "test_data.demo_remove":
        return f"Switched off the test site's demo sign-ins ({after.get('accounts', 0)} accounts)"
    if action == "test_data.practice_load":
        return f"Loaded practice students on the test site ({after.get('seats', 0)} seats in {after.get('classes', 0)} classes)"
    if action == "test_data.practice_remove":
        return f"Removed the practice students from the test site ({after.get('seats') or 0} seats)"
    if action == "user.password_link_sent":
        return f"Emailed a new link to choose a password{who}"
    if action == "user.password_set_by_link":
        return "Chose their password from the emailed link"
    if action == "user.suspend":
        return f"Suspended the account{who}"
    if action == "user.reactivate":
        return f"Reactivated the account{who}"
    if action == "settings.change":
        from ..filters import setting_label
        return f"Changed the business setting “{setting_label(after.get('key', ''))}” from {before.get('value')} to {after.get('value')}"
    if action == "role.permissions_change":
        name = role_names.get(after.get("role"), after.get("role"))
        return (f"Changed the {name} role's permissions: "
                f"{len(after.get('added', []))} added, {len(before.get('removed', []))} removed")
    if action == "integration.sync_now":
        return "Synced from Airtable" + (f" (record {after['record']})" if after.get("record") else "")
    if action == "integration.ghl_stages":
        return f"Loaded the GHL {after.get('pipeline', '')} pipeline stages"
    if action == "integration.retry":
        return "Retried an item that didn't sync"
    if action == "integration.issue_resolve":
        return "Marked a sync problem as fixed"
    if action == "city.booking_system":
        where = "here" if after.get("booking_system") == "engine" else "in Enrollware"
        return f"Switched {after.get('city', 'a city')} to book {where}"
    if action == "user.view_as_start":
        return f"Started viewing the app as this account{who}"
    if action == "user.view_as_stop":
        return f"Stopped viewing as this account{who}" + (" (timed out)" if after.get("reason") == "timed out" else "")
    if action == "user.create":
        return f"Added the account{who}" + (f" with the {role_names.get(after.get('role'), after.get('role'))} role"
                                             if after.get("role") else "")
    if action == "api_key.create":
        return f"Made the API key “{after.get('name', '')}” (nbc_{after.get('prefix', '')}…)"
    if action == "api_key.revoke":
        return f"Switched off the API key “{before.get('name', '')}” (nbc_{before.get('prefix', '')}…)"
    if action == "user.password_reset":
        return f"Reset the password{who}"
    return action.replace("_", " ").replace(".", ": ")


def _role_names() -> dict[str, str]:
    return {r["code"]: r["name"] for r in db.fetch_all("SELECT code, name FROM roles")}


# --- Overview: the Superadmin's user management ----------------------------------------

@bp.get("")
@auth.staff_required
def home():
    """Who has which role, the latest changes to people and keys, and the fallback pages."""
    user = auth.current_user()
    if not (user.is_admin or user.permissions & auth.USER_MANAGEMENT):
        return redirect(url_for("console.home"))
    by_role = db.fetch_all("""
        SELECT r.code, r.name, r.is_staff, r.is_self_service, r.grants_all, r.is_service,
               count(DISTINCT a.id) FILTER (WHERE a.status = 'active') AS people
          FROM roles r
          LEFT JOIN user_roles ur ON ur.role_code = r.code AND ur.revoked_at IS NULL
          LEFT JOIN user_accounts a ON a.id = ur.user_account_id
         WHERE NOT r.is_retired
         GROUP BY r.code ORDER BY r.sort_order
    """)
    stats = db.fetch_one("""
        SELECT (SELECT count(*) FROM user_accounts WHERE status = 'active') AS active,
               (SELECT count(*) FROM user_accounts WHERE status = 'suspended') AS suspended,
               (SELECT count(*) FROM user_accounts a WHERE a.status = 'active'
                   AND NOT EXISTS (SELECT 1 FROM user_identities i WHERE i.user_account_id = a.id)) AS not_signed_in,
               (SELECT count(*) FROM api_keys WHERE revoked_at IS NULL
                   AND (expires_at IS NULL OR expires_at > now())) AS live_keys
    """)
    recent = []
    if user.has_permission("user.manage") or user.has_permission("audit.view"):
        recent = db.fetch_all("""
            SELECT l.occurred_at, l.action, l.entity_type, l.entity_id, l.before, l.after,
                   a.display_name AS actor, t.display_name AS target
              FROM audit_log l
              LEFT JOIN user_accounts a ON a.id = l.user_account_id
              LEFT JOIN user_accounts t ON l.entity_type = 'user_account' AND t.id = l.entity_id
             WHERE l.action LIKE 'user.%' OR l.action LIKE 'role.%' OR l.action LIKE 'api_key.%'
             ORDER BY l.occurred_at DESC LIMIT 10
        """)
        names = _role_names()
        for r in recent:
            r["text"] = describe(r, names, r["target"])
    live = current_app.config["APP_ENV"] == "production"
    fallback = [(label, [(e, l) for e, l in items if not (live and e in areas.TEST_SITE_ONLY)])
                for label, items in areas.FALLBACK] if areas.fallback_open(user) else []
    with db.engine().connect() as conn:
        waiting_instructors = len(instructor_accounts.candidates(conn)) if user.has_permission("user.manage") else 0
    cutover = db.fetch_one("""
        SELECT (SELECT value FROM app_settings WHERE key = 'enrollware_retired') AS retired,
               (SELECT count(*) FROM metros WHERE is_active AND booking_system <> 'engine') AS on_enrollware
    """) if user.has_permission("system.cutover") else None
    from .. import oauth
    return render_template("admin/home.html", by_role=by_role, stats=stats, recent=recent, fallback=fallback,
                           sign_in_ways=[p["name"] for p in oauth.available()],
                           waiting_instructors=waiting_instructors, cutover=cutover, tabs=areas.tabs_for(user))


# --- Users ---------------------------------------------------------------------------

@bp.get("/users")
@auth.permission_required("user.manage")
def users():
    q = request.args.get("q", "").strip()
    role = request.args.get("role", "")
    status = request.args.get("status", "")
    rows = db.fetch_all("""
        SELECT a.id, a.email, a.display_name, a.status, a.deactivated_reason, a.last_sign_in_at, a.created_at,
               coalesce(string_agg(r.name, ', ' ORDER BY r.sort_order) FILTER (WHERE r.code IS NOT NULL), '') AS roles,
               coalesce(bool_or(r.grants_all), false) AS is_admin,
               coalesce(bool_or(r.is_service), false) AS is_service
          FROM user_accounts a
          LEFT JOIN user_roles ur ON ur.user_account_id = a.id AND ur.revoked_at IS NULL
          LEFT JOIN roles r ON r.code = ur.role_code
         WHERE (:q = '' OR a.email ILIKE '%' || :q || '%' OR a.display_name ILIKE '%' || :q || '%')
           AND (:status = '' OR a.status = :status)
           AND (:role = '' OR EXISTS (SELECT 1 FROM user_roles x WHERE x.user_account_id = a.id
                                        AND x.role_code = :role AND x.revoked_at IS NULL))
         GROUP BY a.id
         ORDER BY a.display_name
         LIMIT 201
    """, q=q, role=role, status=status)
    roles = db.fetch_all("SELECT code, name FROM roles WHERE NOT is_retired AND NOT is_service ORDER BY sort_order")
    me = auth.current_user()
    for u in rows:     # same rules as start_view_as (which checks them again); nobody signs in as the hub's account
        u["can_view_as"] = ("user.impersonate" in me.permissions and u["id"] != me.id
                            and u["status"] == "active" and not u["is_admin"] and not u["is_service"])
    return render_template("admin/users.html", rows=rows[:200], more=len(rows) > 200, q=q, role=role,
                           status=status, roles=roles, back=request.full_path.rstrip("?"), tabs=areas.tabs_for(me))


@bp.route("/users/new", methods=["GET", "POST"])
@auth.permission_required("user.manage")
def users_new():
    """Add a staff member or instructor: the account, and the role it needs. They sign in with Microsoft or
    Google using this email (nothing to send: the email is the invitation)."""
    roles = db.fetch_all("SELECT code, name, description, is_scopable, grants_all FROM roles "
                         "WHERE NOT is_self_service AND NOT is_retired ORDER BY sort_order")
    cities = db.fetch_all("SELECT id, name, state_code FROM metros WHERE is_active ORDER BY name")
    form = {k: request.form.get(k, "").strip() for k in ("first_name", "last_name", "email", "role_code", "city_id")}
    error = None
    if request.method == "POST":
        role = next((r for r in roles if r["code"] == form["role_code"]), None)
        email = form["email"].lower()
        existing = db.fetch_value("SELECT id FROM user_accounts WHERE email = :e", e=email)
        if not (form["first_name"] and form["last_name"]):
            error = "Enter their first and last name."
        elif not auth.EMAIL_RE.match(email):
            error = "Enter an email address like name@nationsbestcpr.com."
        elif existing:
            flash("That email already has an account: give the role here.", "error")
            return redirect(url_for("admin.users_detail", uid=existing))
        elif role is None:
            error = "Choose the role they need."
        elif form["city_id"] and not role["is_scopable"]:
            error = f"{role['name']} can't be limited to one city."
        else:
            try:
                with db.transaction() as conn:
                    uid = conn.execute(text("""
                        INSERT INTO user_accounts (email, display_name, status) VALUES (:e, :n, 'active') RETURNING id
                    """), {"e": email, "n": f"{form['first_name']} {form['last_name']}"}).scalar_one()
                    conn.execute(text("""
                        INSERT INTO user_roles (user_account_id, role_code, scope_metro_id, granted_by_user_id)
                        VALUES (:u, :r, :c, :by)
                    """), {"u": uid, "r": role["code"], "c": form["city_id"] or None, "by": auth.current_user().id})
                    audit.record(conn, "user.create", "user_account", uid,
                                 after={"email": email, "role": role["code"], "city_id": form["city_id"] or None})
                    if role["code"] == "instructor":
                        instructor_accounts.link(conn, uid)
                        password_setup.queue(conn, uid)
            except DBAPIError as exc:
                message = _refusal_message(exc)
                if message is None:
                    raise
                error = message
            else:
                flash(f"Added {form['first_name']} {form['last_name']} as {role['name']}. They sign in with "
                      f"Microsoft or Google using {email}.", "ok")
                return redirect(url_for("admin.users_detail", uid=uid))
    return render_template("admin/user_new.html", roles=roles, cities=cities, form=form, error=error,
                           tabs=areas.tabs_for(auth.current_user())), (400 if error else 200)


def _load_account(uid: int) -> dict:
    account = db.fetch_one("""
        SELECT id, email, display_name, status, signup_intent, created_at, last_sign_in_at
          FROM user_accounts WHERE id = :id
    """, id=uid)
    if not account:
        abort(404)
    return account


@bp.post("/users/<int:uid>/delete")
@auth.permission_required("user.manage")
def users_delete(uid: int):
    """Test site only: delete the account and everything tied to it, so the email can sign up again."""
    from .. import test_accounts
    if not test_accounts.allowed():
        abort(404)
    acct = db.fetch_one("SELECT email FROM user_accounts WHERE id = :u", u=uid)
    if not acct:
        abort(404)
    if (request.form.get("confirm_email") or "").strip().lower() != (acct["email"] or "").lower():
        flash("Type the account's email exactly to confirm. Nothing was deleted.", "error")
        return redirect(url_for("admin.users_detail", uid=uid) + "#delete-title")
    try:
        done = test_accounts.delete_account(uid)
    except test_accounts.DeleteError as exc:
        flash(str(exc), "error")
        return redirect(url_for("admin.users_detail", uid=uid) + "#delete-title")
    seats = done["counts"].get("registrations", 0)
    flash(f"Deleted {done['email']}: {seats} seat{'s' if seats != 1 else ''} and everything else tied to it. "
          "The email can sign up again.", "ok")
    return redirect(url_for("admin.users"))


@bp.get("/users/<int:uid>")
@auth.permission_required("user.manage")
def users_detail(uid: int):
    account = _load_account(uid)
    grants = db.fetch_all("""
        SELECT ur.id, ur.role_code, r.name, r.is_self_service, r.grants_all, r.is_service, ur.granted_at,
               m.name AS city, g.display_name AS granted_by
          FROM user_roles ur
          JOIN roles r ON r.code = ur.role_code
          LEFT JOIN metros m ON m.id = ur.scope_metro_id
          LEFT JOIN user_accounts g ON g.id = ur.granted_by_user_id
         WHERE ur.user_account_id = :id AND ur.revoked_at IS NULL
         ORDER BY r.sort_order
    """, id=uid)
    held = {g["role_code"] for g in grants}
    grantable = [r for r in db.fetch_all("""
        SELECT code, name, description, is_scopable, grants_all FROM roles
         WHERE NOT is_self_service AND NOT is_retired ORDER BY sort_order
    """) if r["code"] not in held or r["is_scopable"]]
    cities = db.fetch_all("SELECT id, name, state_code FROM metros WHERE is_active ORDER BY name")
    history = db.fetch_all("""
        SELECT l.occurred_at, l.action, l.after, l.before, a.display_name AS actor
          FROM audit_log l LEFT JOIN user_accounts a ON a.id = l.user_account_id
         WHERE l.entity_type = 'user_account' AND l.entity_id = :id
         ORDER BY l.occurred_at DESC LIMIT 20
    """, id=uid)
    names = _role_names()
    for h in history:
        h["text"] = describe(h, names)
    removed = db.fetch_all("""
        SELECT r.name, m.name AS city, ur.revoked_at, b.display_name AS revoked_by
          FROM user_roles ur
          JOIN roles r ON r.code = ur.role_code
          LEFT JOIN metros m ON m.id = ur.scope_metro_id
          LEFT JOIN user_accounts b ON b.id = ur.revoked_by_user_id
         WHERE ur.user_account_id = :id AND ur.revoked_at IS NOT NULL
         ORDER BY ur.revoked_at DESC LIMIT 10
    """, id=uid)
    me = auth.current_user()
    can_view_as = ("user.impersonate" in me.permissions and uid != me.id and account["status"] == "active"
                   and not any(g["grants_all"] for g in grants))
    instructor = db.fetch_one("""
        SELECT i.id, i.full_name, i.status, i.removal_status, i.user_account_id, cs.cert_status,
               (SELECT count(*) FROM assignments a JOIN sessions s ON s.id = a.session_id
                 WHERE a.instructor_id = i.id AND a.status = 'assigned' AND s.starts_at > now()) AS upcoming
          FROM instructors i LEFT JOIN instructor_cert_status cs ON cs.instructor_id = i.id
         WHERE (i.user_account_id = :id OR (i.user_account_id IS NULL AND i.email = :e))
           AND i.source_deleted_at IS NULL
         ORDER BY (i.user_account_id IS NULL) LIMIT 1
    """, id=uid, e=account["email"])
    from .. import test_accounts
    return render_template("admin/user_detail.html", account=account, grants=grants, grantable=grantable,
                           can_delete=test_accounts.allowed() and not any(g.get("grants_all") or g.get("is_service")
                                                                          for g in grants),
                           cities=cities, history=history, removed=removed, is_self=uid == me.id,
                           can_view_as=can_view_as, instructor=instructor, is_instructor="instructor" in held,
                           password_links=password_setup.enabled(), tabs=areas.tabs_for(me))


# --- Instructor accounts ----------------------------------------------------------------------

@bp.get("/instructor-accounts")
@auth.permission_required("user.manage")
def instructor_accounts_page():
    """Who can use the instructor portal: Airtable's instructors, which of them have an account with the
    instructor role, and accounts waiting for it (signed up as instructors, or matching an instructor by email)."""
    with db.engine().connect() as conn:
        waiting = instructor_accounts.candidates(conn)
    counts = db.fetch_one("""
        SELECT count(*) FILTER (WHERE airtable_record_id IS NOT NULL AND source_deleted_at IS NULL) AS in_airtable,
               count(*) FILTER (WHERE user_account_id IS NOT NULL AND source_deleted_at IS NULL) AS with_portal,
               count(*) FILTER (WHERE airtable_record_id IS NOT NULL AND source_deleted_at IS NULL AND email IS NULL)
                 AS no_email,
               count(*) FILTER (WHERE status = 'inactive' AND source_deleted_at IS NULL) AS inactive
          FROM instructors
    """)
    q = request.args.get("q", "").strip()
    rows = db.fetch_all("""
        SELECT i.id, i.full_name, i.first_name, i.last_name, i.email, i.status, i.removal_status, i.page_type,
               a.id AS account_id, a.last_sign_in_at, cs.cert_status,
               (SELECT count(*) FROM assignments x JOIN sessions s ON s.id = x.session_id
                 WHERE x.instructor_id = i.id AND x.status = 'assigned' AND s.starts_at > now()) AS upcoming,
               (SELECT string_agg(m.metro_label, ', ' ORDER BY m.metro_label) FROM instructor_metros m
                 WHERE m.instructor_id = i.id) AS areas
          FROM instructors i
          LEFT JOIN user_accounts a ON a.id = i.user_account_id
          LEFT JOIN instructor_cert_status cs ON cs.instructor_id = i.id
         WHERE i.source_deleted_at IS NULL
           AND (:q = '' OR coalesce(i.full_name, i.first_name || ' ' || i.last_name) ILIKE '%' || :q || '%'
                OR i.email ILIKE '%' || :q || '%')
         ORDER BY (a.id IS NULL), coalesce(i.full_name, i.first_name || ' ' || i.last_name)
         LIMIT 200
    """, q=q)
    return render_template("admin/instructor_accounts.html", waiting=waiting, counts=counts, rows=rows, q=q,
                           tabs=areas.tabs_for(auth.current_user()))


@bp.post("/instructor-accounts/grant")
@auth.permission_required("user.manage")
def instructor_accounts_grant():
    """Give the instructor role to accounts waiting for it: one (uid), or every one that matches an instructor
    in Airtable who isn't removed (all=1)."""
    me = auth.current_user()
    with db.engine().connect() as conn:
        waiting = instructor_accounts.candidates(conn)
    if request.form.get("all") == "1":
        chosen = [w for w in waiting if w["instructor_id"] and w["instructor_status"] != "inactive"]
    else:
        uid = request.form.get("uid", type=int)
        chosen = [w for w in waiting if w["id"] == uid]
        if not chosen:
            flash("That account isn't waiting for the instructor role any more.", "error")
            return redirect(url_for("admin.instructor_accounts_page"))
    given = linked = 0
    with db.transaction() as conn:
        for w in chosen:
            gid = conn.execute(text("""
                INSERT INTO user_roles (user_account_id, role_code, granted_by_user_id)
                VALUES (:u, 'instructor', :by) RETURNING id
            """), {"u": w["id"], "by": me.id}).scalar_one()
            audit.record(conn, "user.role_grant", "user_account", w["id"],
                         after={"role": "instructor", "city_id": None, "grant_id": gid})
            linked += instructor_accounts.link(conn, w["id"])
            password_setup.queue(conn, w["id"])
            given += 1
    if given:
        flash(f"Gave the instructor role to {given} account(s); {linked} linked to their Airtable record, so their "
              "classes show in the portal.", "ok")
    else:
        flash("Nobody to give the role to.", "error")
    return redirect(url_for("admin.instructor_accounts_page"))



@bp.post("/users/<int:uid>/roles")
@auth.permission_required("user.manage")
def users_grant(uid: int):
    account = _load_account(uid)
    role = db.fetch_one("SELECT code, name, is_scopable FROM roles WHERE code = :c AND NOT is_retired",
                        c=request.form.get("role_code", ""))
    city_id = request.form.get("city_id") or None
    if not role:
        flash("Choose a role to give.", "error")
        return redirect(url_for("admin.users_detail", uid=uid))
    if city_id and not role["is_scopable"]:
        flash(f"{role['name']} can't be limited to one city.", "error")
        return redirect(url_for("admin.users_detail", uid=uid))
    try:
        with db.transaction() as conn:
            # One role per person: the database replaces any other role they hold (recorded here as well).
            replaced = conn.execute(text("""
                SELECT r.code, r.name FROM user_roles ur JOIN roles r ON r.code = ur.role_code
                 WHERE ur.user_account_id = :uid AND ur.revoked_at IS NULL AND ur.role_code <> :role
            """), {"uid": uid, "role": role["code"]}).mappings().all()
            gid = conn.execute(text("""
                INSERT INTO user_roles (user_account_id, role_code, scope_metro_id, granted_by_user_id)
                VALUES (:uid, :role, :city, :by) RETURNING id
            """), {"uid": uid, "role": role["code"], "city": city_id, "by": auth.current_user().id}).scalar_one()
            audit.record(conn, "user.role_grant", "user_account", uid,
                         before={"roles": [r["code"] for r in replaced]} if replaced else None,
                         after={"role": role["code"], "city_id": city_id, "grant_id": gid})
            linked = instructor_accounts.link(conn, uid) if role["code"] == "instructor" else 0
            emailed = password_setup.queue(conn, uid) if role["code"] == "instructor" else False
    except DBAPIError as exc:
        message = _refusal_message(exc)
        if message is None:
            raise
        flash(message, "error")
        return redirect(url_for("admin.users_detail", uid=uid))
    flash(f"{account['display_name']} now has the {role['name']} role."
          + (f" It replaces {', '.join(r['name'] for r in replaced)} (one role per person)." if replaced else "") + (
        " Their instructor record from Airtable is linked, so the portal shows their classes." if linked else
        " No instructor record in Airtable has this email yet; it links on the next sync once one does."
        if role["code"] == "instructor" else "")
        + (" GHL emails them a link to choose their password." if emailed else ""), "ok")
    return redirect(url_for("admin.users_detail", uid=uid))


@bp.post("/users/<int:uid>/password-link")
@auth.permission_required("user.manage")
def users_password_link(uid: int):
    """Send an instructor a fresh "choose your password" link (live site only)."""
    account = _load_account(uid)
    if password_setup.resend(uid):
        flash(f"GHL emails {account['display_name']} a new link to choose their password (the old one stops working).",
              "ok")
    else:
        flash("Password links are off on the test site: test instructors use the test password.", "error")
    return redirect(url_for("admin.users_detail", uid=uid))


@bp.post("/users/<int:uid>/roles/<int:grant_id>/revoke")
@auth.permission_required("user.manage")
def users_revoke(uid: int, grant_id: int):
    account = _load_account(uid)
    try:
        with db.transaction() as conn:
            row = conn.execute(text("""
                UPDATE user_roles SET revoked_at = now(), revoked_by_user_id = :by
                 WHERE id = :gid AND user_account_id = :uid AND revoked_at IS NULL
                RETURNING role_code, scope_metro_id
            """), {"gid": grant_id, "uid": uid, "by": auth.current_user().id}).mappings().first()
            if row is None:
                abort(404)
            audit.record(conn, "user.role_revoke", "user_account", uid,
                         before={"role": row["role_code"], "city_id": row["scope_metro_id"], "grant_id": grant_id})
    except DBAPIError as exc:
        message = _refusal_message(exc)
        if message is None:
            raise
        flash(message, "error")
        return redirect(url_for("admin.users_detail", uid=uid))
    name = db.fetch_value("SELECT name FROM roles WHERE code = :c", c=row["role_code"])
    flash(f"Removed the {name} role from {account['display_name']}.", "ok")
    return redirect(url_for("admin.users_detail", uid=uid))


@bp.post("/users/<int:uid>/view-as")
@auth.permission_required("user.impersonate")
def view_as(uid: int):
    """Use the app as this account does, with its access (logged as the admin; ends after an hour)."""
    try:
        with db.transaction() as conn:
            audit.record(conn, "user.view_as_start", "user_account", uid)
            target = auth.start_view_as(uid, back=request.form.get("back"))   # raises before the commit if not allowed
    except auth.ViewAsError as exc:
        flash(str(exc), "error")
        back = request.form.get("back")
        return redirect(back if auth.is_safe_next(back) else url_for("admin.users_detail", uid=uid))
    flash(f"You're viewing as {target['display_name']}, with their access. Anything you do is logged as you.", "ok")
    return redirect(url_for("me.dashboard"))


@bp.post("/view-as/stop")
def view_as_stop():
    """Back to your own account."""
    if not auth.viewing_as():
        return redirect(url_for("me.dashboard"))
    viewed, back = auth.stop_view_as()
    if auth.current_user():
        with db.transaction() as conn:
            audit.record(conn, "user.view_as_stop", "user_account", viewed)
        return redirect(back or (url_for("admin.users_detail", uid=viewed) if viewed else url_for("me.dashboard")))
    return redirect(url_for("public.home"))


@bp.post("/users/<int:uid>/status")
@auth.permission_required("user.manage")
def users_status(uid: int):
    account = _load_account(uid)
    new = {"suspend": "suspended", "reactivate": "active"}.get(request.form.get("action", ""))
    if new is None:
        abort(400)
    if uid == auth.current_user().id:
        flash("You can't switch off your own account.", "error")
        return redirect(url_for("admin.users_detail", uid=uid))
    try:
        with db.transaction() as conn:
            conn.execute(text("UPDATE user_accounts SET status = :s WHERE id = :id"), {"s": new, "id": uid})
            audit.record(conn, "user.suspend" if new == "suspended" else "user.reactivate", "user_account", uid,
                         before={"status": account["status"]}, after={"status": new})
    except DBAPIError as exc:
        message = _refusal_message(exc)
        if message is None:
            raise
        flash(message, "error")
        return redirect(url_for("admin.users_detail", uid=uid))
    flash(f"{account['display_name']} is {'suspended: they can no longer sign in' if new == 'suspended' else 'active again'}.", "ok")
    return redirect(url_for("admin.users_detail", uid=uid))


# --- Roles & permissions ---------------------------------------------------------------

@bp.get("/roles")
@auth.any_permission_required("user.manage", "role.manage")
def roles():
    rows = db.fetch_all("""
        SELECT r.code, r.name, r.description, r.is_staff, r.is_self_service, r.grants_all,
               (SELECT count(*) FROM user_roles ur JOIN user_accounts a ON a.id = ur.user_account_id
                 WHERE ur.role_code = r.code AND ur.revoked_at IS NULL AND a.status = 'active') AS holders,
               CASE WHEN r.grants_all THEN (SELECT count(*) FROM permissions)
                    ELSE (SELECT count(*) FROM role_permissions rp WHERE rp.role_code = r.code) END AS perms
          FROM roles r WHERE NOT r.is_retired ORDER BY r.sort_order
    """)
    return render_template("admin/roles.html", rows=rows, tabs=areas.tabs_for(auth.current_user()))


@bp.route("/roles/<code>", methods=["GET", "POST"])
@auth.any_permission_required("user.manage", "role.manage")
def roles_detail(code: str):
    user = auth.current_user()
    role = db.fetch_one("SELECT * FROM roles WHERE code = :c", c=code)
    if not role or role["is_retired"]:          # retired 12/17: nobody holds them and they grant nothing
        abort(404)
    perms = db.fetch_all("""
        SELECT p.code, p.area, p.description, p.own_records_only,
               EXISTS (SELECT 1 FROM role_permissions rp WHERE rp.role_code = :c AND rp.permission_code = p.code) AS granted
          FROM permissions p ORDER BY p.area, p.code
    """, c=code)
    can_edit = user.has_permission("role.manage") and not role["grants_all"]

    if request.method == "POST":
        if not can_edit:
            abort(403)
        valid = {p["code"] for p in perms}
        wanted = set(request.form.getlist("permissions"))
        if not wanted <= valid:
            abort(400)
        current = {p["code"] for p in perms if p["granted"]}
        added, removed = sorted(wanted - current), sorted(current - wanted)
        if added or removed:
            with db.transaction() as conn:
                if removed:
                    conn.execute(text("DELETE FROM role_permissions WHERE role_code = :c AND permission_code = ANY(:p)"),
                                 {"c": code, "p": removed})
                for p in added:
                    conn.execute(text("INSERT INTO role_permissions (role_code, permission_code) VALUES (:c, :p)"),
                                 {"c": code, "p": p})
                audit.record(conn, "role.permissions_change", "role", None,
                             before={"role": code, "removed": removed}, after={"role": code, "added": added})
            flash(f"Saved {role['name']}: {len(added)} added, {len(removed)} removed. "
                  "It applies to everyone with this role from their next page.", "ok")
        else:
            flash("No changes to save.", "ok")
        return redirect(url_for("admin.roles_detail", code=code))

    holders = db.fetch_all("""
        SELECT a.id, a.display_name, a.email, m.name AS city
          FROM user_roles ur JOIN user_accounts a ON a.id = ur.user_account_id
          LEFT JOIN metros m ON m.id = ur.scope_metro_id
         WHERE ur.role_code = :c AND ur.revoked_at IS NULL AND a.status = 'active'
         ORDER BY a.display_name LIMIT 26
    """, c=code)
    by_area: dict[str, list[dict]] = {}
    for p in perms:
        by_area.setdefault(p["area"], []).append(p)
    return render_template("admin/role_detail.html", role=role, by_area=by_area, can_edit=can_edit,
                           holders=holders[:25], more_holders=len(holders) > 25, tabs=areas.tabs_for(user))


# --- Integrations --------------------------------------------------------------------

# What each connection needs and where its activity shows up. Secret values are
# never read here, only whether each named secret is set.
INTEGRATIONS = [
    {"key": "airtable", "name": "Airtable",
     "what": "Courses, locations and the class schedule come in from the NBC Master Base every few minutes. "
             "A class goes on sale when its Status includes Enrollware.",
     "secrets": ["AIRTABLE_TOKEN", "AIRTABLE_BASE_ID"],
     "runs": ["airtable_sync"], "issue_source": "airtable", "outbox": [], "webhook": None, "oauth": None},
    {"key": "stripe", "name": "Stripe",
     "what": "Customers pay on Stripe's checkout page; payments confirm seats, unpaid holds expire, "
             "late payments with no seat left are refunded.",
     "secrets": ["STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET"],
     "runs": [], "issue_source": "stripe", "outbox": ["stripe"], "webhook": "stripe", "oauth": None},
    {"key": "ghl", "name": "GHL",
     "what": "Each paid seat becomes one contact and one opportunity in the Community Class pipeline, "
             "stage Pending.",
     "secrets": ["GHL_API_TOKEN", "GHL_LOCATION_ID"],
     "runs": [], "issue_source": "ghl", "outbox": ["ghl"], "webhook": None, "oauth": None},
    {"key": "google", "name": "Google sign-in",
     "what": "“Continue with Google” on the sign-in and create-account pages. Anyone can use it; it gives no "
             "role by itself.",
     "secrets": ["GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"],
     "runs": [], "issue_source": None, "outbox": [], "webhook": None, "oauth": None, "sign_in": True},
    {"key": "microsoft", "name": "Microsoft sign-in",
     "what": "“Continue with Microsoft” for work, school and personal Microsoft accounts (staff and customers). "
             "ENTRA_TENANT_ID is optional: NBC's own tenant, whose emails are trusted as they are.",
     "secrets": ["ENTRA_CLIENT_ID", "ENTRA_CLIENT_SECRET"], "optional": ["ENTRA_TENANT_ID"],
     "runs": [], "issue_source": None, "outbox": [], "webhook": None, "oauth": None, "sign_in": True},
]


def _integration_status(spec: dict) -> dict:
    missing = [name for name in spec["secrets"] if not os.environ.get(name)]
    last_run = db.fetch_one("""
        SELECT kind, status, error, started_at, finished_at FROM integration_runs
         WHERE kind = ANY(:k) ORDER BY started_at DESC LIMIT 1
    """, k=spec["runs"]) if spec["runs"] else None
    problems = db.fetch_one("""
        SELECT count(*) AS open, count(*) FILTER (WHERE severity = 'error') AS errors
          FROM integration_issues WHERE source = :s AND resolved_at IS NULL
    """, s=spec["issue_source"]) if spec["issue_source"] else {"open": 0, "errors": 0}
    unsynced = db.fetch_value("SELECT count(*) FROM unsynced_items WHERE target = ANY(:t)",
                              t=spec["outbox"]) if spec["outbox"] else 0
    last_webhook = db.fetch_value("SELECT max(received_at) FROM webhook_events WHERE provider = :p",
                                  p=spec["webhook"]) if spec["webhook"] else None
    connection = db.fetch_one("""
        SELECT account_ref, installed_at, refreshed_at, access_expires_at FROM oauth_connections
         WHERE provider = :p AND revoked_at IS NULL ORDER BY installed_at DESC LIMIT 1
    """, p=spec["oauth"]) if spec["oauth"] else None

    extra = _integration_details(spec["key"])
    jobs_done = db.fetch_value("""SELECT count(*) FROM outbox_jobs WHERE target = ANY(:t) AND status = 'succeeded'""",
                               t=spec["outbox"]) if spec["outbox"] else 0
    if missing:
        state, label = "off", "Not set up"
    elif extra.get("problem"):
        state, label = "bad", "Needs attention"
    elif problems["errors"] or unsynced or (last_run and last_run["status"] == "failed"):
        state, label = "bad", "Needs attention"
    elif spec.get("sign_in"):
        state, label = "ok", "On"
    elif spec["oauth"] and not connection:
        state, label = "wait", "Waiting for the app to be installed"
    elif not (last_run or last_webhook or connection or jobs_done) and (spec["runs"] or spec["webhook"] or spec["outbox"]):
        state, label = "wait", "Set up, no activity yet"
    else:
        state, label = "ok", "Working"
    return {**spec, "missing": missing, "last_run": last_run, "problems": problems, "unsynced": unsynced,
            "last_webhook": last_webhook, "connection": connection, "state": state, "label": label,
            "jobs_done": jobs_done, **extra}


def _integration_details(key: str) -> dict:
    """What each card shows beyond the shared fields."""
    from ..integrations import ghl, stripe_api, worker
    if key == "airtable":
        from ..integrations import airtable, runs
        counts = db.fetch_one("""
            SELECT count(*) FILTER (WHERE s.status = 'scheduled' AND s.is_published) AS on_sale,
                   count(*) FILTER (WHERE s.status = 'scheduled' AND NOT s.is_published) AS off_sale,
                   count(*) FILTER (WHERE s.status = 'cancelled') AS cancelled,
                   count(DISTINCT s.metro_id) AS cities
              FROM sessions s
             WHERE s.starts_at > now()
               AND EXISTS (SELECT 1 FROM session_airtable_records r WHERE r.session_id = s.id)
        """)
        busy = runs.running("airtable_sync")
        return {"every": worker.sync_minutes(), "base": airtable.masked_base_id() if airtable.base_id() else None,
                "classes": counts, "now_running": busy[0] if busy else None}
    if key == "stripe":
        if not stripe_api.secret_key():
            from ..integrations import checkout
            return {"mode": "Test bookings, no payment"} if checkout.test_checkout() else {}
        problem = stripe_api.check_key_for_environment()
        return {"mode": "Live" if stripe_api.is_live_key() else "Test", "problem": problem,
                "webhook_url": url_for("webhooks.stripe", _external=True)}
    if key in ("google", "microsoft"):
        used = db.fetch_one("""SELECT count(*) AS accounts, max(last_used_at) AS last_used
                                 FROM user_identities WHERE provider = :p""", p=key)
        return {"redirect_url": url_for("account.oauth_callback", provider=key, _external=True),
                "sign_ins": used}
    if key == "ghl":
        return {"pipeline": ghl.pipeline_name(),
                "stages": db.fetch_all("SELECT internal_state, stage_name FROM ghl_stage_map ORDER BY internal_state")}
    return {}


@bp.get("/integrations/progress")
@auth.permission_required("system.health_view")
def integrations_progress():
    """What background jobs are doing right now (polled by the Integrations page)."""
    from flask import jsonify
    from ..integrations import runs
    runs.reap_stale("airtable_sync")
    return jsonify(running=[{"id": r["id"], "kind": r["kind"], "step": r["step"], "done": r["done"],
                             "total": r["total"], "seconds": r["seconds"]} for r in runs.running()])


@bp.post("/integrations/reader")
@auth.permission_required("system.issue_resolve")
def integrations_reader():
    """Open every table to the Ops Hub's read-only login now (the same step as each start), and say what happened."""
    from .. import db_reader
    try:
        r = db_reader.ensure()
    except db_reader.ReaderError as exc:
        flash(str(exc), "error")
        return redirect(url_for("admin.integrations") + "#reader-title")
    except Exception as exc:                                       # noqa: BLE001 - say what the database refused
        flash("The database refused: " + str(getattr(exc, "orig", exc)).splitlines()[0][:300], "error")
        return redirect(url_for("admin.integrations") + "#reader-title")
    if not r["done"]:
        flash(f"Nothing was opened: {r['reason']}. Add it to the published app's Secrets, then republish.", "error")
    elif r.get("failed"):
        flash("Opened every table except: " + "; ".join(f"{t} ({why})" for t, why in sorted(r["failed"].items())),
              "error")
    else:
        flash(f"The Ops Hub's login now reads every table ({r['tables']} in full, "
              f"{len(r['some_columns'])} without their secret columns).", "ok")
    if r.get("role_notes"):
        flash("Login limits not set: " + "; ".join(f"{k} ({v})" for k, v in sorted(r["role_notes"].items())), "error")
    with db.transaction() as conn:
        audit.record(conn, "system.reader_grants", "system", None, after={"failed": sorted(r.get("failed", {}))})
    return redirect(url_for("admin.integrations") + "#reader-title")


@bp.get("/integrations")
@auth.permission_required("system.health_view")
def integrations():
    from ..integrations import runs
    runs.reap_stale("airtable_sync")            # a sync cut off by a restart stops showing "Running"
    cards = [_integration_status(s) for s in INTEGRATIONS]
    issues = db.fetch_all("""
        SELECT id, source, severity, code, message, occurrences, last_seen_at
          FROM integration_issues WHERE resolved_at IS NULL
         ORDER BY CASE severity WHEN 'error' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END, last_seen_at DESC
         LIMIT 50
    """)
    runs = db.fetch_all("""
        SELECT kind, trigger, status, error, stats, started_at, finished_at
          FROM integration_runs ORDER BY started_at DESC LIMIT 10
    """)
    unsynced = db.fetch_all("""
        SELECT u.outbox_job_id, u.target, u.operation, u.entity_type, u.entity_id, u.status, u.attempts,
               u.last_error, u.created_at, u.run_after,
               CASE WHEN u.entity_type = 'registration' THEN
                 (SELECT r.attendee_first_name || ' ' || r.attendee_last_name FROM registrations r WHERE r.id = u.entity_id)
               END AS who
          FROM unsynced_items u ORDER BY u.created_at DESC LIMIT 50
    """)
    set_secrets = {n for c in INTEGRATIONS for n in c.get("optional", []) if os.environ.get(n)}
    from .public import embed_sites
    from ..waitlist import base_url
    search = {"url": f"{base_url()}/classes/embed", "sites": embed_sites()}
    from .. import instructor_writeback
    portal = {"community_url": db.fetch_value("SELECT value #>> '{}' FROM app_settings WHERE key = 'community_url'") or "",
              "writeback": instructor_writeback.enabled()}
    from .. import db_reader
    try:
        reader = db_reader.status()
    except Exception as exc:                                       # noqa: BLE001 - shown on the page
        reader = {"exists": False, "error": str(exc)[:200]}
    return render_template("admin/integrations.html", cards=cards, issues=issues, runs=runs, unsynced=unsynced,
                           set_secrets=set_secrets, search=search, portal=portal, reader=reader,
                           tabs=areas.tabs_for(auth.current_user()))


# --- Test data (test site only) -------------------------------------------------------------

@bp.get("/test-data")
@auth.permission_required("system.health_view")
def test_data():
    from .. import demo, practice, testdata
    from .. import double_booking_practice, waitlist_practice
    return render_template("admin/test_data.html", refused=testdata.refused(), classes=testdata.classes(),
                           double_booking=double_booking_practice.summary() if not testdata.refused() else None,
                           waitlist_set=waitlist_practice.summary() if not testdata.refused() else None,
                           practice=practice.summary(), practice_domain=practice.DOMAIN,
                           demo_sign_ins=demo.sign_ins() if not testdata.refused() else [],
                           kinds=testdata.KINDS, instructors=testdata.instructor_accounts(),
                           domain=testdata.INSTRUCTOR_DOMAIN, password_set=bool(testdata.instructor_password()),
                           password_secret=testdata.PASSWORD_SECRET, logins_on=testdata.instructor_logins_on(),
                           logins_switch=testdata.LOGINS_SWITCH,
                           can_manage_users=auth.current_user().has_permission("user.manage"),
                           team_missing=testdata.team_without_password() if not testdata.refused() else [],
                           team_secret=testdata.TEAM_PASSWORD_SECRET,
                           testers=_testers() if not testdata.refused() else [],
                           tester_instructors=_tester_instructors() if not testdata.refused() else [],
                           **_airtable_practice())


def _airtable_practice() -> dict:
    from .. import airtable_practice, testdata
    if testdata.refused():
        return {"at_classes": [], "at_sites": {}, "at_changes": []}
    rows = airtable_practice.classes()
    return {"at_classes": rows, "at_sites": airtable_practice.sites_by_city(rows),
            "at_changes": airtable_practice.changes()}


def _testers() -> list[dict]:
    from .. import team_testing
    return team_testing.summary()


def _tester_instructors() -> list[tuple[str, str]]:
    from .. import team_testing
    return team_testing.instructor_picks()


@bp.post("/test-data")
@auth.permission_required("system.health_view")
def test_data_post():
    from .. import testdata
    user = auth.current_user()
    do = request.form.get("do")
    try:
        if do in ("demo", "demo_remove", "demo_bids"):
            from .. import demo
            if do != "demo_bids" and not user.has_permission("user.manage"):    # demo staff accounts carry roles
                abort(403)
            if do == "demo_remove":
                flash(f"Switched off {demo.remove(user.id)['accounts']} demo sign-ins.", "ok")
            elif do == "demo_bids":
                r = testdata.seed_bids()
                flash(f"{r['requests']} requests on {r['offers']} more open classes ({r['already']} already had some): "
                      f"{r['chosen']} chosen, {r['helpers']} helper classes won, {r['withdrawn']} withdrawn.", "ok")
            else:
                r = demo.load(user.id)
                flash("Demo sign-ins are ready" + (" (sign in with the test password)." if r["password"]
                                                   else "; no test password is set, so open them with View as."), "ok")
        elif do in ("practice", "practice_again", "practice_remove"):
            from .. import practice
            if do == "practice_remove":
                r = practice.remove(user.id)
                flash(f"Removed the practice bookings ({r['seats'] or 0} seats, {r['waiting'] or 0} waiting)." if r["removed"]
                      else "There were no practice bookings to remove.", "ok")
            else:
                r = practice.load(user.id, again=do == "practice_again")
                flash(f"Practice bookings: {r['seats']} seats in {r['classes']} classes, {r['waiting']} waiting, "
                      f"{r['shipments']} kits and cards to post, {r['disputes']} card disputes, "
                      f"{r['pay_lines']} extra pay lines." + (" (Already loaded: nothing changed.)" if r["skipped"] else ""),
                      "ok")
        elif do in ("instructors", "instructors_remove"):
            if not user.has_permission("user.manage"):
                abort(403)
            if do == "instructors":
                r = testdata.load_instructors(user.id)
                flash(f"{r['linked']} active 1099 instructors can sign in ({r['made']} made, {r['reopened']} switched back "
                      f"on); {r['deactivated']} others are deactivated; contact details replaced for {r['masked']}. "
                      + ("They sign in with the test password, or open one with View as on Users." if r["password"]
                         else f"No password yet: add {testdata.PASSWORD_SECRET} to the Secrets, publish, and press "
                              "this again. Meanwhile open one with View as on Users."), "ok")
            else:
                r = testdata.remove_instructors(user.id)
                flash(f"Switched off {r['accounts']} test instructor accounts." if r["accounts"]
                      else "There were no test instructor accounts to switch off.", "ok")
        elif do in ("double_booking", "double_booking_remove", "double_booking_try"):
            from .. import double_booking_practice as dbp
            if do == "double_booking":
                r = dbp.load(user.id, request.form.get("who", ""))
                flash(f"Double-booking set made for {r['instructor']}: {r['classes']} practice classes on "
                      f"{r['day']:%a %b %-d} and the day after, {r['course']} at {r['site']}, {r['city']}.", "ok")
            elif do == "double_booking_remove":
                n = dbp.remove(user.id)
                flash(f"Removed the {n} double-booking practice classes." if n else "There was no double-booking set.", "ok")
            else:
                blocked, said = dbp.try_it(request.form.get("what", ""))
                flash(("Refused by the database (nothing was kept): " if blocked else "") + said,
                      "ok" if blocked else "error")
        elif do in ("waitlist_practice", "waitlist_practice_remove", "waitlist_practice_free", "waitlist_practice_try"):
            from .. import waitlist_practice as wlp
            if do == "waitlist_practice":
                r = wlp.load(user.id)
                flash(f"Waiting-list set made: classes W and N from {r['starts']:%a %b %-d}, {r['course']} at "
                      f"{r['site']}, {r['city']}.", "ok")
            elif do == "waitlist_practice_remove":
                n = wlp.remove(user.id)
                flash("Removed the waiting-list practice classes." if n else "There was no waiting-list set.", "ok")
            elif do == "waitlist_practice_free":
                flash(wlp.free_a_seat(), "ok")
            else:
                blocked, said = wlp.try_it(request.form.get("what", ""))
                flash(("Refused (nothing was kept): " if blocked else "") + said, "ok" if blocked else "error")
        elif do == "team_passwords":
            if not user.has_permission("user.manage"):
                abort(403)
            r = testdata.team_passwords(user.id)
            flash(f"Sign-in password ({testdata.TEAM_PASSWORD_SECRET}) given to: {', '.join(r['given'])}. They sign in "
                  "with their email and that password, and can change it under My account › Password."
                  if r["given"] else "Every team account already has a password: nothing changed.", "ok")
        elif do == "team_testing":
            if not user.has_permission("user.manage"):
                abort(403)
            from .. import team_testing
            r = team_testing.load(user.id)
            added = "; ".join(f"{t['key'].title()}: {', '.join(t['made'])}" for t in r["testers"] if t["made"])
            flash(("Testing accounts ready. Added " + added + "." if added else "Testing accounts ready: nothing was "
                   "missing.") + f" {len(r['instructors'])} instructor and {r['demo_sign_ins']} demo sign-ins use the "
                  f"same password; {r['refunds_added']} more refunds are waiting for approval.", "ok")
        elif do == "class_today":
            from .. import airtable_practice
            from ..filters import local_dt
            r = airtable_practice.class_today(user.id, request.form.get("instructor", ""))
            flash(f"Moved to today: the class at {r['site']} ({r['students']} students) now runs "
                  f"{local_dt(r['starts_at'], r['time_zone']):%-I:%M %p} to {local_dt(r['ends_at'], r['time_zone']):%-I:%M %p} "
                  f"today (was {local_dt(r['was'], r['time_zone']):%a %b %-d}). Open it as the instructor: "
                  f"/teach/classes/{r['public_id']}. Undo it under Try an Airtable change.", "ok")
        elif do == "online_class":
            from .. import airtable_practice
            from ..filters import local_dt
            r = airtable_practice.online_class(user.id)
            flash(("Already set up: " if r["already"] else "Ready: ")
                  + f"{r['name']} ({r['email']}) leads the online class on "
                  f"{local_dt(r['starts_at'], r['time_zone']):%a %b %-d, %-I:%M %p} ({r['students']} practice students). "
                  f"Sign in as them (same password) or use View as, and open /teach/classes/{r['public_id']} to add the "
                  "Zoom link. Undo it under Try an Airtable change.", "ok")
        elif do in ("airtable_change", "airtable_undo", "airtable_reset"):
            from .. import airtable_practice
            from ..filters import local_dt
            if do == "airtable_change":
                kind = request.form.get("kind", "")
                r = airtable_practice.make(user.id, request.form.get("class", ""), kind,
                                           day=request.form.get("day", ""), clock=request.form.get("time", ""),
                                           site_id=request.form.get("site_" + request.form.get("class", ""), "")
                                           or request.form.get("site", ""))
                said = {"cancel": "Cancelled as if in Airtable: its students are moved to Pick a new class and "
                                  "emailed on the worker's next pass (within a minute or two), its instructors told.",
                        "time": "Moved as if in Airtable", "place": "Moved to the new place as if in Airtable"}[kind]
                if kind != "cancel":
                    said += (f" (now {local_dt(r['starts_at'], r['time_zone']):%a %b %-d, %-I:%M %p}): "
                             f"{r['queued']} emails queued for its students and instructors.")
            elif do == "airtable_reset":
                n = airtable_practice.undo_all(user.id)
                flash(f"Reset: {n} class{'es' if n != 1 else ''} put back as they were (seats, instructors and "
                      "emails), ready to try again." if n else "There were no Airtable changes to reset.", "ok")
                return redirect(url_for("admin.test_data") + "#at-title")
            else:
                r = airtable_practice.undo(user.id, int(request.form.get("session", "0") or 0))
                back = r.get("restored") or {}
                said = ("Undone: the class has its real Airtable values again"
                        + (f", {back['seats']} seat{'s' if back['seats'] != 1 else ''} booked in it again"
                           if back.get("seats") else "")
                        + (f", its instructor assigned again" if back.get("instructors") else "")
                        + ". You can try the same change again (its emails will go out again).")
            problems = (r.get("stats") or {}).get("problems") or 0
            flash(said + (f" The sync listed {problems} problem(s): see Integrations." if problems else ""),
                  "error" if problems else "ok")
        elif do == "accept_link":
            from .. import team_testing
            raw = team_testing.accept_link(request.form.get("who", ""))
            if raw:
                return redirect(url_for("account.class_change", token=raw))
            flash("That account has no changed class waiting for an answer. Press “Make or top up” to add one.", "error")
        elif do == "remove":
            r = testdata.remove(user.id)
            flash(f"Removed {r['classes']} test classes and everything booked in them." if r["classes"]
                  else "There was no test data to remove.", "ok")
        else:
            r = testdata.load(user.id)
            flash(f"Loaded {r['classes']} test classes: {r['course']} at {r['site']}, {r['city']}"
                  + (" (the earlier set was removed first)." if r["removed"]["classes"] else "."), "ok")
    except testdata.TestDataError as exc:
        flash(str(exc), "error")
    return redirect(url_for("admin.test_data"))
