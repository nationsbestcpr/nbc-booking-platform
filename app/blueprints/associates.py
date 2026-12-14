"""The Associate Partner application: the applicant's tab, and the staff pages that run the track.

The applicant, signed in:
  GET  /my/associate-application          status and what's next (its own tab, beside "Vendor application")
  POST /my/associate-application          apply from the account, with the answers from the vendor application
Staff (permission associate_application.view):
  GET  /associate-applications            the list, by status
  GET  /associate-applications/<id>       one application, its history
Staff (permission associate_application.manage):
  POST /associate-applications/<id>/status   set the status, with a note (and a message for the applicant)
  POST /associate-applications/<id>/notes    add a note (staff only, or shown to the applicant)

The form everyone starts from is /become-a-vendor (app/blueprints/vendors.py): Vendor, Vendor + Associate Partner,
or Associate Partner only.
"""

from __future__ import annotations

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from sqlalchemy import text

from .. import associate_applications as aa
from .. import audit, auth, db
from .. import vendor_applications as va
from .vendors import _tabs

bp = Blueprint("associates", __name__)


# --- The applicant -------------------------------------------------------------------------------------------------

@bp.get("/my/associate-application")
@auth.login_required
def my_application():
    user = auth.current_user()
    if request.args.get("sent"):
        flash("Thank you, we have your Associate Partner application. Your account is set up: sign in with your "
              "email and password any time to see where it stands.", "ok")
        return redirect(url_for("associates.my_application"))
    a = aa.for_account(user)
    vendor = va.for_account(user)
    if a is None or (a["status"] in aa.CLOSED and request.args.get("again")):
        return render_template("associates/mine.html", a=None, vendor=vendor, tabs=_tabs(user), contact=aa.CONTACT,
                               errors={}, form={}, closed=a, associate_terms=aa.terms(), **aa.form_lists())
    messages = db.fetch_all("""
        SELECT note, created_at FROM associate_application_events
         WHERE associate_application_id = :a AND for_applicant ORDER BY created_at DESC
    """, a=a["id"])
    closed = a["status"] in aa.CLOSED
    step, todo = (None, []) if closed else aa.NEXT_STEPS.get(a["status"], (1, []))
    return render_template("associates/mine.html", a=a, vendor=vendor, tabs=_tabs(user), contact=aa.CONTACT,
                           status=aa.STATUSES[a["status"]], journey=aa.JOURNEY, step=step, todo=todo,
                           messages=messages, closed=closed,
                           call_label=", ".join(dict(aa.CALL_TIMES)[t].lower() for t in a["call_times"] or []))


@bp.post("/my/associate-application")
@auth.login_required
def apply_from_account():
    """Apply to the Associate Partner program from the account: the vendor application already has the applicant's
    details and certifications, so only the Associate Partner questions are asked."""
    user = auth.current_user()
    vendor = va.for_account(user)
    if vendor is None:
        return redirect(url_for("vendors.apply", path="associate"))
    if aa.existing(vendor["email"], user.id):
        flash(aa.ALREADY_APPLIED, "error")
        return redirect(url_for("associates.my_application"))
    v: dict = {k: vendor[k] for k in (
        "first_name", "last_name", "email", "phone", "heard_from", "referred_by", "city", "state_code", "postal_code",
        "instructor_stage", "certifying_orgs", "courses", "red_cross_login_email")}
    errors: dict[str, str] = {}
    aa.check_answers(request.form, v, errors)
    aa.check_terms(request.form, v, errors)
    v["terms_version"] = aa.terms_version(aa.terms())
    if request.form.get("attest") != "yes":
        errors["attest"] = "Confirm that everything here is true and that we may verify it."
    if errors:
        return render_template("associates/mine.html", a=None, vendor=vendor, tabs=_tabs(user), contact=aa.CONTACT,
                               errors=errors, form=request.form, closed=None, associate_terms=aa.terms(),
                               **aa.form_lists()), 400
    v["source_page"] = "account"
    try:
        with db.transaction() as conn:
            saved = aa.insert(conn, v, user_id=user.id, vendor_application_id=vendor["id"],
                              client_ip=request.remote_addr, video_watched=bool(vendor["video_watched_at"]))
            conn.execute(text("""
                UPDATE associate_application_events SET note = 'Sent from the applicant''s account.'
                 WHERE associate_application_id = :a AND kind = 'submitted'
            """), {"a": saved["id"]})
    except aa.AlreadyApplied:
        flash(aa.ALREADY_APPLIED, "error")
        return redirect(url_for("associates.my_application"))
    flash(f"Thank you, we have your Associate Partner application ({saved['reference']}). Our Associate Partner Coordinator will call you.", "ok")
    return redirect(url_for("associates.my_application"))


# --- Staff -------------------------------------------------------------------------------------------------------

