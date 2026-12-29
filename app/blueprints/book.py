"""Booking a class: pick the course and seats, name each attendee, pay on Stripe.

    GET  /book/<class id>?seats=N   the form (one row per seat)
    POST /book/<class id>           hold the seats, then off to Stripe Checkout
    GET  /book/done?order=…         back from Stripe: booked (or "confirming…"), with "Bring a friend"
    GET  /book/cancelled?order=…    left Stripe without paying: seats freed at once
    GET/POST /book/<class id>/friend?order=…   add a friend's seat to a booking already paid

The form also asks the booking questions and offers the add-ons staff set up
(app/booking_setup.py), and "Bring a friend": one more seat for a friend,
priced with the bring-a-friend discount (Business settings). Seats are held
only when the customer presses Continue to payment, never before.

Booking needs an account: anyone not signed in is sent to sign in (email and
password, Google or Microsoft) or create an account, and comes straight back
to the class they picked. The order is saved to that account
(orders.buyer_user_id), so it shows on their dashboard; the confirmation goes
to the account's email. Only public class details are shown (never access
codes or contacts).

Only student accounts book. Each account has one role, so an instructor or
staff member who wants to take a class books it with a separate student
account (another email); an account still waiting for an admin to give it a
role can't book either.
"""

from __future__ import annotations
import uuid

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for

from .. import auth, booking_setup, db
from ..integrations import checkout

bp = Blueprint("book", __name__, url_prefix="/book")


def _not_a_student(user):
    """The page to show instead of booking, for a signed-in account that isn't a student account (None if it is)."""
    if user is None or ("self.book" in user.permissions and not user.is_staff and not user.has_role("instructor")):
        return None
    if user.is_staff or user.has_role("instructor"):
        message = ("Your account is for your work, so it can't book classes. To take a class yourself, sign out and "
                   "book with a separate student account, using another email address.")
    else:
        message = ("Your account can't book classes yet. To take a class, sign out and book with a student "
                   "account, using another email address.")
    return render_template("errors/error.html", code=403, title="Use a student account to book",
                           message=message), 403


def _base_url() -> str:
    configured = current_app.config.get("PUBLIC_BASE_URL", "")
    if configured and "localhost" not in configured:
        return configured.rstrip("/")
    return request.url_root.rstrip("/")


def _seats_arg(raw: str | None, seats_left: int) -> int:
    try:
        n = int(raw or 1)
    except ValueError:
        n = 1
    return max(1, min(n, checkout.MAX_SEATS_PER_ORDER, max(seats_left, 1)))


def _sign_in_first():
    """Not signed in: off to sign in, then straight back to this class (same seats and course)."""
    back = request.full_path.rstrip("?") if request.method == "GET" else \
        url_for("book.form", public_id=request.view_args["public_id"])
    return redirect(url_for("account.sign_in", next=back))


def _buyer(user: auth.CurrentUser, f=None) -> dict:
    first, _, last = (user.display_name or "").partition(" ")
    f = f or {}
    return {"first_name": (f.get("buyer_first_name") or first).strip(),
            "last_name": (f.get("buyer_last_name") or last).strip(),
            "email": user.email.lower(), "phone": (f.get("buyer_phone") or "").strip()}


def _birth_date(f, key: str, who: str, extras: dict):
    """(date or None, error): the seat's birth date when registration asks for it (require_birth_date, 0026)."""
    if not extras["ask_birth_date"]:
        return None, None
    from datetime import date
    raw = (f.get(key) or "").strip()
    try:
        d = date.fromisoformat(raw)
    except ValueError:
        return None, f"{who}: enter the date of birth."
    today = date.today()
    if d > today or d.year < today.year - 110:
        return None, f"{who}: check the date of birth."
    return d, None


def _extras(s: dict) -> dict:
    """What the form asks and offers for this class: questions, add-ons, bring a friend, birth dates."""
    baf = booking_setup.bring_a_friend_for(s)
    from .. import virtual
    online = virtual.is_virtual(s)
    return {"virtual": online, "kits": virtual.kits_for(s["offers"]) if online else {},
            "kit_ok": online and virtual.can_ship_kit(s["starts_at"]), "kit_days": virtual.kit_days() if online else 0,
            "questions": booking_setup.questions_for(s), "addons": booking_setup.addons_for(s),
            "ask_birth_date": bool(booking_setup.setting("require_birth_date", False)),
            "friend": baf, "friend_prices": {o["id"]: booking_setup.friend_price(o["price_cents"])
                                             for o in s["offers"]}}


