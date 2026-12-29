"""The waiting list's public pages (launch hub 9c; saved card 12/21).

    POST /waitlist/join/<class id>       a full class's page (signed in, student account): join, then save a card
    GET  /waitlist/place/<place id>      your place: where you are, your card, update the card, leave the list
    POST /waitlist/place/<place id>/card save or replace the card (Stripe's page; nothing is charged)
    POST /waitlist/place/<place id>/leave leave the waiting list
    GET  /waitlist/joined?entry=…        the old address of the place's page
    GET  /waitlist/offer/<offer id>      a pay link (only places without a saved card get one): the held seat
    POST /waitlist/offer/<offer id>      pay for it (needs an account, like any booking)
"""

from __future__ import annotations

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for

from .. import auth, waitlist
from ..integrations import checkout

bp = Blueprint("waiting", __name__, url_prefix="/waitlist")


def _base_url() -> str:
    configured = current_app.config.get("PUBLIC_BASE_URL", "")
    if configured and "localhost" not in configured:
        return configured.rstrip("/")
    return request.url_root.rstrip("/")


def _people(f, user) -> list:
    """Everyone the place is for: the person joining (their account's email), then the others named on the form."""
    first, _, last = (user.display_name or "").partition(" ")
    people = [checkout.Person((f.get("wl_first") or first).strip(), (f.get("wl_last") or last).strip(),
                              user.email.lower())]
    for i in range(2, (f.get("wl_party", type=int) or 1) + 1):
        people.append(checkout.Person(f.get(f"wl{i}_first", "").strip(), f.get(f"wl{i}_last", "").strip(),
                                      f.get(f"wl{i}_email", "").strip().lower()))
    return people


@bp.post("/join/<public_id>")
def join(public_id: str):
    from .book import _buyer, _not_a_student, _render
    s = checkout.bookable_session(public_id)
    if not s:
        abort(404)
    user = auth.current_user()
    if user is None:
        return redirect(url_for("account.sign_in", next=url_for("book.form", public_id=public_id)))
    refused = _not_a_student(user)
    if refused:
        return refused
    f = request.form
    phone = checkout.normalise_phone(f.get("wl_phone"))
    try:
        if phone == "":
            raise waitlist.WaitlistError("Enter a valid mobile phone number.")
        if f.get("wl_agree") != "yes":
            raise waitlist.WaitlistError("Tick the box to agree that we charge your card if a seat opens for you.")
        entry = waitlist.join(public_id, people=_people(f, user), phone=phone,
                              product_id=f.get("wl_product", type=int) or 0, sms_consent=f.get("wl_sms") == "yes",
                              buyer_user_id=user.id, ip=request.remote_addr,
                              user_agent=request.headers.get("User-Agent"))
        url = waitlist.start_card_setup(entry["public_id"], _base_url())
    except waitlist.WaitlistError as exc:
        return _render(s, seats=1, form={}, buyer=_buyer(user), error=None, product_id=None,
                       status=400, wl_form=f, wl_error=str(exc))
    return redirect(url, code=303)


@bp.get("/joined")
def joined():
    entry_id = request.args.get("entry", "")
    if not checkout._is_uuid(entry_id):
        abort(404)
    return redirect(url_for("waiting.place_page", public_id=entry_id), code=301)


def _place_or_404(public_id: str) -> dict:
    e = waitlist.place(public_id)
    if not e:
        abort(404)
    return e


@bp.get("/place/<public_id>")
def place_page(public_id: str):
    e = _place_or_404(public_id)
    s = checkout.bookable_session(str(e["session_public_id"]))
    return render_template("public/waitlist_place.html", e=e, s=s, t=waitlist.terms(s) if s else None,
                           card_just_saved=request.args.get("card") == "saved")


@bp.post("/place/<public_id>/card")
def place_card(public_id: str):
    e = _place_or_404(public_id)
    try:
        return redirect(waitlist.start_card_setup(str(e["public_id"]), _base_url()), code=303)
    except waitlist.WaitlistError as exc:
        flash(str(exc), "error")
        return redirect(url_for("waiting.place_page", public_id=public_id))


