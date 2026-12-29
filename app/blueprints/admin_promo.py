"""Superadmin > Payments > Promo codes (0040): one list of SC-, BC- and DC- codes; make one (pick the kind first),
change its end date, stop it, add paid business seats, and see its change history. Customer service does the same
from the NBC Ops Hub through /api/v1/promo-codes. Needs 'promo_code.manage'."""

from __future__ import annotations

from datetime import date

from flask import abort, flash, redirect, render_template, request, url_for

from .. import areas, auth, corporate, db, promo_codes, selfservice
from .admin import bp

PERMISSION = "promo_code.manage"


def _day(raw: str | None) -> date | None:
    try:
        return date.fromisoformat((raw or "").strip())
    except ValueError:
        return None


def _int(raw: str | None):
    raw = (raw or "").strip()
    return int(raw) if raw.isdigit() else (None if raw == "" else raw)


def _cents(raw: str | None):
    raw = (raw or "").strip().lstrip("$")
    if not raw:
        return None
    try:
        return round(float(raw) * 100)
    except ValueError:
        return raw


def _ctx(**kw) -> dict:
    return {"tabs": areas.tabs_for(auth.current_user()), "kinds": promo_codes.KINDS,
            "courses": db.fetch_all("SELECT id, code, name FROM course_families ORDER BY name"), **kw}


@bp.get("/promo-codes")
@auth.permission_required(PERMISSION)
def promo_codes_page():
    kind = (request.args.get("kind") or "").upper()
    make = (request.args.get("make") or "").upper()
    return render_template("admin/promo_codes.html", **_ctx(
        rows=promo_codes.listing(request.args.get("q", ""), kind), q=request.args.get("q", ""), kind=kind,
        make=make if make in promo_codes.KINDS else "", today=date.today().isoformat()))


@bp.post("/promo-codes/new")
@auth.permission_required(PERMISSION)
def promo_codes_new():
    f = request.form
    kind = (f.get("kind") or "").upper()
    try:
        if kind == "DC":
            off = (f.get("off_kind") or "percent")
            made = promo_codes.create_discount(
                name=f.get("name", ""), percent_off=_int(f.get("amount")) if off == "percent" else None,
                amount_off_cents=_cents(f.get("amount")) if off == "dollars" else None,
                expires_on=_day(f.get("expires_on")), max_uses=_int(f.get("max_uses")),
                courses=f.getlist("courses"), reason=f.get("reason", ""),
                red_cross_match=f.get("red_cross_match") == "yes", proof=f.get("proof", ""))
            code = made["code"]
        elif kind == "SC":
            ref = (f.get("booking") or "").strip()
            reg = db.fetch_one("SELECT id FROM registrations WHERE CAST(public_id AS text) = lower(:r)", r=ref)
            if reg is None:
                raise promo_codes.PromoError("No booking with that reference. Copy it from the booking's page.")
            try:
                code = selfservice.to_credit(reg["id"], staff=True, note=f.get("reason", ""))["code"]
            except selfservice.SelfServiceError as exc:
                raise promo_codes.PromoError(str(exc)) from exc
            new_end = _day(f.get("expires_on"))
            if new_end:
                promo_codes.extend(code, new_end)
        elif kind == "BC":
            if not (f.get("payment_ref") or "").strip():
                raise promo_codes.PromoError("Business seats are made only once the company has paid: enter the "
                                             "invoice or receipt number.")
            try:
                code = corporate.create(company=f.get("company", ""), poc_email=f.get("poc_email", ""),
                                        poc_first_name=f.get("poc_first_name", ""), poc_last_name=f.get("poc_last_name", ""),
                                        seats=_int(f.get("seats")), expires_on=_day(f.get("expires_on")),
                                        course_codes=[c for c in f.getlist("courses") if c],
                                        note=f"{f.get('note', '').strip()} (paid: {f.get('payment_ref', '').strip()})".strip())["code"]
            except corporate.CorporateError as exc:
                raise promo_codes.PromoError(str(exc)) from exc
        else:
            raise promo_codes.PromoError("Pick the kind of code first.")
    except promo_codes.PromoError as exc:
        flash(str(exc), "error")
        return redirect(url_for("admin.promo_codes_page", make=kind))
    flash(f"{code} is ready.", "ok")
    return redirect(url_for("admin.promo_code_detail", code=code))


@bp.get("/promo-codes/<code>")
@auth.permission_required(PERMISSION)
def promo_code_detail(code: str):
    found = promo_codes.detail(code)
    if not found:
        abort(404)
    return render_template("admin/promo_code_detail.html", **_ctx(c=found, today=date.today().isoformat()))


@bp.post("/promo-codes/<code>/<action>")
@auth.permission_required(PERMISSION)
def promo_code_change(code: str, action: str):
    f = request.form
    try:
        if action == "end-date":
            promo_codes.extend(code, _day(f.get("expires_on")))
            flash("End date changed.", "ok")
        elif action == "stop":
            promo_codes.stop(code, f.get("why", ""))
            flash("Code stopped. What it already paid for stays.", "ok")
        elif action == "seats":
            promo_codes.add_business_seats(code, _int(f.get("add")), f.get("payment_ref", ""))
            flash("Seats added.", "ok")
        else:
            abort(404)
    except promo_codes.PromoError as exc:
        flash(str(exc), "error")
    return redirect(url_for("admin.promo_code_detail", code=selfservice.clean_code(code)))