def _render(s: dict, *, seats: int, form, buyer: dict, error: str | None, product_id, status: int = 200,
            wl_form=None, wl_error: str | None = None):
    from .. import waitlist
    from ..features import replacing_enrollware
    extras = _extras(s)
    ship_on = (replacing_enrollware() and any(a.get("ships") for a in extras["addons"]["seat"] + extras["addons"]["booking"])) \
        or bool(extras["virtual"] and extras["kit_ok"] and extras["kits"])
    return render_template("public/book.html", s=s, seats=seats, form=form, buyer=buyer, error=error,
                           ship_on=ship_on, card_note=replacing_enrollware(),
                           product_id=product_id, online=checkout.online_booking(),
                           testing=checkout.test_checkout(), wait=waitlist.terms(s), wl_form=wl_form or {},
                           wl_error=wl_error, **extras), status


@bp.get("/<public_id>")
def form(public_id: str):
    s = checkout.bookable_session(public_id)
    if not s:
        abort(404)
    user = auth.current_user()
    online = checkout.online_booking()
    if user is None and s["on_sale"] and s["seats_left"] > 0 and online:
        return _sign_in_first()                  # a full or closed class is shown to anyone
    refused = _not_a_student(user)
    if refused:
        return refused
    seats = _seats_arg(request.args.get("seats"), s["seats_left"])
    return _render(s, seats=seats, form={}, buyer=_buyer(user) if user else {}, error=None,
                   product_id=request.args.get("product", type=int))


def _attendee(f, i: int, who: str, extras: dict, *, friend: bool = False) -> tuple[checkout.Person | None, str | None]:
    """Seat i's person from the form (a{i}_first, a{i}_last, a{i}_email, answers, add-ons)."""
    first, last = f.get(f"a{i}_first", "").strip(), f.get(f"a{i}_last", "").strip()
    email = f.get(f"a{i}_email", "").strip().lower()
    if not (first and last and checkout.EMAIL.match(email)):
        return None, f"{who}: enter {'your friend' if friend else 'the attendee'}'s first name, last name and email."
    person = checkout.Person(first, last, email, is_friend=friend)
    person.birth_date, error = _birth_date(f, f"a{i}_dob", who, extras)
    if error:
        return None, error
    person.answers, error = booking_setup.read_answers(f, extras["questions"]["attendee"], f"a{i}", who)
    person.addon_ids = booking_setup.read_addons(f, extras["addons"]["seat"], f"a{i}")
    person.virtual_kit = f.get(f"a{i}_kit") or None
    person.addon_classes = _addon_classes(f, extras, f"a{i}", person.addon_ids)
    return person, error


def _addon_classes(f, extras: dict, suffix: str, addon_ids: list[int]) -> dict[int, str]:
    """The virtual class picked with each add-on that comes with one (0033)."""
    return {a["id"]: f.get(f"addon{a['id']}_{suffix}_class", "") for a in extras["addons"]["seat"]
            if a.get("books_virtual_course") and a["id"] in addon_ids}


