"""Instructor area: the classes this instructor teaches, class day, and their certifications.

Needs 'own.classes_view' (the instructor role has it). Only this account's own
instructor record is read; lead and helper instructors see the same page and
can both mark attendance (hub 9d). Class day: the roster, check-in, Complete /
No Show (each mark records who made it), finishing the class, and the Red
Cross class list (app/attendance.py).
"""

from __future__ import annotations

from datetime import datetime, timezone

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for

from .. import areas, attendance, audit, auth, bidding, db, history, instructor_portal as portal

bp = Blueprint("teach", __name__, url_prefix="/teach")


@bp.get("")
@auth.permission_required("own.classes_view")
def home():
    """The instructor dashboard (12/30 meeting): unfinished past classes first, with a warning that they aren't
    paid until they're finished; then three tabs: classes open for bidding (kept large), your requests and your
    assignments (one list of upcoming classes, each marked lead or co); finished past classes at the bottom."""
    user = auth.current_user()
    instructor = db.fetch_one("""
        SELECT i.id, i.first_name, i.status, hm.name AS hub_city
          FROM instructors i LEFT JOIN metros hm ON hm.id = i.hub_metro_id
         WHERE i.user_account_id = :id
    """, id=user.id)
    classes, certs, recent, requests_, unfinished, offers, bids = [], [], [], [], [], [], []
    window = portal.confirm_days()
    if instructor:
        everything = attendance.recent_for_instructor(instructor["id"])
        classes = [c for c in everything if not c["past"] and c["status"] == "scheduled"]
        unfinished = attendance.unfinished_for_instructor(instructor["id"])
        late = {str(u["public_id"]) for u in unfinished}
        recent = [c for c in everything if c["past"] and str(c["public_id"]) not in late]
        certs = db.fetch_all("""
            SELECT cert_type, expires_on, (expires_on - current_date) AS days_left, verified_at
              FROM instructor_certs WHERE instructor_id = :iid ORDER BY expires_on
        """, iid=instructor["id"])
        requests_ = portal.my_requests(instructor["id"])
        if user.has_permission("own.offers_request"):
            offers = bidding.open_for(instructor["id"])
            bids = bidding.my_bids(instructor["id"])
    now = datetime.now(timezone.utc)
    to_confirm = [c for c in classes if c["assignment_status"] == "assigned" and not c["confirmed_at"]
                  and not c["notice"] and c["days_away"] <= window and c["starts_at"] > now]   # not one already under way
    from .. import booking_setup
    promo = (booking_setup.setting("instructor_renewal_promo_code", "") or "").strip()
    tab = request.args.get("tab") if request.args.get("tab") in ("bidding", "requests", "assignments") else \
        ("bidding" if offers else "assignments")
    return render_template("teach/home.html", instructor=instructor, classes=classes, certs=certs,
                           recent=recent, to_confirm=to_confirm, requests=requests_, window=window,
                           unfinished=unfinished, offers=offers, bids=bids, roles=bidding.ROLE_LABEL, tab=tab,
                           promo=promo, open_count=len(offers), tabs=areas.tabs_for(user))


def _my_instructor_id() -> int | None:
    return db.fetch_value("SELECT id FROM instructors WHERE user_account_id = :id", id=auth.current_user().id)


@bp.get("/certifications")
@auth.permission_required("own.certs_view")
def certifications():
    iid = _my_instructor_id()
    certs = db.fetch_all("""
        SELECT c.cert_type, c.cert_number, c.issued_on, c.expires_on, (c.expires_on - current_date) AS days_left,
               c.verified_at, v.display_name AS verified_by
          FROM instructor_certs c LEFT JOIN user_accounts v ON v.id = c.verified_by_user_id
         WHERE c.instructor_id = :iid ORDER BY c.expires_on
    """, iid=iid) if iid else []
    return render_template("teach/certifications.html", linked=iid is not None, certs=certs,
                           tabs=areas.tabs_for(auth.current_user()))


