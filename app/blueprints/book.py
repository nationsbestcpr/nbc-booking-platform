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


def _birth_date(f, key: str, who: str, extras: dict, *, optional: bool = False):
    """(date or None, error): the seat's birth date when registration asks for it (require_birth_date, 0026).
    optional: someone else's seat (12/30): they give it at their first sign-in if it's left empty here."""
    if not extras["ask_birth_date"]:
        return None, None
    from datetime import date
    raw = (f.get(key) or "").strip()
    if optional and not raw:
        return None, None
    try:
        d = date.fromisoformat(raw)
    except ValueError:
        return None, f"{who}: enter the date of birth."
    today = date.today()
    if d > today or d.year < today.year - 110:
        return None, f"{who}: check the date of birth."
    return d, None


def _terms(s: dict) -> dict:
    """The terms this class's buyer agrees to (policy_versions, 0035): Instructor Training has its own."""
    kind = "instructor_course_terms" if "instructor" in (s.get("course_name") or "").lower() else "booking_terms"
    row = db.fetch_one("""SELECT id, title FROM policy_versions WHERE kind = :k AND effective_from <= now()
                           ORDER BY effective_from DESC, id DESC LIMIT 1""", k=kind) or {}
    return {"id": row.get("id"), "title": row.get("title") or "Class terms",
            "slug": "instructor-training" if kind == "instructor_course_terms" else "class"}


def _booking_type(raw: str | None) -> str:
    return "business" if raw == "business" else "individual"


def _biz_min() -> int:
    try:
        return max(2, int(booking_setup.setting("business_booking_min_seats", 2)))
    except (TypeError, ValueError):
        return 2


def _biz_cap(s: dict) -> int:
    """Most seats a business can book online for this course (0043, 12/30 meeting: 9 for BLS, 12 for every other
    course); bigger groups are priced by the team."""
    bls = db.fetch_value("SELECT code = 'BLS' FROM course_families WHERE id = :f", f=s.get("course_family_id"))
    key, default = ("business_booking_max_seats_bls", 9) if bls else ("business_booking_max_seats", 12)
    try:
        return int(booking_setup.setting(key, default))
    except (TypeError, ValueError):
        return default


def _biz_max(s: dict, seats_left: int | None = None) -> int:
    """Most seats this business booking can take: the course's cap, the seats left, the order limit."""
    left = s["seats_left"] if seats_left is None else seats_left
    return max(_biz_min(), min(_biz_cap(s), checkout.MAX_SEATS_PER_ORDER, max(left, 1)))


def _friend_max(s: dict, btype: str, seats: int, extras: dict) -> int:
    """How many friends this booking may add (0039: one or two, individual bookings only)."""
    if btype != "individual" or not extras["friend"]["enabled"]:
        return 0
    try:
        most = int(booking_setup.setting("bring_a_friend_max_friends", 1))
    except (TypeError, ValueError):
        most = 1
    return max(0, min(most, s["seats_left"] - seats))


def _seats_for(btype: str, raw, s: dict, seats_left: int | None = None) -> int:
    if btype == "individual":
        return 1
    try:
        n = int(raw or _biz_min())
    except ValueError:
        n = _biz_min()
    return max(_biz_min(), min(n, _biz_max(s, seats_left)))


# 0041 (12/29 test review): what a student must have when they already own a virtual kit, by course.
KIT_ITEMS = {
    "A&P": ["Adult manikin", "Infant manikin", "AED trainer", "First aid supplies: roller bandage, gauze pad, gloves"],
    "Adult": ["Adult manikin", "AED trainer", "First aid supplies: roller bandage, gauze pad, gloves"],
    "First Aid": ["First aid supplies: roller bandage, gauze pad, gloves"],
}


