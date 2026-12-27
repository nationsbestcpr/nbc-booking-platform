"""Team alerts, manager reports and Enrollware's history (0025).

    GET  /admin/alerts                         Team alerts, by desk           alerts.view
    POST /admin/alerts/<id>/handled            Mark one handled               alerts.view
    GET/POST /admin/alert-settings             Who gets each alert; groups    alerts.settings (0026)
    GET  /admin/reports                        Manager reports (?export=…)    reports.view
    GET  /admin/enrollware-history             History: totals, loads, lookup system.cutover or history.view
    POST /admin/enrollware-history/map         Load a course or location map  system.cutover
    POST /admin/enrollware-history/import      Check or load an export        system.cutover

Staff who aren't Superadmins reach the alerts and the history lookup too (areas.KEPT): the Ops Hub shows the same
through the API once its desks are live.
"""

from __future__ import annotations

from flask import Response, abort, flash, redirect, render_template, request, url_for

from .. import alerts, areas, auth, db, enrollware_history, enrollware_import, reports
from .admin import bp
from .admin_cutover import MAX_BYTES, _drop, _stash, _unstash


def _any(*perms: str) -> None:
    user = auth.current_user()
    if user is None:
        abort(401)
    if not any(p in user.permissions for p in perms):
        abort(403)


# --- Team alerts ------------------------------------------------------------------------------------------------

@bp.get("/alerts")
@auth.permission_required("alerts.view")
def alerts_page():
    user = auth.current_user()
    status = request.args.get("status", "open")
    status = status if status in ("open", "handled", "all") else "open"
    desk = request.args.get("desk", "")
    desk = desk if desk in alerts.DESKS else ""
    return render_template("admin/alerts.html", rows=alerts.listing(user, status=status, desk=desk),
                           counts=alerts.open_counts(user), desks=alerts.DESKS, kinds=alerts.KINDS, status=status,
                           desk=desk, tabs=areas.tabs_for(user))


@bp.post("/alerts/<int:alert_id>/handled")
@auth.permission_required("alerts.view")
def alerts_page_handled(alert_id: int):
    try:
        alerts.handle(alert_id, request.form.get("note", ""))
        flash("Marked handled.", "ok")
    except alerts.AlertError as exc:
        flash(str(exc), "error")
    return redirect(url_for("admin.alerts_page", status=request.form.get("status", "open"),
                            desk=request.form.get("desk", "")))


@bp.route("/alert-settings", methods=["GET", "POST"])
@auth.permission_required("alerts.settings")
def alert_settings_page():
    """Who gets each kind of alert and who is in each staff group (the Ops Hub's settings page does the same through
    the API)."""
    user = auth.current_user()
    if request.method == "POST":
        f = request.form
        routes = [{"kind": k, "group": f.get(f"group_{k}", ""), "urgent": f.get(f"urgent_{k}") == "on",
                   "email": f.get(f"email_{k}") == "on"} for k in alerts.KINDS if f.get(f"group_{k}")]
        groups = {}
        for g in db.fetch_all("SELECT code FROM staff_groups"):
            raw = f.get(f"members_{g['code']}")
            if raw is not None:
                groups[g["code"]] = [e.strip() for e in raw.replace(",", "\n").splitlines() if e.strip()]
        try:
            alerts.save_settings(routes=routes, groups=groups)
            flash("Saved. New alerts follow these settings.", "ok")
        except alerts.AlertError as exc:
            flash(str(exc), "error")
        return redirect(url_for("admin.alert_settings_page"))
    return render_template("admin/alert_settings.html", cfg=alerts.settings(), kinds=alerts.KINDS,
                           tabs=areas.tabs_for(user))


# --- Reports ----------------------------------------------------------------------------------------------------