@bp.get("/pay")
@auth.permission_required("own.pay_view")
def pay():
    iid = _my_instructor_id()
    rows = db.fetch_all("""
        SELECT p.role, p.amount_cents, p.status, p.exported_at, p.created_at,
               s.starts_at, s.time_zone, cf.name AS course_name, si.name AS site_name
          FROM pay_records p
          JOIN sessions s ON s.id = p.session_id
          JOIN sites si ON si.id = s.site_id
          JOIN course_families cf ON cf.id = s.course_family_id
         WHERE p.instructor_id = :iid
         ORDER BY s.starts_at DESC
    """, iid=iid) if iid else []
    totals = {}
    from ..filters import local_dt
    for r in rows:
        totals[r["status"]] = totals.get(r["status"], 0) + r["amount_cents"]
        r["period"] = portal.pay_period(local_dt(r["starts_at"], r["time_zone"]).date())   # 12/30 meeting
    return render_template("teach/pay.html", linked=iid is not None, rows=rows, totals=totals,
                           tabs=areas.tabs_for(auth.current_user()))


# --- Class day ---------------------------------------------------------------------------

def _my_class(public_id: str, teaching: bool = False) -> tuple[dict, dict]:
    """The class, if this instructor is on it (lead, helper instructor or certified helper). teaching: the page is
    for the class's instructors only (the class list, attendance, finishing, the export), not a certified helper."""
    s = attendance.session_by_public_id(public_id)
    if not s:
        abort(404)
    can = attendance.access(s)
    if can["assignment"] is None or (teaching and not can["teaches"]):
        abort(404)
    return s, can


@bp.get("/classes/<public_id>")
@auth.permission_required("own.classes_view")
def class_day(public_id: str):
    s, can = _my_class(public_id)
    # 12/30 meeting: the lead owns the roster; a co-instructor sees seats, max and waiting, and the lead's contacts.
    lead_view = can["teaches"] and (can["office"] or can["assignment"]["role"] == "lead")
    students = attendance.roster(s["id"]) if lead_view else []          # a certified helper sees no class list
    signed = portal.signatures(s["id"])
    for r in students:
        r["signed"] = signed.get(r["id"])
    # The other instructor on the class (lead or helper instructor), with their phone, and a helper released at the
    # cutoff (0026, Build checklist e9).
    team = db.fetch_all("""
        SELECT a.role, a.status, a.release_reason, i.first_name, i.last_name, i.phone_e164, i.email
          FROM assignments a JOIN instructors i ON i.id = a.instructor_id
         WHERE a.session_id = :s AND a.role IN ('lead', 'co') AND a.id <> :me
           AND (a.status = 'assigned' OR (a.role = 'co' AND a.release_reason = 'low_enrollment'))
         ORDER BY a.role DESC, a.status""", s=s["id"], me=can["assignment"]["id"]) if can["teaches"] else []
    from .. import class_changes, virtual
    join = virtual.join_info(s["id"]) if s["delivery_mode"] == "virtual" else None
    day = attendance.checklist(s, students) if lead_view else None
    by_course = {}
    for r in students:                                   # 12/30 meeting: one roster per certification
        by_course.setdefault(r["product_name"], []).append(r)
    return render_template("teach/class.html", s=s, can=can, students=students, note_options=attendance.note_options(), marks=attendance.MARKS, join=join,
                           lead_view=lead_view, by_course=by_course,
                           day=day, trail=history.class_trail(s["id"], "instructor") if can["teaches"] else [],
                           mine=portal.assignment_for(s), window=portal.confirm_days(),
                           days_away=(s["local_date"] - portal.today_in(s["time_zone"])).days, team=team,
                           helper=class_changes.co_status(s["id"]),
                           tabs=areas.tabs_for(auth.current_user()))


@bp.post("/classes/<public_id>/join")
@auth.permission_required("own.classes_view")
def class_join(public_id: str):
    """A virtual class: the Zoom link the students see (0033)."""
    from .. import virtual
    s, can = _my_class(public_id, teaching=True)
    if s["delivery_mode"] != "virtual":
        abort(404)
    try:
        with db.transaction() as conn:
            change = virtual.set_join(conn, s["id"], request.form.get("join_url", ""), request.form.get("join_notes", ""))
            audit.record(conn, "class.join_link", "session", s["id"], before=change["before"], after=change["after"])
        flash("Saved: your students see it on their booking.", "ok")
    except virtual.VirtualError as exc:
        flash(str(exc), "error")
    return redirect(url_for("teach.class_day", public_id=public_id) + "#join-title")