@bp.post("/<public_id>")
def submit(public_id: str):
    s = checkout.bookable_session(public_id)
    if not s:
        abort(404)
    user = auth.current_user()
    if user is None:
        return _sign_in_first()
    refused = _not_a_student(user)
    if refused:
        return refused
    f = request.form
    extras = _extras(s)
    seats = _seats_arg(f.get("seats"), checkout.MAX_SEATS_PER_ORDER)
    buyer = _buyer(user, f)
    error = None
    attendees: list[checkout.Person] = []
    booking_answers: dict[int, str] = {}
    phone = checkout.normalise_phone(buyer["phone"])
    if not (buyer["first_name"] and buyer["last_name"]):
        error = "Enter your first and last name."
    elif phone == "":
        error = "Enter a valid phone number, or leave it blank."
    else:
        me = checkout.Person(buyer["first_name"], buyer["last_name"], buyer["email"], phone or None)
        for i in range(seats):
            if i == 0 and f.get("buyer_attends", "yes") == "yes":
                me.birth_date, error = _birth_date(f, "a0_dob", "You", extras)
                if error:
                    break
                me.answers, error = booking_setup.read_answers(f, extras["questions"]["attendee"], "a0", "You")
                me.addon_ids = booking_setup.read_addons(f, extras["addons"]["seat"], "a0")
                me.virtual_kit = f.get("a0_kit") or None
                me.addon_classes = _addon_classes(f, extras, "a0", me.addon_ids)
                attendees.append(me)
            else:
                person, error = _attendee(f, i, f"Seat {i + 1}", extras)
                if person:
                    attendees.append(person)
            if error:
                break
        if not error and f.get("bring_friend") == "yes" and extras["friend"]["enabled"]:
            friend, error = _attendee(f, seats, "Your friend", extras, friend=True)
            if friend:
                attendees.append(friend)
        if not error:
            booking_answers, error = booking_setup.read_answers(f, extras["questions"]["booking"], "b",
                                                                "About this booking")
    product_id = f.get("product_id", type=int)
    ship_to = None
    booking_addon_ids = booking_setup.read_addons(f, extras["addons"]["booking"], "b")
    if not error:
        from .. import replacing
        from ..features import replacing_enrollware
        shipped = {a["id"] for a in extras["addons"]["seat"] + extras["addons"]["booking"] if a.get("ships")}
        if replacing_enrollware() and (shipped & {aid for a in attendees for aid in a.addon_ids}
                                       or shipped & set(booking_addon_ids)) \
                or any(a.virtual_kit == "bought" for a in attendees):         # 0033: a virtual kit ships
            try:
                ship_to = replacing.read_address(f)
            except replacing.ReplacingError as exc:
                error = f"Where to send the kit: {exc}"
    if not error:
        try:
            url = checkout.start(session_public_id=public_id, product_id=product_id or 0, buyer=me,
                                 attendees=attendees, base_url=_base_url(), buyer_user_id=user.id,
                                 client_ip=request.remote_addr, user_agent=request.headers.get("User-Agent"),
                                 booking_answers=booking_answers, booking_addon_ids=booking_addon_ids,
                                 ship_to=ship_to, credit_code=f.get("credit_code", ""))
            return redirect(url, code=303)
        except checkout.BookingError as exc:
            error = str(exc)
            s = checkout.bookable_session(public_id)
    return _render(s, seats=seats, form=f, buyer=buyer, error=error, product_id=product_id, status=400)


def _parent_order(order_public_id: str, s: dict) -> dict | None:
    """The signed-in customer's own paid booking of this class (to add a friend to)."""
    user = auth.current_user()
    if not checkout._is_uuid(order_public_id):
        return None
    return db.fetch_one("""
        SELECT o.id, o.public_id, o.buyer_first_name
          FROM orders o
         WHERE o.public_id = CAST(:p AS uuid) AND o.buyer_user_id = :u AND o.status IN ('paid', 'awaiting_payment')
           AND EXISTS (SELECT 1 FROM registrations r WHERE r.order_id = o.id AND r.session_id = :s
                          AND r.status IN ('confirmed', 'awaiting_payment'))
    """, p=order_public_id, u=user.id, s=s["id"])