@bp.get("/reports")
@auth.permission_required("reports.view")
def reports_page():
    user = auth.current_user()
    d0, d1 = reports.parse_range(request.args.get("from"), request.args.get("to"))
    city = request.args.get("city", "")
    city_id = int(city) if city.isdigit() else None
    data = reports.build(user, d0, d1, city_id)
    table = request.args.get("export", "")
    if table in reports.TABLES:
        return Response(reports.csv_for(data, table), mimetype="text/csv",
                        headers={"Content-Disposition": f"attachment; filename=nbc-{table}-{d0}-to-{d1}.csv"})
    peak = max([m["seats"] for m in data["months"]] + [1])
    peak_money = max([m["money"] or 0 for m in data["months"]] + [1])
    return render_template("admin/reports.html", r=data, cities=reports.cities(user), peak=peak,
                           peak_money=peak_money, tabs=areas.tabs_for(user))


# --- Enrollware's history ---------------------------------------------------------------------------------------

@bp.get("/enrollware-history")
@auth.login_required
def history_page():
    _any("system.cutover", "history.view")
    user = auth.current_user()
    email = (request.args.get("email") or "").strip()
    found = enrollware_history.for_email(email) if email and "history.view" in user.permissions else None
    loads = db.fetch_all("""
        SELECT i.id, i.file_name, i.rows_total, i.summary, i.created_at, a.display_name AS by_name
          FROM enrollware_history_imports i JOIN user_accounts a ON a.id = i.imported_by_user_id
         ORDER BY i.created_at DESC LIMIT 20""") if "system.cutover" in user.permissions else []
    return render_template("admin/enrollware_history.html", totals=enrollware_history.totals(), loads=loads,
                           maps=enrollware_history.map_counts(), email=email, found=found, report=None, token=None,
                           labels=enrollware_history.GROUP_LABELS, tabs=areas.tabs_for(user))


@bp.post("/enrollware-history/map")
@auth.permission_required("system.cutover")
def history_map():
    kind = request.form.get("kind")
    upload = request.files.get("file")
    if kind not in ("course", "location") or not (upload and upload.filename):
        flash("Choose whether it's the course or location map, and the file.", "error")
        return redirect(url_for("admin.history_page"))
    try:
        pairs = enrollware_history.read_map(upload.filename, upload.read(MAX_BYTES))
        n = enrollware_history.load_map(kind, pairs, auth.current_user().id)
        flash(f"Loaded {n} {kind} name{'s' if n != 1 else ''}. They're used by the history and cutover imports.", "ok")
    except enrollware_import.ImportFileError as exc:
        flash(str(exc), "error")
    return redirect(url_for("admin.history_page"))


@bp.post("/enrollware-history/import")
@auth.permission_required("system.cutover")
def history_import():
    user = auth.current_user()
    commit = request.form.get("action") == "import"
    token = request.form.get("token", "")
    upload = request.files.get("file")
    if upload and upload.filename:
        data = upload.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            flash("That file is over 15 MB. Export one or two years at a time from Enrollware.", "error")
            return redirect(url_for("admin.history_page"))
        name = upload.filename
        token = _stash(name, data)
    else:
        found = _unstash(token)
        if not found:
            flash("Choose Enrollware's registration export first (the check keeps it for an hour).", "error")
            return redirect(url_for("admin.history_page"))
        name, data = found
    try:
        rows = enrollware_import.read_file(name, data)
    except enrollware_import.ImportFileError as exc:
        _drop(token)
        flash(str(exc), "error")
        return redirect(url_for("admin.history_page"))
    report = enrollware_history.run(rows, file_name=name, user_id=user.id, commit=commit)
    if commit:
        _drop(token)
        flash(f"Loaded {report.counts.get('new', 0)} new and {report.counts.get('updated', 0)} updated registrations "
              f"in {report.classes_seen} classes.", "ok")
    loads = db.fetch_all("""
        SELECT i.id, i.file_name, i.rows_total, i.summary, i.created_at, a.display_name AS by_name
          FROM enrollware_history_imports i JOIN user_accounts a ON a.id = i.imported_by_user_id
         ORDER BY i.created_at DESC LIMIT 20""")
    return render_template("admin/enrollware_history.html", totals=enrollware_history.totals(), loads=loads,
                           maps=enrollware_history.map_counts(), email="", found=None, report=report,
                           token=None if commit else token, labels=enrollware_history.GROUP_LABELS,
                           tabs=areas.tabs_for(user))