@bp.post("/classes/<public_id>/confirm")
@auth.permission_required("own.classes_view")
def class_confirm(public_id: str):
    s, _ = _my_class(public_id)
    try:
        portal.confirm(s)
        flash("Confirmed: NBC knows you'll be there. Thank you!", "ok")
    except portal.PortalError as exc:
        flash(str(exc), "error")
    return redirect(request.form.get("back") or url_for("teach.class_day", public_id=public_id))


@bp.route("/classes/<public_id>/cant-teach", methods=["GET", "POST"])
@auth.permission_required("own.class_release")
def class_cant_teach(public_id: str):
    """12/30 meeting: "I can't teach it" unassigns the instructor at once and tells the team; a reason is needed."""
    s, _ = _my_class(public_id)
    error = None
    if request.method == "POST":
        reason = request.form.get("reason_choice", "")
        detail = (request.form.get("reason", "") or "").strip()
        reason = f"{reason}: {detail}" if reason and detail else (reason or detail)
        try:
            portal.cant_teach(s, reason)
            flash("You're unassigned from this class, and our vendor relations team has been told. Changed your "
                  "mind? Use “Reinstate me as the instructor” below while nobody else has the class.", "ok")
            return redirect(url_for("teach.home", tab="requests"))
        except portal.PortalError as exc:
            error = str(exc)
    return render_template("teach/cant_teach.html", s=s, mine=portal.assignment_for(s), error=error,
                           reasons=portal.CANT_TEACH_REASONS, reason=request.form.get("reason", ""),
                           reason_choice=request.form.get("reason_choice", ""),
                           tabs=areas.tabs_for(auth.current_user())), (400 if error else 200)


@bp.post("/requests/<int:request_id>/reinstate")
@auth.permission_required("own.classes_view")
def request_reinstate(request_id: int):
    try:
        done = portal.reinstate(request_id)
        flash("You're the instructor for this class again.", "ok")
        return redirect(url_for("teach.class_day", public_id=done["public_id"]))
    except portal.PortalError as exc:
        flash(str(exc), "error")
    return redirect(url_for("teach.home", tab="requests"))


@bp.post("/requests/<int:request_id>/withdraw")
@auth.permission_required("own.classes_view")
def request_withdraw(request_id: int):
    try:
        portal.withdraw(request_id)
        flash("Withdrawn.", "ok")
    except portal.PortalError as exc:
        flash(str(exc), "error")
    return redirect(request.form.get("back") or url_for("teach.home"))


# --- Open classes: requesting classes (instructor bids, 0013) ----------------------------------------

@bp.get("/open-classes")
@auth.permission_required("own.offers_request")
def open_classes():
    """Classes open for requests that this instructor qualifies for, and what became of their requests."""
    iid = _my_instructor_id()
    zip_code = (request.args.get("zip") or "").strip()[:5]
    miles = request.args.get("miles", type=int)
    miles = miles if miles in bidding.MILES_CHOICES else None
    browse = request.args.get("all") == "1" or bool(zip_code)
    point = bidding.zip_point(zip_code) if zip_code else None
    if iid and browse:
        offers = bidding.directory(iid, point, miles)
    else:
        offers = bidding.open_for(iid) if iid else []
    return render_template("teach/open_classes.html", linked=iid is not None, offers=offers, browse=browse,
                           zip_code=zip_code, miles=miles, miles_choices=bidding.MILES_CHOICES,
                           zip_unknown=bool(zip_code) and point is None,
                           bids=bidding.my_bids(iid) if iid else [], hub_only=bidding.hub_only_count(iid) if iid else 0,
                           roles=bidding.ROLE_LABEL, tabs=areas.tabs_for(auth.current_user()))


@bp.post("/open-classes/<int:offer_id>/request")
@auth.permission_required("own.offers_request")
def open_class_request(offer_id: int):
    iid = _my_instructor_id()
    if not iid:
        abort(404)
    try:
        bidding.request_class(iid, offer_id)
        flash("Requested. NBC chooses who teaches each class; you'll see the answer under Your requests and by "
              "email.", "ok")
    except bidding.BidError as exc:
        flash(str(exc), "error")
    return redirect(auth.safe_next(request.form.get("back")) if request.form.get("back") else
                    url_for("teach.open_classes"))