def _extras(s: dict, btype: str = "individual") -> dict:
    """What the form asks and offers for this class: questions, add-ons, bring a friend, birth dates."""
    baf = booking_setup.bring_a_friend_for(s)
    from .. import virtual
    online = virtual.is_virtual(s)
    supplies = db.fetch_one("SELECT id, name, description, price_cents FROM addons WHERE code = 'dispsup'") \
        if online else None
    return {"virtual": online, "kits": virtual.kits_for(s["offers"]) if online else {},
            "kit_ok": online and virtual.can_ship_kit(s["starts_at"]), "kit_days": virtual.kit_days() if online else 0,
            "kit_items": {o["id"]: KIT_ITEMS.get(o.get("short_name") or "", KIT_ITEMS["A&P"]) for o in s["offers"]}
            if online else {}, "supplies": supplies,
            **_questions(s, btype), "addons": booking_setup.addons_for(s),
            # 0043 (12/30 meeting): no date of birth on any registration form; each student gives their birth month
            # and year once, when they set up their account (app/account_setup.py).
            "ask_birth_date": False,
            "friend": baf, "friend_prices": {o["id"]: booking_setup.friend_price(o["price_cents"])
                                             for o in s["offers"]}}


def _questions(s: dict, btype: str) -> dict:
    """The registration questions, and on a business booking the certificate copy question taken out (0043, 12/30
    meeting): the employer is recorded as a certificate recipient for every student they register, and those
    students aren't asked. -> {"questions": {...}, "copy_question": the question or None}."""
    q = booking_setup.questions_for(s)
    copy_q = next((x for x in q["attendee"] + q["booking"] if x.get("follow_up") == "contact"), None)
    if btype == "business" and copy_q:
        q = {k: [x for x in v if x["id"] != copy_q["id"]] for k, v in q.items()}
    return {"questions": q, "copy_question": copy_q if btype == "business" else None}


def _employer_copy(extras: dict, buyer: dict, business: dict | None, people: list) -> None:
    """A business booking: every student's certificate copy goes to the person who registered them."""
    q = extras.get("copy_question")
    if not q:
        return
    who = f"{buyer['first_name']} {buyer['last_name']}".strip()
    if business and business.get("name"):
        who = f"{who}, {business['name']}"
    for p in people:
        p.answers = {**(p.answers or {}), q["id"]: f"Yes: {who} <{buyer['email']}>"}


def _error_step(error: str | None) -> int:
    """Which step of the booking page an error belongs to (0041: the page is in steps)."""
    if not error:
        return 0
    e = error.lower()
    if "terms" in e or "online learning" in e:
        return 5
    if "kit" in e or "supplies" in e or "add-on" in e or "code" in e or "credit" in e or "virtual class" in e:
        return 4
    if e.startswith("seat ") or "attendee" in e or "date of birth" in e or "email address" in e or "own email" in e:
        return 3
    if "seats" in e and "left" in e or "course" in e and "choose" in e:
        return 1
    return 2


def _last_address(user_id: int | None) -> dict:
    """The mailing address from this customer's last booking, to start the form with."""
    if not user_id:
        return {}
    return db.fetch_one("""SELECT mail_line1, mail_line2, mail_city, mail_state, mail_zip FROM orders
                            WHERE buyer_user_id = :u AND mail_line1 IS NOT NULL ORDER BY id DESC LIMIT 1""",
                        u=user_id) or {}


def _render(s: dict, *, seats: int, form, buyer: dict, error: str | None, product_id, status: int = 200,
            wl_form=None, wl_error: str | None = None, btype: str = "individual"):
    from .. import waitlist
    from ..features import replacing_enrollware
    extras = _extras(s, btype)
    user = auth.current_user()
    mail = form if form else {f"mail_{k[5:]}": v for k, v in _last_address(user.id if user else None).items()}
    return render_template("public/book.html", s=s, seats=seats, form=form, buyer=buyer, error=error,
                           error_step=_error_step(error or wl_error), mail=mail, biz_max=_biz_max(s), biz_cap=_biz_cap(s),
                           card_note=replacing_enrollware(),
                           product_id=product_id, online=checkout.online_booking(),
                           testing=checkout.test_checkout(), wait=waitlist.terms(s), wl_form=wl_form or {},
                           wl_error=wl_error, btype=btype, biz_min=_biz_min(),
                           friend_max=_friend_max(s, btype, seats, extras), terms=_terms(s),
                           tiers=booking_setup.business_tiers(), tier_label=booking_setup.tier_label,
                           seat_prices={o["id"]: (booking_setup.business_price(o["price_cents"], seats)[0]
                                                  if btype == "business" else o["price_cents"])
                                        for o in s.get("offers") or []}, **extras), status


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
    btype = _booking_type(request.args.get("as"))
    if btype == "business" and s["seats_left"] < _biz_min():
        btype = "individual"
    seats = _seats_for(btype, request.args.get("seats"), s)
    return _render(s, seats=seats, form={}, buyer=_buyer(user) if user else {}, error=None,
                   product_id=request.args.get("product", type=int), btype=btype)