@bp.route("/<public_id>/friend", methods=["GET", "POST"])
def friend(public_id: str):
    """Bring a friend after paying: one seat for a friend in the same class, as its own payment."""
    s = checkout.bookable_session(public_id)
    if not s:
        abort(404)
    user = auth.current_user()
    if user is None:
        return redirect(url_for("account.sign_in", next=request.full_path.rstrip("?")))
    refused = _not_a_student(user)
    if refused:
        return refused
    order_id = request.values.get("order", "")
    parent = _parent_order(order_id, s)
    if parent is None:
        abort(404)
    extras = _extras(s)
    open_ = s["on_sale"] and s["seats_left"] > 0 and extras["friend"]["enabled"] and checkout.online_booking()
    error = None
    f = request.form if request.method == "POST" else {}
    product_id = f.get("product_id", type=int) if f else request.args.get("product", type=int)
    if request.method == "POST" and open_:
        person, error = _attendee(f, 0, "Your friend", extras, friend=True)
        if not error:
            buyer = _buyer(user)
            me = checkout.Person(buyer["first_name"] or user.display_name, buyer["last_name"] or "-", buyer["email"])
            try:
                url = checkout.start(session_public_id=public_id, product_id=product_id or 0, buyer=me,
                                     attendees=[person], base_url=_base_url(), buyer_user_id=user.id,
                                     client_ip=request.remote_addr, user_agent=request.headers.get("User-Agent"),
                                     parent_order_id=parent["id"])
                return redirect(url, code=303)
            except checkout.BookingError as exc:
                error = str(exc)
                s = checkout.bookable_session(public_id)
    return render_template("public/book_friend.html", s=s, parent=parent, form=f, error=error, open=open_,
                           product_id=product_id, testing=checkout.test_checkout(), **extras), \
        (400 if error else 200)


@bp.get("/done")
def done():
    order = checkout.order_summary(request.args.get("order", ""))
    if not order:
        back = _seatless_order_return(request.args.get("order", ""))
        if back:
            return back
        abort(404)
    user = auth.current_user()
    if order["buyer_user_id"] and (user is None or user.id != order["buyer_user_id"]):
        if user is None:                     # e.g. the session ended while they were paying
            return redirect(url_for("account.sign_in", next=request.full_path.rstrip("?")))
        abort(404)                           # someone else's booking
    s = checkout.bookable_session(str(order["session_public_id"]))
    friend = booking_setup.bring_a_friend_for(s)
    can_bring_friend = bool(friend["enabled"] and s and s["on_sale"] and s["seats_left"] > 0
                            and order["status"] == "paid" and order["seats_confirmed"] > 0)
    from .. import virtual
    join = virtual.join_info(order["session_id"]) if order.get("delivery_mode") == "virtual" and \
        order["status"] == "paid" else None
    return render_template("public/book_done.html", order=order, friend=friend, can_bring_friend=can_bring_friend,
                           join=join,
                           friend_prices={o["id"]: booking_setup.friend_price(o["price_cents"])
                                          for o in (s["offers"] if s else [])}, s=s)


def _seatless_order_return(order_public_id: str):
    """12/29: add-ons bought after booking, and a class change's price difference, are orders with no seat of their
    own, so the confirmation above can't show them (it gave 'Page not found'). Back to the booking they belong to."""
    try:
        uuid.UUID(str(order_public_id))
    except ValueError:
        return None
    row = db.fetch_one("""
        SELECT o.id, o.status, o.buyer_user_id, o.channel,
               coalesce((SELECT r.public_id FROM order_addons oa JOIN registrations r ON r.id = oa.registration_id
                          WHERE oa.order_id = o.id ORDER BY oa.id LIMIT 1),
                        (SELECT r.public_id FROM registration_transfers t JOIN registrations r ON r.id = t.registration_id
                          WHERE t.settlement_order_id = o.id ORDER BY t.id DESC LIMIT 1)) AS booking,
               (SELECT string_agg(oa.name, ', ' ORDER BY oa.id) FROM order_addons oa WHERE oa.order_id = o.id) AS items
          FROM orders o WHERE o.public_id = CAST(:p AS uuid)
    """, p=str(order_public_id))
    if not row or not row["booking"]:
        return None
    user = auth.current_user()
    if user is None:
        return redirect(url_for("account.sign_in", next=request.full_path.rstrip("?")))
    if row["status"] == "paid":
        flash(f"Added to your booking: {row['items']}." if row["items"] else "Paid: your class change is done.", "ok")
    else:
        flash("Thanks: your payment is being confirmed. It shows here in a minute; refresh if it doesn't.", "ok")
    if row["buyer_user_id"] and row["buyer_user_id"] != user.id and not user.is_staff:
        return redirect(url_for("me.home"))
    return redirect(url_for("me.booking", public_id=row["booking"]))


@bp.get("/cancelled")
def cancelled():
    order_id = request.args.get("order", "")
    checkout.cancel_by_customer(order_id)
    order = checkout.order_summary(order_id)
    return render_template("public/book_cancelled.html", order=order)
