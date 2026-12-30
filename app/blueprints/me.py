"""Every signed-in account: /dashboard, the customer area (/my), Profile and Settings.

/dashboard sends each account to its own area (worked out from its roles).
Profile and Settings are shared by all areas and show that area's tabs.
"""

from __future__ import annotations

from datetime import datetime, timezone

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for
from sqlalchemy import text

from .. import account_setup, areas, auth, booking_setup, classes, db, history, invites, selfservice
from ..filters import money
from ..integrations.outbox import enqueue

bp = Blueprint("me", __name__)


@bp.get("/dashboard")
@auth.login_required
def dashboard():
    return redirect(url_for(areas.home_endpoint(auth.current_user())))


@bp.get("/my")
@auth.login_required
def home():
    """The customer dashboard: classes they booked (upcoming and past), waiting
    lists, and the same class search as the home page to book another."""
    user = auth.current_user()
    mine = classes.booked(user.id, user.email, user.email_verified)
    waiting = db.fetch_all("""
        SELECT w.public_id, w.status, w.party_size, w.saved_card_last4, s.starts_at, s.time_zone,
               cf.name AS course_name, si.name AS site_name, q.position
          FROM waitlist_entries w
          LEFT JOIN waitlist_queue q ON q.id = w.id
          JOIN sessions s ON s.id = w.session_id
          JOIN sites si ON si.id = s.site_id
          JOIN course_families cf ON cf.id = s.course_family_id
         WHERE w.email = :email AND w.status IN ('card_pending', 'waiting', 'offered', 'offer_expired', 'card_declined')
           AND s.starts_at > now()
         ORDER BY s.starts_at
    """, email=user.email) if user.email_verified else []
    found = classes.search(classes.filters_from(request.args))
    me_email = user.email.lower()
    for r in mine["upcoming"] + mine["past"]:
        r["mine"] = (r["attendee_email"] or "").lower() == me_email
        r["booked_by_other"] = r["mine"] and not r["bought_here"] and (r["buyer_email"] or "").lower() != me_email
    booked_for_others = [r for r in mine["upcoming"] if r["bought_here"] and not r["mine"]]
    invite_status = invites.status_for([r["id"] for r in booked_for_others])
    credits = selfservice.my_credits(user.email, user.id, user.email_verified)
    community = db.fetch_value("SELECT value #>> '{}' FROM app_settings WHERE key = 'community_url'") or ""
    company = db.fetch_all("""SELECT company_name, code FROM corporate_codes WHERE poc_user_id = :u AND status = 'active'
                               ORDER BY created_at DESC""", u=user.id)
    return render_template("me/home.html", upcoming=mine["upcoming"], past=mine["past"][:10], credits=credits,
                           community_url=community, company=company,
                           more_past=len(mine["past"]) > 10, waiting=waiting, found=found,
                           others=booked_for_others, invite_status=invite_status,
                           friend=booking_setup.bring_a_friend(), needs_birth=account_setup.needs_birth(user.id),
                           tabs=areas.tabs_for(user))


@bp.post("/my/invites/<reg_public_id>/resend")
@auth.login_required
def resend_invite(reg_public_id: str):
    """The booker sends an attendee's invite again (at most once every 10 minutes per seat)."""
    user = auth.current_user()
    reg = db.fetch_one("""
        SELECT r.id, r.attendee_first_name, r.attendee_email,
               (SELECT max(n.sent_at) FROM notifications n WHERE n.kind = 'attendee_invite'
                   AND n.subject_type = 'registration' AND n.subject_id = r.id) AS last_sent
          FROM registrations r JOIN orders o ON o.id = r.order_id JOIN sessions s ON s.id = r.session_id
         WHERE r.public_id = CAST(:p AS uuid) AND o.buyer_user_id = :u
           AND r.status IN ('confirmed', 'awaiting_payment') AND s.starts_at > now()
           AND lower(r.attendee_email) <> lower(o.buyer_email)
    """, p=reg_public_id, u=user.id) if classes_is_uuid(reg_public_id) else None
    if reg is None:
        abort(404)
    recent = db.fetch_value("SELECT :t > now() - interval '10 minutes'", t=reg["last_sent"]) if reg["last_sent"] else False
    if recent:
        flash(f"An invite went to {reg['attendee_email']} in the last few minutes. Ask them to check their spam "
              "folder before sending another.", "error")
    else:
        from datetime import datetime, timezone
        from .. import account_setup
        with db.transaction() as conn:
            uid, _ = account_setup.ensure_account(conn, reg["attendee_email"], reg["attendee_first_name"], "")
            account_setup.queue_message(conn, "booked_for_you", uid,
                                        key=f"reg-{reg['id']}-{int(datetime.now(timezone.utc).timestamp())}",
                                        registration_id=reg["id"])
        flash(f"We're sending {reg['attendee_first_name']}'s invite again to {reg['attendee_email']}.", "ok")
    return redirect(url_for("me.home") + "#people")