@bp.route("/place/<public_id>/other-dates", methods=["GET", "POST"])
def place_move(public_id: str):
    """Move this place to another date without typing details or a card again (12/29)."""
    e = _place_or_404(public_id)
    error = None
    if request.method == "POST":
        try:
            done = waitlist.move(str(e["public_id"]), request.form.get("to", ""))
            if done["how"] == "wait":
                flash("Done: you're on the waiting list for the new date, with the same card. "
                      "You've left the old list.", "ok")
                return redirect(url_for("waiting.place_page", public_id=done["public_id"]))
            flash("Done: we charged your saved card and booked the new date. Your confirmation is on its way."
                  if done["booked"] else f"We couldn't book that date{': ' + done['problem'] if done.get('problem') else '.'} "
                  "Nothing was charged, and you're still on your original list.", "ok" if done["booked"] else "error")
            return redirect(url_for("waiting.place_page", public_id=public_id))
        except waitlist.WaitlistError as exc:
            error = str(exc)
    blocked = None
    try:
        got = waitlist.move_choices(str(e["public_id"]))
        options, blocked = got["options"], got["blocked"]
    except waitlist.WaitlistError as exc:
        options, error = [], error or str(exc)
    return render_template("public/waitlist_move.html", e=e, options=options, error=error, blocked=blocked)


@bp.post("/place/<public_id>/leave")
def place_leave(public_id: str):
    e = _place_or_404(public_id)
    try:
        waitlist.leave(str(e["public_id"]))
        flash("You've left the waiting list. Nothing will be charged.", "ok")
    except waitlist.WaitlistError as exc:
        flash(str(exc), "error")
    return redirect(url_for("waiting.place_page", public_id=public_id))


def _offer_or_404(offer_id: str) -> dict:
    o = waitlist.offer_for(offer_id)
    if not o:
        abort(404)
    return o


@bp.get("/offer/<offer_id>")
def offer(offer_id: str):
    o = _offer_or_404(offer_id)
    return render_template("public/waitlist_offer.html", o=o, form={}, error=None, testing=checkout.test_checkout())


@bp.post("/offer/<offer_id>")
def offer_pay(offer_id: str):
    o = _offer_or_404(offer_id)
    user = auth.current_user()
    if user is None:
        return redirect(url_for("account.sign_in", next=url_for("waiting.offer", offer_id=offer_id)))
    f = request.form
    error = None
    first, _, last = (user.display_name or "").partition(" ")
    buyer = checkout.Person((f.get("buyer_first") or first).strip(), (f.get("buyer_last") or last).strip(),
                            user.email.lower())
    attendees = [checkout.Person(o["first_name"], o["last_name"], o["email"], o["phone_e164"])]
    for i in range(1, o["seats"]):
        a_first, a_last = f.get(f"a{i}_first", "").strip(), f.get(f"a{i}_last", "").strip()
        email = f.get(f"a{i}_email", "").strip().lower()
        if not (a_first and a_last and checkout.EMAIL.match(email)):
            error = f"Seat {i + 1}: enter the person's first name, last name and their own email."
            break
        attendees.append(checkout.Person(a_first, a_last, email))
    if not error and not (buyer.first_name and buyer.last_name):
        error = "Enter your first and last name."
    if not error:
        try:
            url = waitlist.start_checkout(o, buyer=buyer, attendees=attendees, base=_base_url(),
                                          buyer_user_id=user.id, ip=request.remote_addr,
                                          user_agent=request.headers.get("User-Agent"))
            return redirect(url, code=303)
        except waitlist.WaitlistError as exc:
            error = str(exc)
            o = _offer_or_404(offer_id)
    return render_template("public/waitlist_offer.html", o=o, form=f, error=error,
                           testing=checkout.test_checkout()), 400