def _attendee(f, i: int, who: str, extras: dict, *, friend: bool = False) -> tuple[checkout.Person | None, str | None]:
    """Seat i's person from the form (a{i}_first, a{i}_last, a{i}_email, answers, add-ons)."""
    first, last = f.get(f"a{i}_first", "").strip(), f.get(f"a{i}_last", "").strip()
    email = f.get(f"a{i}_email", "").strip().lower()
    if not (first and last and checkout.EMAIL.match(email)):
        return None, f"{who}: enter {'your friend' if friend else 'the attendee'}'s first name, last name and email."
    person = checkout.Person(first, last, email, is_friend=friend)
    # 0043 (12/30 meeting): a phone number for every attendee, extra seats and friends included. No date of birth:
    # they give their birth month and year when they set up their account.
    raw_phone = f.get(f"a{i}_phone", "").strip()
    phone = checkout.normalise_phone(raw_phone) if raw_phone else None
    if not phone:
        return None, (f"{who}: enter {'your friend' if friend else 'the attendee'}'s phone number."
                      if not raw_phone else f"{who}: check the phone number.")
    person.phone_e164 = phone
    error = _kit_choice(f, i, who, extras, person)
    if error:
        return None, error
    # A friend answers the registration questions themselves when they set up their account (12/30 meeting).
    person.answers, error = ({}, None) if friend else booking_setup.read_answers(
        f, extras["questions"]["attendee"], f"a{i}", who, optional=True)
    person.addon_ids = booking_setup.read_addons(f, extras["addons"]["seat"], f"a{i}")
    person.addon_classes = _addon_classes(f, extras, f"a{i}", person.addon_ids)
    return person, error