@bp.post("/bids/<int:request_id>/withdraw")
@auth.permission_required("own.offers_request")
def bid_withdraw(request_id: int):
    iid = _my_instructor_id()
    if not iid:
        abort(404)
    try:
        bidding.withdraw(iid, request_id)
        flash("Your request is withdrawn.", "ok")
    except bidding.BidError as exc:
        flash(str(exc), "error")
    return redirect(auth.safe_next(request.form.get("back")) if request.form.get("back") else
                    url_for("teach.open_classes"))


@bp.route("/availability", methods=["GET", "POST"])
@auth.permission_required("own.availability_manage")
def availability():
    """What Airtable has for this instructor, and a form to ask NBC for a change. A change that rules out a class
    they're assigned to asks, for each one, whether they'll still teach it or can't (then NBC is told)."""
    me = portal.my_instructor()
    if not me:
        return render_template("teach/availability.html", me=None, tabs=areas.tabs_for(auth.current_user()))
    hours = me.get("weekly_hours") or {}
    form = {"classes_per_month": me["classes_per_month"] or "", "notice_needed": me["notice_needed"] or "",
            "away_from": "", "away_to": "", "note": ""}
    for d in portal.DAYS:                    # 12/30 meeting: a start and end time per day, as in Airtable
        v = hours.get(d)
        form[f"{d}_start"], form[f"{d}_end"] = (v[0] or "", v[1] or "") if isinstance(v, list) else ("", "")
        form[f"{d}_off"] = "yes" if v == "NOT AVAILABLE" else ""
    clashing, error, decisions, reasons = [], None, {}, {}
    if request.method == "POST":
        form = {k: request.form.get(k, "") for k in ("classes_per_month", "notice_needed", "away_from", "away_to",
                                                     "note")}
        for d in portal.DAYS:
            for part in ("start", "end", "off"):
                form[f"{d}_{part}"] = request.form.get(f"{d}_{part}", "")
        decisions = {k[len("class_"):]: v for k, v in request.form.items() if k.startswith("class_")}
        reasons = {k[len("reason_"):]: v for k, v in request.form.items() if k.startswith("reason_")}
        try:
            rid, clashing = portal.request_availability(me["id"], form, decisions, reasons)
            if rid:
                flash("Sent for approval. Kim on the operations team reviews it, and your availability here changes "
                      "once it's approved.", "ok")
                return redirect(url_for("teach.availability"))
            error = (f"This change clashes with {len(clashing)} class{'es' if len(clashing) != 1 else ''} you're "
                     "assigned to. For each one, say whether you'll still teach it, or that you can't (NBC is told "
                     "and finds someone else).")
        except portal.PortalError as exc:
            error = str(exc)
    requests_ = [r for r in portal.my_requests(me["id"]) if r["kind"] == "availability"]
    return render_template("teach/availability.html", me=me, form=form, clashing=clashing, error=error,
                           decisions=decisions, reasons=reasons, requests=requests_, days=portal.DAYS,
                           hours=portal.hour_choices(), notice=portal.NOTICE, tabs=areas.tabs_for(auth.current_user())), \
        (400 if error else 200)


@bp.get("/classes/<public_id>/sign")
@auth.permission_required("own.attendance")
def class_sign_sheet(public_id: str):
    """The sign-in sheet: students tap their name and sign on the instructor's phone or tablet."""
    s, can = _my_class(public_id, teaching=True)
    students = [r for r in attendance.roster(s["id"]) if r["status"] in ("confirmed", "awaiting_payment", "completed")]
    signed = portal.signatures(s["id"])
    return render_template("teach/sign.html", s=s, can=can, students=students, signed=signed,
                           tabs=areas.tabs_for(auth.current_user()))


@bp.post("/classes/<public_id>/sign")
@auth.permission_required("own.attendance")
def class_sign(public_id: str):
    s, _ = _my_class(public_id, teaching=True)
    try:
        portal.sign(s, request.form.get("seat", ""), request.form.get("signed_name", ""),
                    request.form.get("signature", ""), request.remote_addr, request.user_agent.string)
        flash(f"Thank you, {request.form.get('signed_name', '').split(' ')[0]}! You're signed in.", "ok")
    except portal.PortalError as exc:
        flash(str(exc), "error")
    return redirect(url_for("teach.class_sign_sheet", public_id=public_id))