@bp.get("/my/company")
@auth.login_required
def company():
    """A company's point of contact (0027): each code with the seats left, who used them and their certificates."""
    from .. import corporate
    user = auth.current_user()
    codes = corporate.for_contact(user.id)
    if not codes:
        abort(404)
    return render_template("me/company.html", codes=codes, tabs=areas.tabs_for(user))


@bp.get("/my/bookings/<public_id>")
@auth.login_required
def booking(public_id: str):
    """One booked seat: when and where, what to bring and do before, the result after class, and the receipt."""
    user = auth.current_user()
    seat = classes.seat(user.id, user.email, user.email_verified, public_id)
    if seat is None:
        abort(404)
    seat["mine"] = (seat["attendee_email"] or "").lower() == user.email.lower()
    can_change = seat["status"] in ("confirmed", "displaced") and seat["class_status"] in ("scheduled", "cancelled")
    support = db.fetch_value("SELECT value FROM app_settings WHERE key = 'red_cross_support'") or {}
    from .. import addons_after, virtual
    extras = addons_after.options(seat["id"]) if seat["class_status"] == "scheduled" else []
    online = seat["delivery_mode"] == "virtual"
    join = virtual.join_info(seat["session_id"]) if online and seat["status"] in ("confirmed", "completed") else None
    kits = virtual.kit_shipments(seat["id"]) if online else []
    return render_template("me/booking.html", r=seat, tabs=areas.tabs_for(user), can_change=can_change,
                           certificate=selfservice.certificate_state(seat), red_cross=support, extras=extras,
                           online=online, join=join, kits=kits,
                           trail=history.booking_trail(seat["id"], "student"))


@bp.post("/my/bookings/<public_id>/addons")
@auth.login_required
def buy_addons(public_id: str):
    """Add extras to my booking after booking (e18): a Stripe page for just those."""
    from .. import addons_after
    user = auth.current_user()
    seat = classes.seat(user.id, user.email, user.email_verified, public_id)
    if seat is None:
        abort(404)
    ids = [int(x) for x in request.form.getlist("addon_id") if x.isdigit()]
    try:
        made = addons_after.buy(seat["id"], ids, base_url=request.host_url.rstrip("/"), staff=False)
    except addons_after.AddonError as exc:
        flash(str(exc), "error")
        return redirect(url_for("me.booking", public_id=public_id) + "#extras")
    if made["payment_url"]:
        return redirect(made["payment_url"], code=303)
    flash("Added to your booking (test booking: no payment taken).", "ok")
    return redirect(url_for("me.booking", public_id=public_id) + "#extras")


@bp.post("/my/bookings/<public_id>/resend")
@auth.login_required
def resend_confirmation(public_id: str):
    """Email me this booking's confirmation again (GHL sends it)."""
    from .. import desk_actions
    user = auth.current_user()
    seat = classes.seat(user.id, user.email, user.email_verified, public_id)
    if seat is None:
        abort(404)
    try:
        desk_actions.resend_confirmation(seat["id"])
    except desk_actions.ActionError as exc:
        flash(str(exc), "error")
    else:
        flash(f"We're sending the confirmation again to {seat['attendee_email']}. It can take a few minutes.", "ok")
    return redirect(url_for("me.booking", public_id=public_id))


def _paid_by(seat: dict, user) -> bool:
    """Only the person who paid for a seat can turn it into credit (the money is theirs)."""
    return bool(seat["bought_here"]) or (seat["buyer_email"] or "").lower() == user.email.lower()