def _kit_choice(f, i: int, who: str, extras: dict, person) -> str | None:
    """A virtual class's kit (0041): buy one, or say you have one and tick that you have every item; the disposable
    first aid supplies are picked by default, and leaving them out needs a tick that you have your own."""
    if not extras["virtual"]:
        person.virtual_kit, person.supplies = None, False
        return None
    kit = f.get(f"a{i}_kit") or None
    if kit not in ("bought", "own"):
        return f"{who}: choose whether to purchase a virtual training kit or use one you have."
    if kit == "own" and f.get(f"a{i}_kit_have") != "yes":
        return f"{who}: tick that you have every item the virtual class needs."
    person.virtual_kit = kit
    person.supplies = bool(extras["kit_ok"] and extras["supplies"]) and f.get(f"a{i}_supplies") == "yes"
    if extras["supplies"] and not person.supplies and f.get(f"a{i}_supplies_ack") != "yes":
        return f"{who}: tick that you'll have your own first aid supplies, or add the supplies."
    return None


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
    btype = _booking_type(f.get("booking_type"))
    extras = _extras(s, btype)
    seats = _seats_for(btype, f.get("seats"), s, checkout.MAX_SEATS_PER_ORDER)
    buyer = _buyer(user, f)
    business = None
    mailing = None
    error = None
    attendees: list[checkout.Person] = []
    booking_answers: dict[int, str] = {}
    phone = checkout.normalise_phone(buyer["phone"])
    me = checkout.Person(buyer["first_name"], buyer["last_name"], buyer["email"], phone or None)
    if not (buyer["first_name"] and buyer["last_name"]):
        error = "Enter your first and last name."
    elif not phone:
        error = "Enter your mobile phone number."
    if not error:
        # 0041: a mailing address on every booking (laminated cards are mailed there; a virtual kit ships there).
        from .. import replacing
        try:
            mailing = replacing.read_address({"ship_name": f"{buyer['first_name']} {buyer['last_name']}",
                                              **{f"ship_{k}": f.get(f"mail_{k}", "") for k in
                                                 ("line1", "line2", "city", "state", "zip")}})
        except replacing.ReplacingError as exc:
            error = "Your mailing address: " + str(exc).replace("who the kit goes to, ", "")
    if not error and btype == "business":
        if not (f.get("business_name") or "").strip():
            error = "Enter your business's name."
        elif f.get("business_employees") not in ("1-10", "11-50", "51-200", "201-500", "500+"):
            error = "Pick how many employees your business has."
        else:
            site = (f.get("business_website") or "").strip()[:300] or None
            business = {"name": f.get("business_name", "").strip()[:200], "website": site,
                        "employees": f.get("business_employees")}
    if not error:
        booking_answers, error = booking_setup.read_answers(f, extras["questions"]["booking"], "b",
                                                            "Registration questions")
    if not error:
        for i in range(seats):
            if i == 0 and f.get("buyer_attends", "yes") == "yes":
                me.answers, error = booking_setup.read_answers(f, extras["questions"]["attendee"], "a0", "You")
                if not error:
                    me.addon_ids = booking_setup.read_addons(f, extras["addons"]["seat"], "a0")
                    me.addon_classes = _addon_classes(f, extras, "a0", me.addon_ids)
                    error = _kit_choice(f, 0, "You", extras, me)
                if not error:
                    attendees.append(me)
            else:
                person, error = _attendee(f, i, "Seat 1 (the person attending)" if i == 0 else f"Seat {i + 1}",
                                          extras)
                if person:
                    attendees.append(person)
            if error:
                break
    if not error and btype == "business":
        _employer_copy(extras, buyer, business, attendees)
    if not error and f.get("agree_terms") != "yes":
        error = "Read and agree to the terms to book."
    elif not error and (s.get("delivery_mode") == "blended" or extras["virtual"]) and f.get("agree_online") != "yes":
        error = "Confirm you'll complete the online learning before class."
    product_id = f.get("product_id", type=int)
    booking_addon_ids = booking_setup.read_addons(f, extras["addons"]["booking"], "b")
    if not error:
        try:
            url = checkout.start(session_public_id=public_id, product_id=product_id or 0, buyer=me,
                                 attendees=attendees, base_url=_base_url(), buyer_user_id=user.id,
                                 client_ip=request.remote_addr, user_agent=request.headers.get("User-Agent"),
                                 booking_answers=booking_answers, booking_addon_ids=booking_addon_ids,
                                 ship_to=mailing, mailing=mailing, credit_code=f.get("credit_code", ""),
                                 booking_type=btype, business=business, terms_version_id=_terms(s)["id"])
            return redirect(url, code=303)
        except checkout.BookingError as exc:
            error = str(exc)
            s = checkout.bookable_session(public_id)
    return _render(s, seats=seats, form=f, buyer=buyer, error=error, product_id=product_id, status=400, btype=btype)


@bp.post("/<public_id>/check-code")
def check_code(public_id: str):
    """The promo code box's Apply button (12/30): says at once whether a code works for this booking and how much it
    takes off, so the total shows it before paying. Only a preview: the code is checked again when they continue."""
    from .. import corporate, promo_codes, selfservice
    from ..integrations import stripe_api
    s = checkout.bookable_session(public_id)
    if not s or auth.current_user() is None:
        return {"ok": False, "message": "Sign in to use a promo code."}, 400
    j = request.form
    code = selfservice.clean_code(str(j.get("code", "")))
    if not code:
        return {"ok": False, "message": "Type the code first."}, 400

    def _int(k: str) -> int:
        try:
            return max(int(j.get(k) or 0), 0)
        except (TypeError, ValueError):
            return 0
    subtotal, seats, seat_price = _int("subtotal_cents"), max(_int("seats"), 1), _int("seat_price_cents")
    livemode = False if checkout.test_checkout() else stripe_api.is_live_key()
    try:
        if code.startswith("DC-"):
            c = promo_codes.discount_for_checkout(code, subtotal_cents=subtotal, course_family_id=s["course_family_id"],
                                                  livemode=livemode)
            label = "Discount"
        elif corporate.is_corporate(code):
            c = corporate.for_checkout(code, course_family_id=s["course_family_id"], seats=seats,
                                       price_cents=seat_price, livemode=livemode)
            label = "Company seats"
        else:
            c = selfservice.credit_for_checkout(code, subtotal, livemode=livemode)
            label = "Credit"
    except (selfservice.SelfServiceError, corporate.CorporateError, promo_codes.PromoError) as exc:
        return {"ok": False, "message": str(exc)}, 200
    off = min(int(c.get("apply_cents") or 0), subtotal)
    return {"ok": True, "code": code, "off_cents": off, "label": f"{label} {code}",
            "message": f"{code} works: {off / 100:,.2f} off." if off else f"{code} works."}, 200