@bp.get("/classes/<public_id>/signed-roster")
@auth.permission_required("own.classes_view")
def class_signed_roster(public_id: str):
    """The signed roster, ready to print or save as PDF."""
    s, can = _my_class(public_id, teaching=True)
    students = attendance.roster(s["id"])
    signed = portal.signatures(s["id"])
    return render_template("teach/signed_roster.html", s=s, students=students, signed=signed)


@bp.post("/classes/<public_id>/attendance")
@auth.permission_required("own.attendance")
def class_mark(public_id: str):
    s, _ = _my_class(public_id, teaching=True)
    try:
        attendance.mark(s, request.form.get("seat", ""), request.form.get("mark", ""))
    except attendance.AttendanceError as exc:
        flash(str(exc), "error")
    return redirect(url_for("teach.class_day", public_id=public_id) + "#roster")


@bp.post("/classes/<public_id>/roster-note")
@auth.permission_required("own.attendance")
def class_roster_note(public_id: str):
    """12/30 meeting (0044): pick a note for one student; it holds their certificate for the office to check."""
    s, _ = _my_class(public_id, teaching=True)
    try:
        done = attendance.set_note(s, request.form.get("seat", ""), request.form.get("note", ""),
                                   request.form.get("detail", ""))
        flash("Note saved. The office checks it before this student's certificate is processed." if done["note"]
              else "Note removed.", "ok")
    except attendance.AttendanceError as exc:
        flash(str(exc), "error")
    return redirect(url_for("teach.class_day", public_id=public_id) + "#roster")


@bp.post("/classes/<public_id>/verify-roster")
@auth.permission_required("own.attendance")
def class_verify_roster(public_id: str):
    s, _ = _my_class(public_id, teaching=True)
    try:
        attendance.verify_roster(s)
        flash("Roster verified. Anyone arriving now can only be marked No show.", "ok")
    except attendance.AttendanceError as exc:
        flash(str(exc), "error")
    return redirect(url_for("teach.class_day", public_id=public_id) + "#day-title")


@bp.post("/classes/<public_id>/class-over")
@auth.permission_required("own.attendance")
def class_is_over(public_id: str):
    s, _ = _my_class(public_id, teaching=True)
    try:
        attendance.class_over(s)
        flash("Marked over. Now grade each student Complete or No show.", "ok")
    except attendance.AttendanceError as exc:
        flash(str(exc), "error")
    return redirect(url_for("teach.class_day", public_id=public_id) + "#day-title")


@bp.post("/classes/<public_id>/finalize")
@auth.permission_required("own.attendance")
def class_finalize(public_id: str):
    """Finalize the Class (0034): replaces "Finish the class" in the instructor portal."""
    s, _ = _my_class(public_id, teaching=True)
    try:
        done = attendance.finalize(s, request.form.get("notes", ""),
                                   {k: request.form.get(f"review_{k}") == "yes" for k in attendance.REVIEW})
        flash("Class finalized. Thank you! NBC has the roster, grades and notes for the certificates."
              + (" Your pay record is under Pay." if done["pay_records"] else ""), "ok")
    except attendance.AttendanceError as exc:
        flash(str(exc), "error")
    return redirect(url_for("teach.class_day", public_id=public_id) + "#day-title")


@bp.post("/classes/<public_id>/finish")
@auth.permission_required("own.attendance")
def class_finish(public_id: str):
    s, _ = _my_class(public_id, teaching=True)
    try:
        done = attendance.finish(s)
        flash("Class finished. Thank you!" + (" Your pay record is under Pay." if done["pay_records"] else
                                              " Your pay record is made once the operations team sets the rate."),
              "ok")
    except attendance.AttendanceError as exc:
        flash(str(exc), "error")
    return redirect(url_for("teach.class_day", public_id=public_id))


@bp.get("/classes/<public_id>/class-list.csv")
@auth.permission_required("own.roster_export")
def class_export(public_id: str):
    s, _ = _my_class(public_id, teaching=True)
    try:
        body = attendance.export_csv(s)
    except attendance.AttendanceError:
        abort(403)
    name = f"class-list-{s['local_date'].isoformat()}-{s['course_code'].lower()}.csv"
    return Response(body, mimetype="text/csv", headers={"Content-Disposition": f'attachment; filename="{name}"'})
