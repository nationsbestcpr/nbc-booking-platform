"""/api/v1 for what the Ops Hub used to do in Enrollware (migration 0014; app/replacing.py).

On the test site and local copies only for now: with the switch off (app/features.py) these answer 404, except the Red
Cross class numbers (on everywhere since 0026, Build checklist e11) and a dispute's evidence.
"""

from __future__ import annotations

from datetime import date, timedelta
from functools import wraps

from flask import request

from .. import auth, db, replacing
from ..features import OFF_MESSAGE, replacing_enrollware
from . import console
from .api import _day, bp, body, cents, in_city, needs, ok, refuse


def switched_on(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not replacing_enrollware():
            return refuse(404, OFF_MESSAGE)
        return view(*args, **kwargs)
    return wrapped


def _page() -> tuple[int, int]:
    return min(max(request.args.get("limit", 500, type=int), 1), 1000), max(request.args.get("after", 0, type=int), 0)


def _paged(rows: list[dict], lim: int):
    nxt = rows[-1]["seq"] if len(rows) == lim else None
    for r in rows:
        r.pop("seq", None)
    return ok(rows, count=len(rows), next=nxt)


def _session(public_id: str) -> dict | None:
    if not replacing._uuid(public_id):
        return None
    return db.fetch_one("SELECT id, metro_id, red_cross_class_numbers FROM sessions WHERE public_id = CAST(:p AS uuid)",
                        p=public_id)


# --- Red Cross class numbers ---------------------------------------------------------------------------------

@bp.put("/classes/<public_id>/red-cross-numbers")
@needs("class.red_cross_number")
def class_red_cross_numbers(public_id: str):
    """Set a class's Red Cross class number(s) (CLS): {"numbers": ["..."]} ([] clears them)."""
    s = _session(public_id)
    if s is None:
        return refuse(404, "No such class.")
    in_city("class.red_cross_number", s["metro_id"])
    try:
        numbers = replacing.clean_numbers(body().get("numbers"))
    except replacing.ReplacingError as exc:
        return refuse(400, str(exc))
    with db.transaction() as conn:
        changed = replacing.set_red_cross_numbers(conn, s["id"], numbers, auth.current_user().id)
    return ok({"class_id": public_id, "numbers": numbers, "changed": changed})


@bp.post("/red-cross-numbers")
@needs("class.red_cross_number")
def red_cross_numbers_bulk():
    """Many classes at once (the hub's nightly match against the Red Cross class list):
    {"classes": [{"class_id": "...", "numbers": ["..."]}, ...]} (up to 2000). Unknown classes are listed, not fatal."""
    items = body().get("classes")
    if not isinstance(items, list) or not items or len(items) > 2000:
        return refuse(400, "Send classes: a list of {class_id, numbers} (up to 2000).")
    user = auth.current_user()
    changed, unknown, refused, problems = 0, [], [], []
    with db.transaction() as conn:
        for it in items:
            cid = str((it or {}).get("class_id") or "")
            s = _session(cid)
            if s is None:
                unknown.append(cid)
                continue
            if not user.can("class.red_cross_number", s["metro_id"]):
                refused.append(cid)
                continue
            try:
                numbers = replacing.clean_numbers(it.get("numbers"))
            except replacing.ReplacingError as exc:
                problems.append({"class_id": cid, "problem": str(exc)})
                continue
            changed += replacing.set_red_cross_numbers(conn, s["id"], numbers, user.id)
    return ok({"changed": changed, "unknown": unknown, "not_your_city": refused, "problems": problems})


# --- Kits that ship -------------------------------------------------------------------------------------------

@bp.get("/shipments")
@needs("student.view")
@switched_on
def shipments_list():
    """Kits and supplies to post: status to_ship (default) | shipped | all, with the address, the item, the booking and
    the class. Paged (limit, after)."""
    status = request.args.get("status", "to_ship")
    if status not in ("to_ship", "shipped", "all"):
        return refuse(400, "status is to_ship, shipped or all.")
    lim, after = _page()
    return _paged(replacing.shipments(auth.current_user().id, status, lim, after), lim)


@bp.post("/shipments/<int:shipment_id>/shipped")
@needs("shipping.manage")
@switched_on
def shipment_shipped(shipment_id: int):
    """It went: {"tracking_number": "...", "carrier": "USPS", "shipped_on": "YYYY-MM-DD" (default today)}."""
    b = body()
    try:
        return ok(replacing.mark_shipped(shipment_id, str(b.get("carrier") or ""), str(b.get("tracking_number") or ""),
                                         b.get("shipped_on")))
    except PermissionError as exc:
        return refuse(403, str(exc))
    except replacing.ReplacingError as exc:
        return refuse(400, str(exc))


@bp.post("/shipments/<int:shipment_id>/address")
@needs("shipping.manage")
@switched_on
def shipment_address(shipment_id: int):
    """Fix the address before it goes: {"ship_name", "ship_line1", "ship_line2", "ship_city", "ship_state", "ship_zip"}."""
    try:
        return ok(replacing.change_address(shipment_id, replacing.read_address(body())))
    except PermissionError as exc:
        return refuse(403, str(exc))
    except replacing.ReplacingError as exc:
        return refuse(400, str(exc))


# --- The saved card ------------------------------------------------------------------------------------------

@bp.post("/bookings/<public_id>/charge-saved-card")
@needs("payment.charge_saved_card")
@switched_on
def booking_charge_saved_card(public_id: str):
    """Charge the card saved at checkout for what the booking still owes (a class change's price difference, or its
    own unpaid order): {"order": <order id from the booking, optional>}. 402 when the card is refused."""
    r = console._booking_or_404(public_id)
    in_city("payment.charge_saved_card", r["metro_id"])
    target = body().get("order")
    if target is not None and not isinstance(target, int):
        return refuse(400, "order is the number of the order to pay (from the booking), or leave it out.")
    try:
        return ok(replacing.charge_saved_card(r, target), 201)
    except replacing.ReplacingError as exc:
        return refuse(402 if "refused" in str(exc) or "confirm" in str(exc) else 400, str(exc))


@bp.get("/bookings/<public_id>/saved-card")
@needs("payment.view")
@switched_on
def booking_saved_card(public_id: str):
    """Whether a card was saved for this booking (brand, last 4 and when), and what it could pay now."""
    r = console._booking_or_404(public_id)
    in_city("payment.view", r["metro_id"])
    card = replacing.saved_card(r["order_id"])
    return ok({"card": {"brand": card["saved_card_brand"], "last4": card["saved_card_last4"],
                        "saved_at": card["card_saved_at"]} if card else None,
               "can_pay": [{"order": d["id"], "what": d["what"], "due_cents": d["due_cents"]}
                           for d in replacing.open_charges(r)]})


# --- Card disputes -------------------------------------------------------------------------------------------

@bp.get("/disputes")
@needs("payment.view")
@switched_on
def disputes_list():
    """Card disputes (chargebacks) from Stripe: status open (default) | closed | all, each with its payment, buyer and
    bookings (class, attendance) for the evidence. Paged (limit, after)."""
    status = request.args.get("status", "open")
    if status not in ("open", "closed", "all"):
        return refuse(400, "status is open, closed or all.")
    lim, after = _page()
    return _paged(replacing.disputes(auth.current_user().id, status, lim, after), lim)


@bp.get("/disputes/<int:dispute_id>/evidence")
@needs("payment.view")
def dispute_evidence(dispute_id: int):
    """One dispute's evidence in one answer: the order, payments and refunds, the terms the buyer agreed to (when,
    IP, browser), and each seat's class, attendance, certificate, roster signature and moves."""
    found = replacing.dispute_evidence(auth.current_user().id, dispute_id)
    if found is None:
        return refuse(404, "No such dispute, or it's in a city you don't cover.")
    return ok(found)


# --- Extra pay for instructors -------------------------------------------------------------------------------

@bp.get("/feeds/pay")
@needs("pay.view_all")
@switched_on
def feed_pay():
    """Instructor pay: each class's pay record and every extra pay line, for classes (or lines added) between `from`
    and `to` (default the last 60 days to 30 days ahead). Paged (limit, after)."""
    a = request.args
    dfrom = _day(a.get("from")) or (date.today() - timedelta(days=60)).isoformat()
    dto = _day(a.get("to")) or (date.today() + timedelta(days=30)).isoformat()
    if dfrom > dto:
        return refuse(400, "from is after to.")
    lim, after = _page()
    rows = replacing.pay_feed(auth.current_user().id, dfrom, dto, lim, after)
    for r in rows:
        r.pop("metro_id", None)
    return _paged(rows, lim)


@bp.post("/pay-adjustments")
@needs("pay.adjust")
@switched_on
def pay_adjustment_add():
    """Extra pay for an instructor (the hub's Special Pay): {"instructor_id", "class_id" (optional), "kind"
    (extra_pay | travel | helper | correction | other), "amount_cents", "reason"}."""
    b = body()
    try:
        return ok(replacing.add_pay(str(b.get("instructor_id") or ""), b.get("class_id"), str(b.get("kind") or ""),
                                    cents(b.get("amount_cents")) if not isinstance(b.get("amount_cents"), int)
                                    else b["amount_cents"], str(b.get("reason") or "")), 201)
    except PermissionError as exc:
        return refuse(403, str(exc))
    except replacing.ReplacingError as exc:
        return refuse(400, str(exc))


@bp.post("/pay-adjustments/<int:adjustment_id>/<any(paid, void):status>")
@needs("pay.adjust")
@switched_on
def pay_adjustment_decide(adjustment_id: int, status: str):
    """Mark an extra pay line paid (it's in a pay run) or void."""
    try:
        return ok(replacing.decide_pay(adjustment_id, status))
    except PermissionError as exc:
        return refuse(403, str(exc))
    except replacing.ReplacingError as exc:
        return refuse(400, str(exc))