@bp.get("/associate-applications")
@auth.permission_required("associate_application.view")
def applications():
    status = request.args.get("status", "")
    q = request.args.get("q", "").strip()
    rows = db.fetch_all("""
        SELECT a.id, a.reference, a.status, a.first_name, a.last_name, a.email, a.phone, a.city, a.state_code,
               a.business_name, a.certifying_orgs, a.instructor_stage, a.call_times, a.submitted_at,
               a.status_changed_at, v.id AS vendor_id, v.reference AS vendor_reference
          FROM associate_applications a LEFT JOIN vendor_applications v ON v.id = a.vendor_application_id
         WHERE (:status = '' OR a.status = :status)
           AND (:q = '' OR a.first_name || ' ' || a.last_name ILIKE '%' || :q || '%' OR a.email ILIKE '%' || :q || '%'
                OR a.business_name ILIKE '%' || :q || '%' OR a.reference ILIKE :q)
         ORDER BY a.status_changed_at DESC
         LIMIT 200
    """, status=status, q=q)
    counts = {r["status"]: r["n"] for r in db.fetch_all(
        "SELECT status, count(*) AS n FROM associate_applications GROUP BY status")}
    return render_template("associates/applications.html", rows=rows, counts=counts, status=status, q=q,
                           statuses=aa.STATUSES, call_times=dict(aa.CALL_TIMES))


@bp.get("/associate-applications/<int:app_id>")
@auth.permission_required("associate_application.view")
def application(app_id: int):
    a = db.fetch_one("""
        SELECT a.*, v.reference AS vendor_reference, s.label AS vendor_status, u.display_name AS account_name
          FROM associate_applications a
          LEFT JOIN vendor_applications v ON v.id = a.vendor_application_id
          LEFT JOIN vendor_application_statuses s ON s.code = v.status
          LEFT JOIN user_accounts u ON u.id = a.user_account_id
         WHERE a.id = :id
    """, id=app_id)
    if a is None:
        abort(404)
    events = db.fetch_all("""
        SELECT e.kind, e.from_status, e.to_status, e.note, e.for_applicant, e.created_at, u.display_name AS actor
          FROM associate_application_events e LEFT JOIN user_accounts u ON u.id = e.actor_user_id
         WHERE e.associate_application_id = :id
         ORDER BY e.created_at DESC, e.id DESC
    """, id=app_id)
    user = auth.current_user()
    return render_template("associates/application.html", a=a, events=events, statuses=aa.STATUSES,
                           can_manage="associate_application.manage" in user.permissions,
                           can_see_vendor="vendor_application.view" in user.permissions,
                           stages=dict(va.STAGES), orgs=dict(va.ORGS), business_status=dict(aa.BUSINESS_STATUS),
                           yearly_students=dict(aa.YEARLY_STUDENTS), call_times=dict(aa.CALL_TIMES), growth_support=dict(aa.GROWTH_SUPPORT))


def _back(app_id: int):
    return redirect(url_for("associates.application", app_id=app_id))


@bp.post("/associate-applications/<int:app_id>/status")
@auth.permission_required("associate_application.manage")
def set_status(app_id: int):
    status = request.form.get("status", "")
    note = request.form.get("note", "").strip()[:2000]
    message = request.form.get("message", "").strip()[:2000] or None
    if status not in aa.STATUSES:
        flash("Choose a status from the list.", "error")
        return _back(app_id)
    if not note:
        flash("Add a note saying why the status changed.", "error")
        return _back(app_id)
    user = auth.current_user()
    with db.transaction() as conn:
        found = conn.execute(text("SELECT status FROM associate_applications WHERE id = :a FOR NO KEY UPDATE"),
                             {"a": app_id}).scalar()
        if found is None:
            abort(404)
        if found == status:
            flash("It already has that status.", "ok")
            return _back(app_id)
        old = aa.set_status(conn, app_id, status, note, user.id, message)
        audit.record(conn, "associate_application.status", "associate_application", app_id,
                     before={"status": old}, after={"status": status, "note": note, "message": bool(message)})
    flash(f"Status set to {aa.STATUS_LABELS[status]}.", "ok")
    return _back(app_id)


@bp.post("/associate-applications/<int:app_id>/notes")
@auth.permission_required("associate_application.manage")
def add_note(app_id: int):
    note = request.form.get("note", "").strip()[:2000]
    shown = request.form.get("for_applicant") == "yes"
    if not note:
        flash("Write the note first.", "error")
        return _back(app_id)
    user = auth.current_user()
    with db.transaction() as conn:
        if conn.execute(text("SELECT 1 FROM associate_applications WHERE id = :a FOR NO KEY UPDATE"),
                        {"a": app_id}).scalar() is None:
            abort(404)
        conn.execute(text("""
            INSERT INTO associate_application_events (associate_application_id, kind, note, for_applicant,
                                                      actor_user_id)
            VALUES (:a, 'note', :n, :f, :u)
        """), {"a": app_id, "n": note, "f": shown, "u": user.id})
        audit.record(conn, "associate_application.note", "associate_application", app_id,
                     after={"for_applicant": shown})
    flash("Note added." + (" The applicant sees it on their Associate Partner tab." if shown else ""), "ok")
    return _back(app_id)