def _change_page(seat: dict, user, *, error: str | None = None, form=None, code: int = 200):
    seat["mine"] = (seat["attendee_email"] or "").lower() == user.email.lower()
    origin = None
    try:
        lat, lng = float(request.args.get("lat", "")), float(request.args.get("lng", ""))
        if -90 <= lat <= 90 and -180 <= lng <= 180:
            origin = (lat, lng)
    except ValueError:
        pass
    moves = selfservice.move_options(seat["id"], wider=request.args.get("wider", type=int), origin=origin)
    credit = selfservice.credit_options(seat["id"])
    if credit["allowed"] and not _paid_by(seat, user):
        credit = {**credit, "allowed": False, "why": f"Only the person who paid for this seat "
                                                     f"({seat['buyer_first_name']} {seat['buyer_last_name']}) can turn it "
                                                     "into credit."}
    return render_template("me/change.html", r=seat, moves=moves, credit=credit, error=error, form=form or {},
                           tabs=areas.tabs_for(user)), code


@bp.get("/my/bookings/<public_id>/change")
@auth.login_required
def change(public_id: str):
    """Move this seat to another class nearby, or turn it into a credit code (12/16 decisions)."""
    user = auth.current_user()
    seat = classes.seat(user.id, user.email, user.email_verified, public_id)
    if seat is None:
        abort(404)
    return _change_page(seat, user)


@bp.get("/my/bookings/<public_id>/class-change")
@auth.login_required
def class_change_answer(public_id: str):
    """The class was moved and this seat hasn't answered: open the Accept page (a fresh link, like the emailed one)."""
    user = auth.current_user()
    seat = classes.seat(user.id, user.email, user.email_verified, public_id)
    if seat is None:
        abort(404)
    from .. import class_changes
    with db.transaction() as conn:
        row = conn.execute(text("""SELECT class_change_id FROM class_change_seats WHERE registration_id = :r
                                    AND status = 'waiting' ORDER BY class_change_id DESC LIMIT 1"""),
                           {"r": seat["id"]}).first()
        if row is None:
            flash("There's no new date waiting for an answer on this booking.", "warn")
            return redirect(url_for("me.home"))
        link = class_changes.new_link(conn, row[0], seat["id"])
    return redirect(url_for("account.class_change", token=link.rsplit("/change/", 1)[-1]))


@bp.post("/my/bookings/<public_id>/move")
@auth.login_required
def move(public_id: str):
    user = auth.current_user()
    seat = classes.seat(user.id, user.email, user.email_verified, public_id)
    if seat is None:
        abort(404)
    to = db.fetch_value("SELECT id FROM sessions WHERE public_id = CAST(:p AS uuid)", p=request.form.get("to", "")) \
        if classes_is_uuid(request.form.get("to", "")) else None
    if not to:
        return _change_page(seat, user, error="Pick the class you'd like to move to.", code=400)
    try:
        selfservice.move(seat["id"], to)
    except selfservice.SelfServiceError as exc:
        return _change_page(seat, user, error=str(exc), code=400)
    flash("Done: you're booked in your new class. We're emailing you the new date and place.", "ok")
    return redirect(url_for("me.booking", public_id=public_id))


@bp.post("/my/bookings/<public_id>/credit")
@auth.login_required
def credit(public_id: str):
    user = auth.current_user()
    seat = classes.seat(user.id, user.email, user.email_verified, public_id)
    if seat is None:
        abort(404)
    if not _paid_by(seat, user):
        return _change_page(seat, user, error="Only the person who paid for this seat can turn it into credit.",
                            code=403)
    if request.form.get("confirm") != "yes":
        return _change_page(seat, user, form=request.form, code=400,
                            error="Tick the box to confirm: your seat is given up for the credit.")
    try:
        made = selfservice.to_credit(seat["id"], gift_email=request.form.get("gift_email", ""))
    except selfservice.SelfServiceError as exc:
        return _change_page(seat, user, error=str(exc), form=request.form, code=400)
    flash(f"Your credit code is {made['code']} ({money(made['amount_cents'])}). We're emailing it to you"
          + (" and your friend" if request.form.get("gift_email", "").strip() else "") + ". Use it when you book.", "ok")
    return redirect(url_for("me.home") + "#credits")


@bp.post("/my/credits/<public_id>/gift")
@auth.login_required
def credit_gift(public_id: str):
    """Email an unused credit code to a friend."""
    try:
        selfservice.send_gift(public_id, request.form.get("email", ""))
        flash(f"We're emailing your credit code to {request.form.get('email', '').strip()}.", "ok")
    except selfservice.SelfServiceError as exc:
        flash(str(exc), "error")
    return redirect(url_for("me.home") + "#credits")