@bp.get("/terms/<kind>")
def terms(kind: str):
    """The terms a buyer agrees to at checkout (0039), from policy_versions."""
    want = {"class": "booking_terms", "instructor-training": "instructor_course_terms"}.get(kind)
    if not want:
        abort(404)
    row = db.fetch_one("""SELECT title, body_markdown, version FROM policy_versions WHERE kind = :k
                            AND effective_from <= now() ORDER BY effective_from DESC, id DESC LIMIT 1""", k=want)
    if not row:
        abort(404)
    import re
    from markupsafe import Markup, escape
    paras = [p.strip() for p in (row["body_markdown"] or "").split("\n\n") if p.strip()]
    body = Markup("").join(Markup("<p>{}</p>").format(Markup(re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>",
                                                                       str(escape(p)))))
                           for p in paras)
    return render_template("public/terms.html", t=row, body=body)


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


def _friends_so_far(order_public_id: str) -> int:
    """Friends already booked on this order and the orders added to it."""
    return db.fetch_value("""
        SELECT count(*) FROM registrations r JOIN orders o ON o.id = r.order_id
         WHERE r.is_bring_a_friend AND r.status IN ('confirmed', 'awaiting_payment', 'pending')
           AND (o.public_id = CAST(:p AS uuid) OR o.parent_order_id = (SELECT id FROM orders WHERE public_id = CAST(:p AS uuid)))
    """, p=str(order_public_id)) or 0


def _friends_allowed() -> int:
    most = booking_setup.setting("bring_a_friend_max_friends", 1)
    return int(most) if isinstance(most, (int, float)) else 1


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
    left = max(_friends_allowed() - _friends_so_far(parent["public_id"]), 0)
    room = min(left, max(s["seats_left"], 0))
    open_ = s["on_sale"] and room > 0 and extras["friend"]["enabled"] and checkout.online_booking()
    error = None
    f = request.form if request.method == "POST" else {}
    product_id = f.get("product_id", type=int) if f else request.args.get("product", type=int)
    if request.method == "POST" and open_:
        try:
            wanted = min(max(int(f.get("friends") or 1), 1), room)
        except ValueError:
            wanted = 1
        people = []
        for k in range(wanted):
            person, error = _attendee(f, k, f"Friend {k + 1}" if wanted > 1 else "Your friend", extras, friend=True)
            if error:
                break
            people.append(person)
        if not error:
            buyer = _buyer(user)
            me = checkout.Person(buyer["first_name"] or user.display_name, buyer["last_name"] or "-", buyer["email"])
            try:
                url = checkout.start(session_public_id=public_id, product_id=product_id or 0, buyer=me,
                                     attendees=people, base_url=_base_url(), buyer_user_id=user.id,
                                     client_ip=request.remote_addr, user_agent=request.headers.get("User-Agent"),
                                     parent_order_id=parent["id"])
                return redirect(url, code=303)
            except checkout.BookingError as exc:
                error = str(exc)
                s = checkout.bookable_session(public_id)
    return render_template("public/book_friend.html", s=s, parent=parent, form=f, error=error, open=open_,
                           product_id=product_id, room=room, testing=checkout.test_checkout(), **extras), \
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
    friends_so_far = _friends_so_far(order["public_id"])
    most = _friends_allowed()
    can_bring_friend = bool(friend["enabled"] and s and s["on_sale"] and s["seats_left"] > 0
                            and order["status"] == "paid" and order["seats_confirmed"] > 0
                            and friends_so_far < most and order.get("booking_type", "individual") == "individual")
    from .. import virtual
    join = virtual.join_info(order["session_id"]) if order.get("delivery_mode") == "virtual" and \
        order["status"] == "paid" else None
    return render_template("public/book_done.html", order=order, friend=friend, can_bring_friend=can_bring_friend,
                           friends_left=max(most - friends_so_far, 0),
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