@bp.get("/my/bookings/<public_id>/class.ics")
@auth.login_required
def booking_ics(public_id: str):
    """The class as a calendar event (Apple, Google and Outlook calendars open .ics files)."""
    user = auth.current_user()
    seat = classes.seat(user.id, user.email, user.email_verified, public_id)
    if seat is None:
        abort(404)
    def esc(v: str) -> str:
        return (v or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")
    def stamp(d) -> str:
        return d.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    where = ", ".join(x for x in (seat["site_name"], seat["address_line1"], seat["site_city"],
                                  f"{seat['site_state']} {seat['postal_code']}") if x)
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Nation's Best CPR//Booking//EN", "BEGIN:VEVENT",
             f"UID:{seat['public_id']}@nationsbestcpr.com", f"DTSTAMP:{stamp(datetime.now(timezone.utc))}",
             f"DTSTART:{stamp(seat['starts_at'])}", f"DTEND:{stamp(seat['ends_at'])}",
             f"SUMMARY:{esc(seat['course_name'] + ' (Nation’s Best CPR)')}", f"LOCATION:{esc(where)}",
             f"DESCRIPTION:{esc('Seat for ' + seat['attendee_first_name'] + ' ' + seat['attendee_last_name'] + '.' + (' Finish the online learning before class.' if seat['delivery_mode'] == 'blended' else ''))}",
             "END:VEVENT", "END:VCALENDAR"]
    return Response("\r\n".join(lines) + "\r\n", mimetype="text/calendar",
                    headers={"Content-Disposition": 'attachment; filename="nbc-class.ics"'})


@bp.get("/my/orders/<public_id>/receipt")
@auth.login_required
def receipt(public_id: str):
    """A booking's receipt: seats, add-ons, payments and refunds. Prints or saves as PDF."""
    user = auth.current_user()
    order = classes.order_receipt(user.id, user.email, user.email_verified, public_id)
    if order is None:
        abort(404)
    return render_template("me/receipt.html", o=order)


@bp.get("/my/payments")
@auth.login_required
def payments():
    """Receipts and payments (12/29): each order with its receipt, and every payment and refund."""
    user = auth.current_user()
    data = classes.order_list(user.id, user.email, user.email_verified)
    return render_template("me/payments.html", tabs=areas.tabs_for(user), **data)


def classes_is_uuid(value: str) -> bool:
    import re
    return bool(re.fullmatch(r"[0-9a-fA-F-]{36}", value or ""))


@bp.route("/account/profile", methods=["GET", "POST"])
@auth.login_required
def profile():
    user = auth.current_user()
    errors: dict[str, str] = {}
    name = user.display_name
    if request.method == "POST":
        name = " ".join(request.form.get("display_name", "").split())
        if not name:
            errors["display_name"] = "Enter your name."
        elif len(name) > 120:
            errors["display_name"] = "Keep your name under 120 characters."
        else:
            with db.transaction() as conn:
                conn.execute(text("UPDATE user_accounts SET display_name = :n WHERE id = :id"),
                             {"n": name, "id": user.id})
            flash("Your profile is saved.", "ok")
            return redirect(url_for("me.profile"))
    instructor = db.fetch_one("""
        SELECT i.first_name, i.last_name, i.email, i.phone_e164, i.status,
               hm.name AS home_city, hm.state_code AS home_state
          FROM instructors i LEFT JOIN metros hm ON hm.id = i.home_metro_id
         WHERE i.user_account_id = :id
    """, id=user.id)
    account = db.fetch_one("SELECT created_at, last_sign_in_at FROM user_accounts WHERE id = :id", id=user.id)
    return render_template("me/profile.html", name=name, errors=errors, instructor=instructor,
                           account=account, tabs=areas.tabs_for(user)), (400 if errors else 200)


@bp.route("/account/settings", methods=["GET", "POST"])
@auth.login_required
def settings():
    user = auth.current_user()
    errors: dict[str, str] = {}
    if request.method == "POST":
        try:
            auth.change_password(user.id, request.form.get("current_password", ""),
                                 request.form.get("new_password", ""), request.form.get("confirm_password", ""))
            flash("Your password is changed.", "ok")
            return redirect(url_for("me.settings"))
        except auth.SignUpError as exc:
            errors[exc.field] = exc.message
    return render_template("me/settings.html", errors=errors, has_password=auth.has_password(user.id),
                           tabs=areas.tabs_for(user)), (400 if errors else 200)
