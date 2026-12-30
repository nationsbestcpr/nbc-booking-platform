"""GHL (HighLevel): one contact per student, one opportunity per seat.

Secrets: GHL_API_TOKEN (a Private Integration token from the sub-account:
Settings -> Private Integrations, with contacts.write, contacts.readonly,
opportunities.write, opportunities.readonly) and GHL_LOCATION_ID (the
sub-account id; Sandbox 2 in staging, the NBC sub-account in production).
Optional GHL_PIPELINE_NAME (default "Community Class").

Every confirmed seat queues a "sync_registration" job (outbox). The job:
  1. upserts the attendee's contact (matched by email in GHL);
  2. creates the opportunity "YYYY-MM-DD | COURSE-DELIVERY | MARKET-City" in
     the Community Class pipeline at the stage for the seat's state (Pending
     for a booked seat), or moves the existing one if the state changed;
  3. saves the contact and opportunity ids on the engine's records.
It is safe to run twice: an opportunity already made for that seat (or one
with the same name on the same contact) is reused, never duplicated.

The engine drives the stage (never drag stages in GHL; the plan's golden
rule). Stage ids differ between Sandbox 2 and live, so they're data
(ghl_stage_map), loaded from GHL by name with "Load pipeline stages" on the
Integrations page or automatically on the first sync.

Tags (Business settings → "GHL tags"; GHL workflows start on them, e.g. the
emails sent from the NBC sub-account's templates):
  every attendee      nbc-student, nbc-course-<course>, nbc-city-<city>
  how they were booked nbc-booked-self, or nbc-booked-by-someone-else (+ nbc-bring-a-friend)
  add-ons on the seat nbc-addon-<code>
  the booker          nbc-booker (when they booked seats for other people)
  invitation          nbc-send-invite: added (after removing it) each time an invite
                      goes out; the workflow emails {{contact.nbc_invite_link}}.
Opportunity fields say who booked the seat (booked_by, booked_by_email,
booking_type), its add-ons, and answers to booking questions mapped to a field.

Instructors (instructor bids, 0013): the booking app sends no email itself. An
instructor's contact (name, email, phone; tag nbc-instructor) gets:
  nbc-instructor-open-classes   once a day, the classes newly open to them
                                ({{contact.nbc_open_classes}}, {{contact.nbc_portal_link}});
  nbc-instructor-class-awarded  the class they got ({{contact.nbc_awarded_class}}).
Both are re-added each time so the GHL workflow runs again. Nothing else about
instructors goes to GHL, and the old "Instructor" opportunity field stays empty.

GHL is only for messaging, and data goes one way: the engine sends GHL what
emails and texts need and never reads data back from it (looking up GHL's own
contact and opportunity ids so nothing is duplicated is the only read).
Incoming GHL webhooks (/webhooks/ghl) stay unbuilt.
"""

from __future__ import annotations

import time
import uuid

import json
import os

from sqlalchemy import text

from .. import db, online_learning
from .http import IntegrationError, NotConfigured, request
from .outbox import NotSent, handler, is_practice_address

API = "https://services.leadconnectorhq.com"
API_VERSION = "2021-07-28"

# engine state -> stage names it may have in the pipeline (first match wins)
STAGE_NAMES = {
    "booked":     ["pending", "booked", "registered", "confirmed"],
    "waitlisted": ["waitlisted", "waitlist", "waiting list"],
    "cancelled":  ["cancelled", "canceled"],
    "completed":  ["complete", "completed"],
    "no_show":    ["no show", "no-show", "noshow"],
    "displaced":  ["pending", "displaced"],
}

STATE_FOR_STATUS = {
    "confirmed": "booked", "awaiting_payment": "booked", "displaced": "displaced",
    "completed": "completed", "no_show": "no_show", "cancelled": "cancelled", "forfeited": "cancelled",
}


def token() -> str:
    return os.environ.get("GHL_API_TOKEN", "").strip()


def location_id() -> str:
    return os.environ.get("GHL_LOCATION_ID", "").strip()


def pipeline_name() -> str:
    return os.environ.get("GHL_PIPELINE_NAME", "").strip() or "Community Class"


def configured() -> bool:
    return bool(token() and location_id())


def _call(method: str, path: str, *, params=None, json_body=None) -> dict:
    if not configured():
        raise NotConfigured("GHL: GHL_API_TOKEN and GHL_LOCATION_ID are not both set.")
    return request(method, f"{API}{path}", service="GHL", params=params, json=json_body,
                   headers={"Authorization": f"Bearer {token()}", "Version": API_VERSION,
                            "Accept": "application/json"})


# --- pipeline stages -------------------------------------------------------------------

def load_stages() -> dict:
    """Read the pipeline from GHL and save which stage id each engine state uses."""
    body = _call("GET", "/opportunities/pipelines", params={"locationId": location_id()})
    pipelines = body.get("pipelines") or []
    wanted = pipeline_name().lower()
    pipeline = next((p for p in pipelines if (p.get("name") or "").strip().lower() == wanted), None) or \
        next((p for p in pipelines if wanted in (p.get("name") or "").lower()), None)
    if not pipeline:
        names = ", ".join(p.get("name", "?") for p in pipelines) or "none"
        raise IntegrationError(f"GHL: no pipeline called “{pipeline_name()}” in this sub-account "
                               f"(found: {names}). Set GHL_PIPELINE_NAME if it has another name.", retry=False)
    stages = {(s.get("name") or "").strip().lower(): s for s in pipeline.get("stages") or []}
    found, missing = {}, []
    for state, names in STAGE_NAMES.items():
        stage = next((stages[n] for n in names if n in stages), None)
        if stage:
            found[state] = stage
        else:
            missing.append(state)
    with db.transaction() as conn:
        for state, stage in found.items():
            conn.execute(text("""
                INSERT INTO ghl_stage_map (internal_state, pipeline_id, stage_id, stage_name)
                VALUES (:st, :p, :s, :n)
                ON CONFLICT (internal_state) DO UPDATE SET pipeline_id = EXCLUDED.pipeline_id,
                       stage_id = EXCLUDED.stage_id, stage_name = EXCLUDED.stage_name, updated_at = now()
            """), {"st": state, "p": pipeline["id"], "s": stage["id"], "n": stage.get("name")})
        if missing:
            conn.execute(text("DELETE FROM ghl_stage_map WHERE internal_state = ANY(:m)"), {"m": missing})
    return {"pipeline": pipeline.get("name"), "found": {k: v.get("name") for k, v in found.items()},
            "missing": missing}


def _stage(state: str) -> dict:
    with db.engine().connect() as conn:
        row = conn.execute(text("SELECT pipeline_id, stage_id, stage_name FROM ghl_stage_map WHERE internal_state = :s"),
                           {"s": state}).mappings().first()
    if row is None:
        load_stages()
        with db.engine().connect() as conn:
            row = conn.execute(text("SELECT pipeline_id, stage_id, stage_name FROM ghl_stage_map "
                                    "WHERE internal_state = :s"), {"s": state}).mappings().first()
    if row is None:
        raise IntegrationError(f"GHL: the {pipeline_name()} pipeline has no stage for “{state}” "
                               f"(expected one named {STAGE_NAMES[state][0].title()}).", retry=False)
    return dict(row)


# --- contacts and opportunities -------------------------------------------------------

def opportunity_name(reg: dict) -> str:
    """'2026-12-10 | AP-BLENDED | RICHMOND-Henrico'"""
    from ..filters import local_dt
    day = local_dt(reg["starts_at"], reg["time_zone"]).strftime("%Y-%m-%d")
    course = (reg["ghl_course_code"] or reg["short_name"] or "COURSE").upper()
    delivery = reg["delivery_mode"].upper()
    course_token = course if "-" in course else f"{course}-{delivery}"
    return f"{day} | {course_token} | {reg['market_code']}-{reg['site_city']}"


# Opportunity custom fields the engine fills, found by their field key. The
# Community Class layout (Sandbox 2, and the live sub-account after the
# Dec 14 snapshot) already has these; their ids differ per sub-account, so
# they're looked up when the app starts (load_custom_fields) and saved in the
# "GHL custom field ids" business setting.
FIELD_KEYS = {
    "class_id": "opportunity.class_id",
    "course": "opportunity.course",
    "course_date": "opportunity.course_date",
    "course_location": "opportunity.course_location",
    "hours": "opportunity.hours",
    "reg_type": "opportunity.reg_type",
    "class_price": "opportunity.class_price",
    "order_total": "opportunity.order_total",
    "delivery": "opportunity.delivery",
    "reg_date": "opportunity.reg_date",
    "booked_by": "opportunity.booked_by",
    "booked_by_email": "opportunity.booked_by_email",
    "booking_type": "opportunity.booking_type",
    "addons": "opportunity.addons",
    "online_learning": "opportunity.online_learning",      # 0039: the course's online learning link (Airtable)
    # 12/29 test review: the confirmation email per course type shows the class time, the location's name
    # (Airtable "Location Name - Static") then its full address as a Google Maps link, and a Directions button.
    "class_time": "opportunity.class_time",
    "location_name": "opportunity.location_name",
    "location_address": "opportunity.location_address",
    "directions_link": "opportunity.directions_link",
    "confirmation_type": "opportunity.confirmation_type",  # classroom, blended, skills, virtual, instructor_training
    "bloodborne_link": "opportunity.bloodborne_link",      # only when the Bloodborne add-on was bought
    "zoom_link": "opportunity.zoom_link",                  # virtual classes: the Zoom link or how to join
}
# Contact custom fields (the invitation email reads them).
CONTACT_FIELD_KEYS = {
    "contact_invite_link": "contact.nbc_invite_link",
    "contact_booked_by": "contact.nbc_booked_by",
    # A payment link customer service sends (phone booking, a class change's price difference).
    "contact_payment_link": "contact.nbc_payment_link",
    "contact_payment_amount": "contact.nbc_payment_amount",
    # A waiting-list seat offer: the pay link and when it runs out (class's local time).
    "contact_offer_link": "contact.nbc_offer_link",
    "contact_offer_expires": "contact.nbc_offer_expires",
    # A waiting-list place's own page: change the card or leave the list (0023).
    "contact_waitlist_link": "contact.nbc_waitlist_link",
    # Instructor bids (0013): the classes newly open to an instructor, the class they got, and their portal link.
    "contact_open_classes": "contact.nbc_open_classes",
    "contact_awarded_class": "contact.nbc_awarded_class",
    "contact_portal_link": "contact.nbc_portal_link",
    # An instructor's first sign-in on the live site: the one-time "choose your password" link (app/password_setup.py).
    "contact_password_link": "contact.nbc_password_link",
    # A booking's details and its page, for the "enrolled from the waiting list" and "class changed" emails (0024).
    "contact_class_details": "contact.nbc_class_details",
    "contact_booking_link": "contact.nbc_booking_link",
    # A credit code (0024): the code, what's left on it, until when, and who sent it (a friend's gift).
    "contact_credit_code": "contact.nbc_credit_code",
    "contact_credit_amount": "contact.nbc_credit_amount",
    "contact_credit_expires": "contact.nbc_credit_expires",
    "contact_credit_from": "contact.nbc_credit_from",
    # An assigned class the instructor hasn't confirmed yet, and the link straight to it (0025).
    "contact_confirm_class": "contact.nbc_confirm_class",
    "contact_confirm_link": "contact.nbc_confirm_link",
    # The desk's messages (0026): a link to the order's receipt, and the Google review link.
    "contact_receipt_link": "contact.nbc_receipt_link",
    "contact_review_link": "contact.nbc_review_link",
    # A class change (0026): the Accept link for the class that replaced theirs.
    "contact_change_link": "contact.nbc_change_link",
    # A team alert emailed to a staff member (0026): what happened, in a few lines.
    "contact_alert_text": "contact.nbc_alert_text",
    # Account emails the engine writes (0036, app/account_setup.py): GHL's "Engine message" workflow sends them.
    "contact_message_subject": "contact.nbc_message_subject",
    "contact_message_eyebrow": "contact.nbc_message_eyebrow",
    "contact_message_heading": "contact.nbc_message_heading",
    "contact_message_body": "contact.nbc_message_body",
    "contact_message_button": "contact.nbc_message_button",
    "contact_message_link": "contact.nbc_message_link",
}
DEFAULT_TAGS = {"student": "nbc-student", "booked_self": "nbc-booked-self",
                "booked_by_other": "nbc-booked-by-someone-else", "booker": "nbc-booker",
                "bring_a_friend": "nbc-bring-a-friend", "send_invite": "nbc-send-invite",
                "payment_link": "nbc-send-payment-link", "class_moved": "nbc-class-moved", "waitlist": "nbc-waitlist",
                "waitlist_offer": "nbc-waitlist-offer", "offer_expired": "nbc-offer-expired",
                "waitlist_no_seat": "nbc-waitlist-no-seat", "waitlist_enrolled": "nbc-waitlist-enrolled",
                "waitlist_card_declined": "nbc-waitlist-card-declined",
                "course_prefix": "nbc-course-", "city_prefix": "nbc-city-", "addon_prefix": "nbc-addon-",
                "instructor": "nbc-instructor", "instructor_open_classes": "nbc-instructor-open-classes",
                "instructor_class_awarded": "nbc-instructor-class-awarded",
                "instructor_set_password": "nbc-instructor-set-password",
                "credit_issued": "nbc-credit-issued", "credit_gift": "nbc-credit-gift",
                "credit_reminder": "nbc-credit-reminder",
                "instructor_confirm_reminder": "nbc-instructor-confirm-reminder",
                "resend_confirmation": "nbc-resend-confirmation", "send_receipt": "nbc-send-receipt",
                "google_review": "nbc-google-review", "password_reset": "nbc-password-reset",
                "class_cancelled": "nbc-class-cancelled", "instructor_class_cancelled": "nbc-instructor-class-cancelled",
                "class_change": "nbc-class-change", "instructor_class_change": "nbc-instructor-class-change",
                "co_instructor_released": "nbc-helper-released", "team_alert": "nbc-team-alert",
                "engine_message": "nbc-engine-message"}


def load_custom_fields() -> dict:
    """Find the opportunity and contact custom fields by key and save their ids. Needs the
    Private Integration scope 'View Custom Fields' (locations/customFields.readonly).
    Booking questions mapped to an opportunity field are looked up too (saved under the field key)."""
    by_key: dict[str, str] = {}
    for model in ("opportunity", "contact"):
        try:
            body = _call("GET", f"/locations/{location_id()}/customFields", params={"model": model})
        except IntegrationError as exc:
            if exc.status in (401, 403):
                raise IntegrationError("GHL: the token can't read custom fields. In the Private Integration, add the "
                                       "scope “View Custom Fields” (locations/customFields.readonly).",
                                       retry=False) from exc
            raise
        by_key.update({f.get("fieldKey"): f.get("id") for f in body.get("customFields") or [] if f.get("fieldKey")})
    wanted = {**FIELD_KEYS, **CONTACT_FIELD_KEYS}
    with db.engine().connect() as conn:
        for key in conn.execute(text("SELECT DISTINCT ghl_field_key FROM booking_questions "
                                     "WHERE ghl_field_key IS NOT NULL")).scalars():
            wanted[key] = key
    found = {name: by_key[key] for name, key in wanted.items() if by_key.get(key)}
    with db.transaction() as conn:
        raw = conn.execute(text("SELECT value FROM app_settings WHERE key = 'ghl_custom_field_ids' FOR NO KEY UPDATE")).scalar()
        current = raw if isinstance(raw, dict) else {}
        merged = {**current, **found}
        if merged != current:
            conn.execute(text("UPDATE app_settings SET value = CAST(:v AS jsonb), updated_at = now() "
                              "WHERE key = 'ghl_custom_field_ids'"), {"v": json.dumps(merged)})
    return {"found": sorted(found), "missing": sorted(set(wanted) - set(found))}


# Names that make GHL give each field the key the engine looks for
# ("Booked By Email" -> opportunity.booked_by_email). Every field is Single Line text.
FIELD_NAMES = {
    "class_id": "Class ID", "course": "Course", "course_date": "Course Date", "course_location": "Course Location",
    "hours": "Hours", "reg_type": "Reg Type", "class_price": "Class Price",
    "order_total": "Order Total", "delivery": "Delivery", "reg_date": "Reg Date", "booked_by": "Booked By",
    "booked_by_email": "Booked By Email", "booking_type": "Booking Type", "addons": "Addons",
    "online_learning": "Online Learning", "class_time": "Class Time", "location_name": "Location Name",
    "location_address": "Location Address", "directions_link": "Directions Link",
    "confirmation_type": "Confirmation Type", "bloodborne_link": "Bloodborne Link", "zoom_link": "Zoom Link",
    "contact_invite_link": "NBC Invite Link", "contact_booked_by": "NBC Booked By",
    "contact_payment_link": "NBC Payment Link", "contact_payment_amount": "NBC Payment Amount",
    "contact_offer_link": "NBC Offer Link", "contact_offer_expires": "NBC Offer Expires",
    "contact_waitlist_link": "NBC Waitlist Link",
    "contact_open_classes": "NBC Open Classes", "contact_awarded_class": "NBC Awarded Class",
    "contact_portal_link": "NBC Portal Link",
    "contact_password_link": "NBC Password Link",
    "contact_class_details": "NBC Class Details", "contact_booking_link": "NBC Booking Link",
    "contact_credit_code": "NBC Credit Code", "contact_credit_amount": "NBC Credit Amount",
    "contact_credit_expires": "NBC Credit Expires", "contact_credit_from": "NBC Credit From",
    "contact_confirm_class": "NBC Confirm Class", "contact_confirm_link": "NBC Confirm Link",
    "contact_receipt_link": "NBC Receipt Link", "contact_review_link": "NBC Review Link",
    "contact_change_link": "NBC Change Link", "contact_alert_text": "NBC Alert Text",
    "contact_message_subject": "NBC Message Subject", "contact_message_eyebrow": "NBC Message Eyebrow",
    "contact_message_heading": "NBC Message Heading", "contact_message_body": "NBC Message Body",
    "contact_message_button": "NBC Message Button", "contact_message_link": "NBC Message Link",
}


LARGE_FIELDS = {"contact_message_body"}


def create_missing_fields(*, dry_run: bool = False) -> dict:
    """Create, in this GHL sub-account, the custom fields the engine fills that it doesn't have yet.

    Only adds: a field that exists (by key, or by the same name) is left alone, so it is
    safe to run again. Covers the opportunity and contact fields above and any booking
    question copied to a GHL field. Needs the Private Integration scope
    "Edit Custom Fields" (locations/customFields.write). Afterwards the field ids are loaded.
    Returns {created, existing, renamed_by_ghl, skipped, failed}."""
    wanted = [(name, key) for name, key in {**FIELD_KEYS, **CONTACT_FIELD_KEYS}.items()]
    with db.engine().connect() as conn:
        wanted += [(key, key) for key in conn.execute(text(
            "SELECT DISTINCT ghl_field_key FROM booking_questions WHERE ghl_field_key IS NOT NULL")).scalars()]
    have_keys: set[str] = set()
    have_names: dict[str, str] = {}
    for model in ("opportunity", "contact"):
        try:
            body = _call("GET", f"/locations/{location_id()}/customFields", params={"model": model})
        except IntegrationError as exc:
            if exc.status in (401, 403):
                raise IntegrationError("GHL: the token can't read custom fields. In the Private Integration, add the "
                                       "scopes “View Custom Fields” and “Edit Custom Fields”.", retry=False) from exc
            raise
        for f in body.get("customFields") or []:
            have_keys.add(f.get("fieldKey") or "")
            have_names[f"{model}:{(f.get('name') or '').strip().lower()}"] = f.get("fieldKey") or ""
    out: dict[str, list] = {"created": [], "existing": [], "renamed_by_ghl": [], "skipped": [], "failed": []}
    for name, key in wanted:
        model, short = key.split(".", 1)
        if key in have_keys:
            out["existing"].append(key)
            continue
        label = FIELD_NAMES.get(name) or short.replace("_", " ").title()
        clash = have_names.get(f"{model}:{label.lower()}")
        if clash is not None:
            out["skipped"].append(f"{key} (a field named “{label}” already exists with the key {clash or '?'})")
            continue
        if dry_run:
            out["created"].append(f"{key} (would create “{label}”)")
            continue
        try:
            made = _call("POST", f"/locations/{location_id()}/customFields",
                         json_body={"name": label, "model": model,
                                    # the engine-written email body is long (0036): a large text field
                                    "dataType": "LARGE_TEXT" if name in LARGE_FIELDS else "TEXT"})
        except IntegrationError as exc:
            if exc.status in (401, 403):
                raise IntegrationError("GHL: the token can't create custom fields. In the Private Integration, add "
                                       "the scope “Edit Custom Fields” (locations/customFields.write), then try "
                                       "again.", retry=False) from exc
            out["failed"].append(f"{key}: {exc}")
            continue
        field = made.get("customField") or made
        got = field.get("fieldKey") or ""
        have_keys.add(got)
        have_names[f"{model}:{label.lower()}"] = got
        out["created"].append(key)
        if got and got != key:
            out["renamed_by_ghl"].append(f"{key} → GHL made {got}")
    if not dry_run and out["created"]:
        load_custom_fields()
    return out


def _field_ids() -> dict:
    with db.engine().connect() as conn:
        raw = conn.execute(text("SELECT value FROM app_settings WHERE key = 'ghl_custom_field_ids'")).scalar()
    return raw if isinstance(raw, dict) else (json.loads(raw) if isinstance(raw, str) and raw else {})


def tags() -> dict:
    """Tag names from Business settings ("GHL tags"), with the defaults for any left out."""
    with db.engine().connect() as conn:
        raw = conn.execute(text("SELECT value FROM app_settings WHERE key = 'ghl_tags'")).scalar()
    return {**DEFAULT_TAGS, **(raw if isinstance(raw, dict) else {})}


def add_tags(contact_id: str, names: list[str]) -> None:
    names = sorted({n.strip().lower() for n in names if n and n.strip()})
    if names:
        _call("POST", f"/contacts/{contact_id}/tags", json_body={"tags": names})


def remove_tags(contact_id: str, names: list[str]) -> None:
    if names:
        _call("DELETE", f"/contacts/{contact_id}/tags", json_body={"tags": names})


def set_contact_fields(contact_id: str, values: dict[str, str]) -> None:
    """values: {setting name: value} for contact fields whose ids are known."""
    ids = _field_ids()
    fields = [{"id": ids[k], "field_value": v} for k, v in values.items() if ids.get(k)]
    if fields:
        _call("PUT", f"/contacts/{contact_id}", json_body={"customFields": fields})


def _slug(text_: str) -> str:
    import re
    return re.sub(r"[^a-z0-9]+", "-", (text_ or "").lower()).strip("-")


def _custom_fields(reg: dict, reg_type: str | None) -> list[dict]:
    ids = _field_ids()
    from ..filters import local_dt
    start = local_dt(reg["starts_at"], reg["time_zone"])
    hours = (reg["ends_at"] - reg["starts_at"]).total_seconds() / 3600
    reg_type_text = {"new": "New", "existing": "Existing"}.get(reg_type or "", None)
    values = {
        "session_id": str(reg["session_public_id"]),
        "class_id": str(reg["session_public_id"]),
        "registration_id": str(reg["public_id"]),
        "site": reg["site_name"],
        "course_location": f"{reg['site_name']}, {reg['address_line1']}, {reg['site_city']}, "
                           f"{reg['site_state']} {reg['postal_code']}",
        "class_date": start.strftime("%Y-%m-%d"),
        "course_date": start.strftime("%m/%d/%Y"),
        "class_time": _class_time(reg),
        "location_name": reg["site_name"],
        "location_address": _address(reg),
        "directions_link": None if reg["delivery_mode"] == "virtual" else maps_link(_address(reg)),
        "confirmation_type": online_learning.confirmation_type(reg["product_name"], reg["delivery_mode"],
                                                               reg.get("ghl_course_code")),
        "bloodborne_link": online_learning.bloodborne_link([a["code"] for a in reg.get("addons") or []]),
        "zoom_link": _zoom(reg),
        "hours": f"{hours:g}",
        "product": reg["product_name"],
        "course": reg["product_name"],
        "delivery": reg["product_name"].split(" – ")[-1] if " – " in reg["product_name"]
                    else reg["delivery_mode"].capitalize(),
        "reg_type": reg_type_text,
        "class_price": f"{reg['unit_price_cents'] / 100:.2f}",
        "order_total": f"{reg['order_total_cents'] / 100:.2f}",
        "reg_date": reg["confirmed_at"].strftime("%m/%d/%Y") if reg["confirmed_at"] else None,
        "city": reg["metro_name"],
        "booked_by": f"{reg['buyer_first_name']} {reg['buyer_last_name']}",
        "booked_by_email": reg["buyer_email"],
        "booking_type": booking_type(reg),
        "addons": ", ".join(a["name"] for a in reg.get("addons") or []) or None,
        "online_learning": _online_link(reg),
        **{a["ghl_field_key"]: a["answer"] for a in reg.get("answers") or [] if a["ghl_field_key"]},
    }
    return [{"id": fid, "field_value": values[k]} for k, fid in (ids or {}).items()
            if fid and values.get(k) is not None]


def _online_link(reg: dict) -> str | None:
    return online_learning.for_booking(reg.get("product_name") or "", reg.get("short_name"),
                                       reg.get("delivery_mode") or "",
                                       [a["code"] for a in reg.get("addons") or []])


def _zoom(reg: dict) -> str | None:
    """A virtual class's Zoom link (or the instructions until it has one). Public pages never show it; the
    confirmation does, because the student needs it."""
    if reg.get("delivery_mode") != "virtual" or not reg.get("session_id"):
        return None
    from .. import virtual
    j = virtual.join_info(reg["session_id"])
    return j.get("url") or j.get("notes") or None


def _address(reg: dict) -> str:
    return f"{reg['address_line1']}, {reg['site_city']}, {reg['site_state']} {reg['postal_code']}"


def _class_time(reg: dict) -> str:
    """'9:00 AM – 1:00 PM EST', in the class's own time zone."""
    from ..filters import class_time
    return class_time(reg["starts_at"], reg["ends_at"], reg["time_zone"])


def maps_link(address: str) -> str:
    from urllib.parse import quote_plus
    return "https://www.google.com/maps/dir/?api=1&destination=" + quote_plus(address)


def booking_type(reg: dict) -> str:
    if reg.get("is_bring_a_friend"):
        return "Bring a friend"
    return "Booked by themselves" if _booked_self(reg) else "Booked by someone else"


def _booked_self(reg: dict) -> bool:
    return (reg["buyer_email"] or "").lower() == (reg["attendee_email"] or "").lower()


def _registration(reg_id: int) -> dict | None:
    with db.engine().connect() as conn:
        reg = conn.execute(text("""
            SELECT r.id, r.public_id, r.status, r.reg_type, r.ghl_opportunity_id, r.ghl_stage_pushed,
                   r.attendee_first_name, r.attendee_last_name, r.attendee_email, r.attendee_phone_e164,
                   r.amount_paid_cents, r.person_id, r.unit_price_cents, r.confirmed_at, r.is_bring_a_friend,
                   r.order_id, o.total_cents AS order_total_cents, o.buyer_first_name, o.buyer_last_name,
                   o.buyer_email, o.buyer_person_id,
                   s.starts_at, s.ends_at, s.time_zone, s.public_id AS session_public_id, s.delivery_mode,
                   s.airtable_lead_instructor, s.id AS session_id,
                   si.name AS site_name, si.city AS site_city, si.address_line1, si.state_code AS site_state,
                   si.postal_code, m.market_code, m.name AS metro_name, m.slug AS metro_slug,
                   cf.slug AS course_slug, cf.name AS course_name,
                   p.ghl_course_code, p.short_name, p.name AS product_name,
                   pe.ghl_contact_id, pe.first_name, pe.last_name, pe.email, pe.phone_e164
              FROM registrations r
              JOIN orders o ON o.id = r.order_id
              JOIN sessions s ON s.id = r.session_id
              JOIN course_families cf ON cf.id = s.course_family_id
              JOIN sites si ON si.id = s.site_id
              JOIN metros m ON m.id = s.metro_id
              JOIN products p ON p.id = r.product_id
              LEFT JOIN people pe ON pe.id = r.person_id
             WHERE r.id = :id
        """), {"id": reg_id}).mappings().first()
        if reg is None:
            return None
        reg = dict(reg)
        reg["addons"] = [dict(a) for a in conn.execute(text("""
            SELECT a.code, oa.name FROM order_addons oa JOIN addons a ON a.id = oa.addon_id
             WHERE oa.status = 'paid' AND (oa.registration_id = :r OR (oa.registration_id IS NULL AND oa.order_id = :o))
             ORDER BY oa.id
        """), {"o": reg["order_id"], "r": reg_id}).mappings()]
        reg["answers"] = [dict(a) for a in conn.execute(text("""
            SELECT q.ghl_field_key, ba.answer FROM booking_answers ba JOIN booking_questions q ON q.id = ba.question_id
             WHERE ba.order_id = :o AND (ba.registration_id = :r OR ba.registration_id IS NULL)
        """), {"o": reg["order_id"], "r": reg_id}).mappings()]
    return reg


def seat_tags(reg: dict) -> list[str]:
    t = tags()
    out = [t["student"], t["booked_self"] if _booked_self(reg) else t["booked_by_other"],
           t["course_prefix"] + _slug(reg["course_slug"]), t["city_prefix"] + _slug(reg["metro_slug"])]
    if reg.get("is_bring_a_friend"):
        out.append(t["bring_a_friend"])
    out += [t["addon_prefix"] + _slug(a["code"]) for a in reg.get("addons") or []]
    return out


def upsert_contact(first: str, last: str, email: str, phone: str | None) -> tuple[str, bool]:
    # Every GHL message goes through a contact, so a made-up address (practice students, test instructors) stops here:
    # no contact, no tag, no workflow, no email or text.
    if is_practice_address(email):
        raise NotSent(f"{email} is a made-up test address; GHL is never sent one.")
    body = {"locationId": location_id(), "email": email, "source": "NBC booking engine"}
    if first:
        body["firstName"] = first          # left out when unknown (a friend's gift), so a name GHL has is kept
    if last:
        body["lastName"] = last
    if phone:
        body["phone"] = phone
    res = _call("POST", "/contacts/upsert", json_body=body)
    contact = res.get("contact") or {}
    if not contact.get("id"):
        raise IntegrationError("GHL: the contact upsert returned no contact id.")
    return contact["id"], bool(res.get("new"))


def _find_opportunity(contact_id: str, pipeline_id: str, name: str, registration_id: int) -> str | None:
    """An opportunity made for this seat by an earlier try whose answer was lost.
    One that another seat already owns (the same class booked again after a
    cancellation has the same name) is never taken over."""
    res = _call("GET", "/opportunities/search", params={"location_id": location_id(), "contact_id": contact_id,
                                                         "pipeline_id": pipeline_id, "limit": 100})
    candidates = [o.get("id") for o in res.get("opportunities") or [] if (o.get("name") or "").strip() == name]
    if not candidates:
        return None
    with db.engine().connect() as conn:
        owned = set(conn.execute(text("""SELECT ghl_opportunity_id FROM registrations
                                          WHERE ghl_opportunity_id = ANY(:ids) AND id <> :r"""),
                                 {"ids": candidates, "r": registration_id}).scalars())
    return next((c for c in candidates if c not in owned), None)


def _create_opportunity(body: dict) -> dict:
    return _call("POST", "/opportunities/", json_body=body)


@handler("ghl", "sync_registration")
def sync_registration(job: dict) -> None:
    reg_id = job["payload"]["registration_id"]
    reg = _registration(reg_id)
    if reg is None:
        raise IntegrationError(f"GHL: registration {reg_id} no longer exists.", retry=False)
    state = STATE_FOR_STATUS.get(reg["status"])
    if state is None:
        return              # an unpaid or lapsed seat: nothing to tell GHL
    email = reg["email"] or reg["attendee_email"]
    if is_practice_address(email):          # before anything else touches GHL
        raise NotSent(f"{email} is a made-up test address; GHL is never sent one.")
    stage = _stage(state)

    contact_id, is_new = upsert_contact(reg["first_name"] or reg["attendee_first_name"],
                                        reg["last_name"] or reg["attendee_last_name"],
                                        reg["email"] or reg["attendee_email"],
                                        reg["phone_e164"] or reg["attendee_phone_e164"])
    if not is_new and not reg["reg_type"]:
        # 12/29: an account email (welcome, set-up) made the contact moments before: still a new customer.
        is_new = bool(db.fetch_value("""
            SELECT 1 FROM notifications WHERE kind = 'ghl_contact_by_account_email' AND recipient = lower(:e)
               AND NOT EXISTS (SELECT 1 FROM registrations r2 WHERE lower(r2.attendee_email) = lower(:e)
                                  AND r2.id <> :r AND r2.ghl_synced_at IS NOT NULL)""", e=email, r=reg_id))
    reg_type = reg["reg_type"] or ("new" if is_new else "existing")
    if not reg["reg_type"]:
        # Saved now: on a retry GHL would say the contact isn't new any more.
        with db.transaction() as conn:
            conn.execute(text("UPDATE registrations SET reg_type = COALESCE(reg_type, :rt) WHERE id = :r"),
                         {"rt": reg_type, "r": reg_id})
    name = opportunity_name(reg)
    opp_id = reg["ghl_opportunity_id"]
    if opp_id:
        if reg["ghl_stage_pushed"] != stage["stage_name"] or job["payload"].get("refresh"):
            _call("PUT", f"/opportunities/{opp_id}", json_body={
                "pipelineId": stage["pipeline_id"], "pipelineStageId": stage["stage_id"], "status": "open",
                "name": name, "customFields": _custom_fields(reg, reg_type)})
    else:
        opp_id = _find_opportunity(contact_id, stage["pipeline_id"], name, reg_id)
        if opp_id:
            _call("PUT", f"/opportunities/{opp_id}", json_body={
                "pipelineId": stage["pipeline_id"], "pipelineStageId": stage["stage_id"], "status": "open"})
        else:
            try:
                res = _create_opportunity({
                "locationId": location_id(), "pipelineId": stage["pipeline_id"],
                "pipelineStageId": stage["stage_id"], "name": name, "status": "open", "contactId": contact_id,
                "monetaryValue": round((reg["amount_paid_cents"] or 0) / 100, 2),
                "source": "NBC booking engine", "customFields": _custom_fields(reg, reg_type)})
            except IntegrationError as exc:
                if exc.status in (400, 422) and "duplicate" in str(exc).lower():
                    raise IntegrationError(
                        "GHL refused a second opportunity for the same contact. In the sub-account turn on "
                        "Settings → Objects → Opportunities → Allow Multiple Opportunities per Contact, then press "
                        "Retry.", status=exc.status, retry=False) from exc
                raise
            opp_id = (res.get("opportunity") or {}).get("id")
            if not opp_id:
                raise IntegrationError("GHL: the opportunity was created but no id came back.")

    with db.transaction() as conn:
        if reg["person_id"]:
            owner = conn.execute(text("SELECT id FROM people WHERE ghl_contact_id = :c"), {"c": contact_id}).scalar()
            if owner and owner != reg["person_id"]:
                # GHL matched this email to a contact another engine person already has: use that person.
                conn.execute(text("UPDATE registrations SET person_id = :p WHERE id = :r"),
                             {"p": owner, "r": reg_id})
            else:
                conn.execute(text("UPDATE people SET ghl_contact_id = :c, ghl_synced_at = now() WHERE id = :p"),
                             {"c": contact_id, "p": reg["person_id"]})
        conn.execute(text("""
            UPDATE registrations SET ghl_opportunity_id = :o, ghl_stage_pushed = :st, ghl_synced_at = now(),
                   reg_type = COALESCE(reg_type, :rt)
             WHERE id = :r
        """), {"o": opp_id, "st": stage["stage_name"], "rt": reg_type, "r": reg_id})
    if state == "booked":
        add_tags(contact_id, seat_tags(reg))


@handler("ghl", "sync_booker")
def sync_booker(job: dict) -> None:
    """Someone booked seats for other people: they become a contact too, tagged as a booker."""
    with db.engine().connect() as conn:
        order = conn.execute(text("""
            SELECT id, buyer_first_name, buyer_last_name, buyer_email, buyer_phone_e164, buyer_person_id
              FROM orders WHERE id = :o
        """), {"o": job["payload"]["order_id"]}).mappings().first()
    if order is None:
        raise IntegrationError(f"GHL: order {job['payload']['order_id']} no longer exists.", retry=False)
    contact_id, _ = upsert_contact(order["buyer_first_name"], order["buyer_last_name"], order["buyer_email"],
                                   order["buyer_phone_e164"])
    add_tags(contact_id, [tags()["booker"]])
    if order["buyer_person_id"]:
        with db.transaction() as conn:
            conn.execute(text("""UPDATE people SET ghl_contact_id = :c, ghl_synced_at = now()
                                  WHERE id = :p AND (ghl_contact_id IS NULL OR ghl_contact_id = :c)
                                    AND NOT EXISTS (SELECT 1 FROM people x WHERE x.ghl_contact_id = :c AND x.id <> :p)"""),
                         {"c": contact_id, "p": order["buyer_person_id"]})


@handler("ghl", "send_invite")
def send_invite(job: dict) -> None:
    """Email an attendee someone else booked an invite to make their own account.

    GHL sends the email (its invitation template) when the send-invite tag is added;
    the link and the booker's name are in the contact fields the template reads."""
    from .. import invites
    reg = _registration(job["payload"]["registration_id"])
    if reg is None or reg["status"] not in ("confirmed", "awaiting_payment") or _booked_self(reg):
        return
    ids = _field_ids()
    if not ids.get("contact_invite_link"):
        raise IntegrationError("GHL: no contact field for the invite link. Create a contact custom field with the key "
                               "contact.nbc_invite_link (and contact.nbc_booked_by), then press “Load custom fields” "
                               "and Retry.", retry=False)
    contact_id, _ = upsert_contact(reg["attendee_first_name"], reg["attendee_last_name"], reg["attendee_email"],
                                   reg["attendee_phone_e164"])
    with db.transaction() as conn:
        link = invites.new_link(conn, reg["id"])
    set_contact_fields(contact_id, {"contact_invite_link": link,
                                    "contact_booked_by": f"{reg['buyer_first_name']} {reg['buyer_last_name']}"})
    tag = tags()["send_invite"]
    remove_tags(contact_id, [tag])          # so adding it starts the workflow again on a resend
    add_tags(contact_id, [tag])
    with db.transaction() as conn:          # what was sent, for the booker's dashboard and the console
        conn.execute(text("""
            INSERT INTO notifications (kind, audience, channel, provider, recipient, subject_type, subject_id,
                                       dedupe_key, status, sent_at)
            VALUES ('attendee_invite', 'customer', 'email', 'ghl', :to, 'registration', :r, :k, 'sent', now())
            ON CONFLICT (dedupe_key) DO NOTHING
        """), {"to": reg["attendee_email"], "r": reg["id"], "k": f"invite:{reg['id']}:{link[-16:]}"})


# --- The desk: a class move and payment links (hub 9b) ---------------------------------

def _retag(contact_id: str, tag: str) -> None:
    """Remove then add a tag, so the GHL workflow that starts on it runs again each time."""
    remove_tags(contact_id, [tag])
    add_tags(contact_id, [tag])


@handler("ghl", "move_registration")
def move_registration(job: dict) -> None:
    """A seat moved to another class: the same opportunity gets the new date, place and fields
    (name included), and the attendee's contact is tagged so GHL sends the "class changed" message."""
    sync_registration({**job, "payload": {**job["payload"], "refresh": True}})
    reg = _registration(job["payload"]["registration_id"])
    if reg is None:
        return
    contact_id = reg["ghl_contact_id"] or upsert_contact(
        reg["first_name"] or reg["attendee_first_name"], reg["last_name"] or reg["attendee_last_name"],
        reg["email"] or reg["attendee_email"], reg["phone_e164"] or reg["attendee_phone_e164"])[0]
    _booking_details(contact_id, [reg])
    _retag(contact_id, tags()["class_moved"])


def class_details(regs: list[dict], *, paid_cents: int | None = None) -> str:
    """The booking in a few lines for an email (plain text; the class's own time zone):

        First Aid / CPR / AED – Adult & Pediatric
        Monday, January 11, 2027 · 9:00 AM–1:00 PM EST
        Good Shepherd Episcopal Church, 123 Main St, Richmond, VA 23220
        For: Avery Lee, Jordan Lee
        Paid: $180.00
    """
    from ..filters import class_time, local_dt
    r = regs[0]
    when = local_dt(r["starts_at"], r["time_zone"]).strftime("%A, %B %-d, %Y")
    lines = [r["product_name"], f"{when} · {class_time(r['starts_at'], r['ends_at'], r['time_zone'])}",
             f"{r['site_name']}, {r['address_line1']}, {r['site_city']}, {r['site_state']} {r['postal_code']}",
             "For: " + ", ".join(f"{x['attendee_first_name']} {x['attendee_last_name']}" for x in regs)]
    if paid_cents:
        lines.append(f"Paid: ${paid_cents / 100:,.2f}")
    return "\n".join(lines)


def _booking_details(contact_id: str, regs: list[dict], *, paid_cents: int | None = None) -> None:
    """The booking's details and its page on the contact, when those fields exist in GHL (Create missing fields)."""
    ids = _field_ids()
    if not regs or not ids.get("contact_class_details"):
        return
    from ..waitlist import base_url
    values = {"contact_class_details": class_details(regs, paid_cents=paid_cents)[:2900]}
    if ids.get("contact_booking_link"):
        values["contact_booking_link"] = f"{base_url()}/my/bookings/{regs[0]['public_id']}"
    set_contact_fields(contact_id, values)


@handler("ghl", "send_payment_link")
def send_payment_link(job: dict) -> None:
    """A payment link for the buyer (a phone booking, or a class change's price difference): saved on
    their contact and tagged, so a GHL workflow texts and emails it."""
    p = job["payload"]
    with db.engine().connect() as conn:
        order = conn.execute(text("""
            SELECT buyer_first_name, buyer_last_name, buyer_email, buyer_phone_e164, status FROM orders WHERE id = :o
        """), {"o": p["order_id"]}).mappings().first()
    if order is None or order["status"] not in ("open", "awaiting_payment"):
        return                                     # paid, cancelled or lapsed meanwhile: nothing to send
    ids = _field_ids()
    if not ids.get("contact_payment_link"):
        raise IntegrationError("GHL: no contact field for the payment link. Press “Create missing fields in GHL” "
                               "on the Integrations page (it adds NBC Payment Link), then Retry.", retry=False)
    contact_id, _ = upsert_contact(order["buyer_first_name"], order["buyer_last_name"], order["buyer_email"],
                                   order["buyer_phone_e164"])
    set_contact_fields(contact_id, {"contact_payment_link": p["url"],
                                    "contact_payment_amount": f"{p['amount_cents'] / 100:.2f}"})
    _retag(contact_id, tags()["payment_link"])


# --- The waiting list (hub 9c) -----------------------------------------------------------

def _entry(entry_id: int) -> dict | None:
    """A waiting-list entry with the fields an opportunity needs (the same shape as a registration)."""
    with db.engine().connect() as conn:
        row = conn.execute(text("""
            SELECT w.id, w.public_id, w.status, w.first_name, w.last_name, w.email, w.phone_e164, w.party_size,
                   w.ghl_opportunity_id, w.first_name AS attendee_first_name, w.last_name AS attendee_last_name,
                   w.email AS attendee_email, w.first_name AS buyer_first_name, w.last_name AS buyer_last_name,
                   w.email AS buyer_email, false AS is_bring_a_friend, NULL::timestamptz AS confirmed_at,
                   sp.price_cents AS unit_price_cents, 0 AS order_total_cents,
                   s.starts_at, s.ends_at, s.time_zone, s.public_id AS session_public_id, s.delivery_mode,
                   s.airtable_lead_instructor, si.name AS site_name, si.city AS site_city, si.address_line1,
                   si.state_code AS site_state, si.postal_code, m.market_code, m.name AS metro_name,
                   m.slug AS metro_slug, cf.slug AS course_slug, p.ghl_course_code, p.short_name,
                   p.name AS product_name
              FROM waitlist_entries w
              JOIN sessions s ON s.id = w.session_id
              JOIN session_products sp ON sp.session_id = w.session_id AND sp.product_id = w.preferred_product_id
              JOIN products p ON p.id = w.preferred_product_id
              JOIN course_families cf ON cf.id = s.course_family_id
              JOIN sites si ON si.id = s.site_id
              JOIN metros m ON m.id = s.metro_id
             WHERE w.id = :id
        """), {"id": entry_id}).mappings().first()
    return dict(row) if row else None


@handler("ghl", "sync_waitlist_entry")
def sync_waitlist_entry(job: dict) -> None:
    """Someone joined a waiting list: their contact, and an opportunity in the Waitlisted stage
    (it moves to Pending if they get a seat and pay)."""
    entry = _entry(job["payload"]["entry_id"])
    if entry is None or entry["status"] not in ("waiting", "offered", "offer_expired", "card_declined"):
        return
    contact_id, _ = upsert_contact(entry["first_name"], entry["last_name"], entry["email"], entry["phone_e164"])
    _waitlist_link(contact_id, entry)
    if not entry["ghl_opportunity_id"]:
        stage = _stage("waitlisted")
        res = _create_opportunity({
            "locationId": location_id(), "pipelineId": stage["pipeline_id"], "pipelineStageId": stage["stage_id"],
            "name": opportunity_name(entry), "status": "open", "contactId": contact_id, "monetaryValue": 0,
            "source": "NBC booking engine", "customFields": _custom_fields(entry, None)})
        opp_id = (res.get("opportunity") or {}).get("id")
        if opp_id:
            with db.transaction() as conn:
                conn.execute(text("UPDATE waitlist_entries SET ghl_opportunity_id = :o WHERE id = :id"),
                             {"o": opp_id, "id": entry["id"]})
    t = tags()
    add_tags(contact_id, [t["waitlist"], t["course_prefix"] + _slug(entry["course_slug"]),
                          t["city_prefix"] + _slug(entry["metro_slug"])])


def _enrolled_seats(entry: dict, order_id: int | None) -> list[dict]:
    """The seats a waiting-list place became (its order), the person who joined first."""
    with db.engine().connect() as conn:
        if not order_id:
            order_id = conn.execute(text("""SELECT order_id FROM waitlist_offers WHERE waitlist_entry_id = :e
                                             AND status = 'accepted' AND order_id IS NOT NULL
                                           ORDER BY id DESC LIMIT 1"""), {"e": entry["id"]}).scalar()
        if not order_id:
            return []
        ids = conn.execute(text("""SELECT id FROM registrations WHERE order_id = :o
                                       AND status IN ('confirmed', 'awaiting_payment')
                                     ORDER BY (attendee_email = :em) DESC, id"""),
                           {"o": order_id, "em": entry["email"]}).scalars().all()
    return [r for r in (_registration(i) for i in ids) if r]


def _waitlist_link(contact_id: str, entry: dict) -> None:
    """The place's own page (change the card, leave the list) on the contact, when the field exists in GHL."""
    if _field_ids().get("contact_waitlist_link"):
        from ..waitlist import base_url
        set_contact_fields(contact_id, {"contact_waitlist_link": f"{base_url()}/waitlist/place/{entry['public_id']}"})


@handler("ghl", "waitlist_notice")
def waitlist_notice(job: dict) -> None:
    """A pay link (link and expiry on the contact, then the offer tag), "Offer expired", the cut-off's "no seat
    opened", "enrolled and charged" (saved card), "card refused" (with the link to save another card), or the
    student leaving the list: each tag is what a GHL workflow starts on."""
    p = job["payload"]
    entry = _entry(p["entry_id"])
    if entry is None:
        return
    contact_id, _ = upsert_contact(entry["first_name"], entry["last_name"], entry["email"], entry["phone_e164"])
    t = tags()
    if p["kind"] == "offer":
        ids = _field_ids()
        if not ids.get("contact_offer_link"):
            raise IntegrationError("GHL: no contact field for the waiting-list offer link. Press “Create missing "
                                   "fields in GHL” on the Integrations page (it adds NBC Offer Link), then Retry.",
                                   retry=False)
        set_contact_fields(contact_id, {"contact_offer_link": p["url"], "contact_offer_expires": p["expires"]})
        _retag(contact_id, t["waitlist_offer"])
    elif p["kind"] == "expired":
        _retag(contact_id, t["offer_expired"])
    elif p["kind"] == "enrolled":
        # Enrolled from the list (charged to the saved card, or paid through an offer link): this email is the
        # booking confirmation for the person who joined, so it carries the class details and the booking's page.
        regs = _enrolled_seats(entry, p.get("order_id"))
        _booking_details(contact_id, regs, paid_cents=p.get("amount_cents"))
        _retag(contact_id, t["waitlist_enrolled"])
    elif p["kind"] == "card_declined":
        _waitlist_link(contact_id, entry)
        _retag(contact_id, t["waitlist_card_declined"])
    elif p["kind"] in ("no_seat", "left"):
        if p["kind"] == "no_seat":
            _retag(contact_id, t["waitlist_no_seat"])
        if entry["ghl_opportunity_id"]:
            stage = _stage("cancelled")
            _call("PUT", f"/opportunities/{entry['ghl_opportunity_id']}", json_body={
                "pipelineId": stage["pipeline_id"], "pipelineStageId": stage["stage_id"], "status": "open"})


# --- Instructor bids (0013) --------------------------------------------------------------------

def _instructor(instructor_id: int) -> dict | None:
    with db.engine().connect() as conn:
        row = conn.execute(text("""SELECT id, first_name, last_name, email, phone_e164, status FROM instructors
                                    WHERE id = :i"""), {"i": instructor_id}).mappings().first()
    return dict(row) if row else None


def _portal_link() -> str:
    from flask import current_app
    return (current_app.config.get("PUBLIC_BASE_URL", "").rstrip("/") or "http://localhost:5000") + "/teach/open-classes"


def class_line(c: dict) -> str:
    """'Sat, Jan 16 · 9 am-1 pm · First Aid / CPR / AED · Henrico (Three Chopt), Richmond · Lead instructor'"""
    from ..filters import class_date, class_time
    from ..filters import teaching_role
    role = teaching_role(c["role"])
    day = class_date(c["starts_at"], c["time_zone"]).rsplit(",", 1)[0]
    return " · ".join([day, class_time(c["starts_at"], c["ends_at"], c["time_zone"]), c["course_name"],
                       f"{c['site_name']}, {c['city_name']}", role])


_OFFER_CLASS = """SELECT o.id, o.role, o.status, s.starts_at, s.ends_at, s.time_zone, cf.name AS course_name,
                         si.name AS site_name, m.name AS city_name
                    FROM class_offers o JOIN sessions s ON s.id = o.session_id
                    JOIN course_families cf ON cf.id = s.course_family_id JOIN sites si ON si.id = s.site_id
                    JOIN metros m ON m.id = s.metro_id"""


@handler("ghl", "instructor_open_classes")
def instructor_open_classes(job: dict) -> None:
    """The day's classes newly open to an instructor: the list and the portal link on their contact, then the tag
    (a GHL workflow emails them). Classes closed since the notice was queued are left out."""
    p = job["payload"]
    person = _instructor(p["instructor_id"])
    if person is None or not person["email"] or person["status"] != "active":
        return
    with db.engine().connect() as conn:
        rows = conn.execute(text(_OFFER_CLASS + " WHERE o.id = ANY(:ids) AND o.status = 'open' ORDER BY s.starts_at"),
                            {"ids": p["offer_ids"]}).mappings().all()
    if not rows:
        return
    ids = _field_ids()
    if not ids.get("contact_open_classes"):
        raise IntegrationError("GHL: no contact field for the open classes list. Press “Create missing fields in GHL” "
                               "on the Integrations page (it adds NBC Open Classes and NBC Portal Link), then Retry.",
                               retry=False)
    contact_id, _ = upsert_contact(person["first_name"], person["last_name"], person["email"], person["phone_e164"])
    lines = [class_line(dict(r)) for r in rows]
    set_contact_fields(contact_id, {"contact_open_classes": "\n".join(lines)[:2900],
                                    "contact_portal_link": _portal_link()})
    t = tags()
    add_tags(contact_id, [t["instructor"]])
    _retag(contact_id, t["instructor_open_classes"])
    with db.transaction() as conn:
        conn.execute(text("""
            INSERT INTO notifications (kind, audience, channel, provider, recipient, subject_type, subject_id,
                                       dedupe_key, status, sent_at)
            VALUES ('instructor_open_classes', 'instructor', 'email', 'ghl', :to, 'instructor', :i, :k, 'sent', now())
            ON CONFLICT (dedupe_key) DO NOTHING
        """), {"to": person["email"], "i": person["id"], "k": f"ghl:{job.get('idempotency_key') or job.get('id')}"})


@handler("ghl", "instructor_class_awarded")
def instructor_class_awarded(job: dict) -> None:
    """The instructor got the class they requested: the class on their contact, then the tag."""
    with db.engine().connect() as conn:
        r = conn.execute(text("""SELECT r.id, r.status, r.instructor_id, r.class_offer_id FROM class_offer_requests r
                                  WHERE r.id = :r"""), {"r": job["payload"]["request_id"]}).mappings().first()
        cls = conn.execute(text(_OFFER_CLASS + " WHERE o.id = :o"), {"o": r["class_offer_id"]}).mappings().first() if r else None
    if r is None or r["status"] != "awarded" or cls is None:
        return
    person = _instructor(r["instructor_id"])
    if person is None or not person["email"]:
        return
    ids = _field_ids()
    if not ids.get("contact_awarded_class"):
        raise IntegrationError("GHL: no contact field for the awarded class. Press “Create missing fields in GHL” on "
                               "the Integrations page (it adds NBC Awarded Class), then Retry.", retry=False)
    contact_id, _ = upsert_contact(person["first_name"], person["last_name"], person["email"], person["phone_e164"])
    set_contact_fields(contact_id, {"contact_awarded_class": class_line(dict(cls)),
                                    "contact_portal_link": _portal_link().replace("/open-classes", "")})
    t = tags()
    add_tags(contact_id, [t["instructor"]])
    _retag(contact_id, t["instructor_class_awarded"])
    with db.transaction() as conn:
        conn.execute(text("""
            INSERT INTO notifications (kind, audience, channel, provider, recipient, subject_type, subject_id,
                                       dedupe_key, status, sent_at)
            VALUES ('instructor_class_awarded', 'instructor', 'email', 'ghl', :to, 'class_offer_request', :r, :k,
                    'sent', now())
            ON CONFLICT (dedupe_key) DO NOTHING
        """), {"to": person["email"], "r": r["id"], "k": f"bids-awarded:{r['id']}"})


@handler("ghl", "instructor_password_link")
def instructor_password_link(job: dict) -> None:
    """A new instructor's "choose your password" link (live site only): the link on their contact, then the tag (a GHL
    workflow emails it). The link is made here, so a retry or a resend ends the earlier one."""
    from .. import password_setup
    if not password_setup.enabled():
        return
    with db.engine().connect() as conn:
        acct = conn.execute(text("""SELECT a.id, a.email, a.display_name, a.status, i.first_name, i.last_name, i.phone_e164
                                     FROM user_accounts a LEFT JOIN instructors i ON i.user_account_id = a.id
                                    WHERE a.id = :u"""), {"u": job["payload"]["user_id"]}).mappings().first()
    if acct is None or acct["status"] != "active":
        return
    if not _field_ids().get("contact_password_link"):
        raise IntegrationError("GHL: no contact field for the password link. Press “Create missing fields in GHL” on "
                               "the Integrations page (it adds NBC Password Link), then Retry.", retry=False)
    first, _, last = (acct["display_name"] or "").partition(" ")
    contact_id, _ = upsert_contact(acct["first_name"] or first, acct["last_name"] or last, acct["email"],
                                   acct["phone_e164"])
    with db.transaction() as conn:
        link = password_setup.new_link(conn, acct["id"])
    set_contact_fields(contact_id, {"contact_password_link": link})
    t = tags()
    add_tags(contact_id, [t["instructor"]])
    _retag(contact_id, t["instructor_set_password"])
    with db.transaction() as conn:
        conn.execute(text("""
            INSERT INTO notifications (kind, audience, channel, provider, recipient, subject_type, subject_id,
                                       dedupe_key, status, sent_at)
            VALUES ('instructor_password_link', 'instructor', 'email', 'ghl', :to, 'user_account', :u, :k, 'sent', now())
            ON CONFLICT (dedupe_key) DO NOTHING
        """), {"to": acct["email"], "u": acct["id"], "k": f"ghl:{job.get('idempotency_key') or job.get('id')}"})


# --- Credit codes (0024) ------------------------------------------------------------------------------------------

@handler("ghl", "credit_notice")
def credit_notice(job: dict) -> None:
    """A credit code for the person who turned their seat in ("issued"), for the friend they sent it to ("gift"), or
    a reminder that it's still unused ("reminder"): the code, what's left on it and until when on the contact, then
    the tag a GHL workflow emails from."""
    p = job["payload"]
    with db.engine().connect() as conn:
        c = conn.execute(text("""SELECT id, code, status, balance_cents, expires_at, issued_to_first_name,
                                        issued_to_email, gift_email, expires_at > now() AS live
                                   FROM credit_codes WHERE id = :id"""), {"id": p["credit_id"]}).mappings().first()
    if c is None or c["status"] == "void":
        return
    if p["kind"] == "reminder" and (c["status"] != "active" or not c["live"] or c["balance_cents"] <= 0):
        return
    ids = _field_ids()
    if not ids.get("contact_credit_code"):
        raise IntegrationError("GHL: no contact fields for credit codes. Press “Create missing fields in GHL” on the "
                               "Integrations page (it adds NBC Credit Code, Amount, Expires and From), then Retry.",
                               retry=False)
    if p["kind"] == "gift":
        if not c["gift_email"]:
            return
        contact_id, _ = upsert_contact(None, None, c["gift_email"], None)
    else:
        contact_id, _ = upsert_contact(c["issued_to_first_name"], None, c["issued_to_email"], None)
    values = {"contact_credit_code": c["code"], "contact_credit_amount": f"{c['balance_cents'] / 100:.2f}",
              "contact_credit_expires": c["expires_at"].strftime("%B %-d, %Y")}
    if p["kind"] == "gift" and ids.get("contact_credit_from"):
        values["contact_credit_from"] = c["issued_to_first_name"]
    set_contact_fields(contact_id, {k: v for k, v in values.items() if ids.get(k)})
    t = tags()
    _retag(contact_id, t[{"issued": "credit_issued", "gift": "credit_gift", "reminder": "credit_reminder"}[p["kind"]]])


# --- Confirm reminders (0025) --------------------------------------------------------------------------------------

@handler("ghl", "instructor_confirm_reminder")
def instructor_confirm_reminder(job: dict) -> None:
    """An assigned class the instructor hasn't confirmed: the class and a link straight to it on their contact, then
    the tag (a GHL workflow emails them). Nothing is sent if they confirmed, or the class changed hands, meanwhile."""
    with db.engine().connect() as conn:
        a = conn.execute(text("""
            SELECT a.id, a.role, a.status, a.confirmed_at, a.instructor_id, s.public_id, s.starts_at, s.ends_at,
                   s.time_zone, s.status AS class_status, cf.name AS course_name, si.name AS site_name,
                   m.name AS city_name
              FROM assignments a JOIN sessions s ON s.id = a.session_id
              JOIN course_families cf ON cf.id = s.course_family_id JOIN sites si ON si.id = s.site_id
              JOIN metros m ON m.id = s.metro_id
             WHERE a.id = :a"""), {"a": job["payload"]["assignment_id"]}).mappings().first()
    if a is None or a["status"] != "assigned" or a["confirmed_at"] is not None or a["class_status"] != "scheduled":
        return
    person = _instructor(a["instructor_id"])
    if person is None or not person["email"] or person["status"] != "active":
        return
    ids = _field_ids()
    if not ids.get("contact_confirm_class"):
        raise IntegrationError("GHL: no contact field for the class to confirm. Press “Create missing fields in GHL” "
                               "on the Integrations page (it adds NBC Confirm Class and NBC Confirm Link), then "
                               "Retry.", retry=False)
    contact_id, _ = upsert_contact(person["first_name"], person["last_name"], person["email"], person["phone_e164"])
    link = _portal_link().replace("/open-classes", f"/classes/{a['public_id']}")
    line = class_line(dict(a))
    if job["payload"].get("urgent"):          # 12/30 meeting: the 3-day reminders are urgent
        line = "URGENT, please confirm today: " + line
    values = {"contact_confirm_class": line}
    if ids.get("contact_confirm_link"):
        values["contact_confirm_link"] = link
    set_contact_fields(contact_id, values)
    t = tags()
    add_tags(contact_id, [t["instructor"]])
    _retag(contact_id, t["instructor_confirm_reminder"])


# --- The desk's messages and password resets (0026) -------------------------------------------------------------

def _need_field(name: str, label: str) -> None:
    if not _field_ids().get(name):
        raise IntegrationError(f"GHL: no contact field {label}. Press “Create missing fields in GHL” on the "
                               "Integrations page, then Retry.", retry=False)


@handler("ghl", "booking_message")
def booking_message(job: dict) -> None:
    """Customer service sends a student their confirmation again, a link to their receipt, or the Google review link:
    the booking's details (and the link) on the attendee's contact, then the tag its GHL workflow starts on."""
    from ..waitlist import base_url
    p = job["payload"]
    reg = _registration(p["registration_id"])
    if reg is None:
        return
    email = reg["attendee_email"]
    if is_practice_address(email):
        raise NotSent(f"{email} is a made-up test address; GHL is never sent one.")
    contact_id = upsert_contact(reg["attendee_first_name"], reg["attendee_last_name"], email,
                                reg["attendee_phone_e164"])[0]
    _booking_details(contact_id, [reg], paid_cents=reg["amount_paid_cents"] or None)
    t = tags()
    if p["kind"] == "receipt":
        _need_field("contact_receipt_link", "NBC Receipt Link")
        with db.engine().connect() as conn:
            order = conn.execute(text("SELECT o.public_id FROM orders o JOIN registrations r ON r.order_id = o.id "
                                      "WHERE r.id = :r"), {"r": reg["id"]}).scalar()
        set_contact_fields(contact_id, {"contact_receipt_link": f"{base_url()}/my/orders/{order}/receipt"})
        _retag(contact_id, t["send_receipt"])
    elif p["kind"] == "review":
        _need_field("contact_review_link", "NBC Review Link")
        with db.engine().connect() as conn:
            url = conn.execute(text("SELECT value FROM app_settings WHERE key = 'google_review_url'")).scalar()
        if not (url or "").strip():
            return
        set_contact_fields(contact_id, {"contact_review_link": url.strip()})
        _retag(contact_id, t["google_review"])
    else:
        _retag(contact_id, t["resend_confirmation"])


@handler("ghl", "password_reset")
def password_reset(job: dict) -> None:
    """A "choose a new password" link (asked for on the sign-in page, or sent by customer service): the link on the
    contact, then the tag. The link is made here, so a newer one ends the earlier ones."""
    from .. import password_setup
    with db.engine().connect() as conn:
        acct = conn.execute(text("SELECT id, email, display_name, status FROM user_accounts WHERE id = :u"),
                            {"u": job["payload"]["user_id"]}).mappings().first()
    if acct is None or acct["status"] != "active":
        return
    if is_practice_address(acct["email"]):
        raise NotSent(f"{acct['email']} is a made-up test address; GHL is never sent one.")
    _need_field("contact_password_link", "NBC Password Link")
    first, _, last = (acct["display_name"] or "").partition(" ")
    contact_id, _ = upsert_contact(first or None, last or None, acct["email"], None)
    with db.transaction() as conn:
        link = password_setup.new_link(conn, acct["id"]).replace("/welcome/", "/reset/")
        if job["payload"].get("notification_id"):
            conn.execute(text("UPDATE notifications SET status = 'sent', sent_at = now() WHERE id = :n"),
                         {"n": job["payload"]["notification_id"]})
    set_contact_fields(contact_id, {"contact_password_link": link})
    _retag(contact_id, tags()["password_reset"])


@handler("ghl", "team_alert_email")
def team_alert_email(job: dict) -> None:
    """A team alert for one member of the group it went to: the alert's text on their GHL contact, then the tag (the
    "NBC Team | Alert" workflow emails them). Nothing goes once the alert is handled."""
    from ..waitlist import base_url
    from .. import alerts
    if not alerts.engine_sends():
        return                       # 0032: the Ops Hub sends staff alerts; one queued before the switch is dropped
    p = job["payload"]
    with db.engine().connect() as conn:
        a = conn.execute(text("""
            SELECT t.id, t.desk, t.title, t.detail, t.handled_at, m.name AS city_name
              FROM team_alerts t LEFT JOIN metros m ON m.id = t.metro_id WHERE t.id = :a"""),
                         {"a": p["alert_id"]}).mappings().first()
        u = conn.execute(text("SELECT id, email, display_name, status FROM user_accounts WHERE id = :u"),
                         {"u": p["user_id"]}).mappings().first()
    if a is None or a["handled_at"] is not None or u is None or u["status"] != "active":
        return
    if is_practice_address(u["email"]):
        raise NotSent(f"{u['email']} is a made-up test address; GHL is never sent one.")
    _need_field("contact_alert_text", "NBC Alert Text")
    first, _, last = (u["display_name"] or "").partition(" ")
    contact_id, _ = upsert_contact(first or None, last or None, u["email"], None)
    body = "\n".join(x for x in (a["title"], a["detail"] or "", f"City: {a['city_name']}" if a["city_name"] else "",
                                  f"{base_url()}/admin/alerts?desk={a['desk']}") if x)
    set_contact_fields(contact_id, {"contact_alert_text": body[:2900]})
    _retag(contact_id, tags()["team_alert"])
    with db.transaction() as conn:
        conn.execute(text("""
            INSERT INTO notifications (kind, audience, channel, provider, recipient, subject_type, subject_id,
                                       dedupe_key, status, sent_at)
            VALUES ('team_alert', 'staff', 'email', 'ghl', :to, 'team_alert', :a, :k, 'sent', now())
            ON CONFLICT (dedupe_key) DO NOTHING
        """), {"to": u["email"], "a": a["id"], "k": f"alert-email:{a['id']}:{u['id']}"})


# --- Cancelled and changed classes, helper instructors released (0026) -------------------------------------------

def _student_contact(reg: dict) -> str:
    email = reg["attendee_email"]
    if is_practice_address(email):
        raise NotSent(f"{email} is a made-up test address; GHL is never sent one.")
    return upsert_contact(reg["attendee_first_name"], reg["attendee_last_name"], email, reg["attendee_phone_e164"])[0]


@handler("ghl", "class_cancelled_notice")
def class_cancelled_notice(job: dict) -> None:
    """NBC cancelled the student's class: the booking and its page (where moving is free) on the contact, the GHL
    stage moved to Displaced, then the tag (the "Class cancelled" email and text)."""
    reg = _registration(job["payload"]["registration_id"])
    if reg is None or reg["status"] != "displaced":
        return
    sync_registration({**job, "payload": {**job["payload"], "refresh": True}})
    contact_id = _student_contact(reg)
    _booking_details(contact_id, [reg])
    _retag(contact_id, tags()["class_cancelled"])


@handler("ghl", "class_change_notice")
def class_change_notice(job: dict) -> None:
    """The student's class was replaced by another (new date, time or place): the new class and the Accept link on the
    contact, then the tag. The link is made here, so a resend ends the earlier one."""
    from .. import class_changes
    p = job["payload"]
    with db.engine().connect() as conn:
        waiting = conn.execute(text("""SELECT cs.status, cc.to_session_id FROM class_change_seats cs
                                         JOIN class_changes cc ON cc.id = cs.class_change_id
                                        WHERE cs.class_change_id = :c AND cs.registration_id = :r"""),
                               {"c": p["change_id"], "r": p["registration_id"]}).mappings().first()
    reg = _registration(p["registration_id"])
    if reg is None or waiting is None or waiting["status"] != "waiting":
        return
    _need_field("contact_change_link", "NBC Change Link")
    contact_id = _student_contact(reg)
    new = _registration_in(reg, waiting["to_session_id"])
    _booking_details(contact_id, [new])
    with db.transaction() as conn:
        link = class_changes.new_link(conn, p["change_id"], reg["id"])
    set_contact_fields(contact_id, {"contact_change_link": link})
    _retag(contact_id, tags()["class_change"])


def _registration_in(reg: dict, session_id: int) -> dict:
    """The seat as it would be in another class (that class's date, time and place), for the change email."""
    with db.engine().connect() as conn:
        s = conn.execute(text("""
            SELECT s.starts_at, s.ends_at, s.time_zone, si.name AS site_name, si.address_line1, si.city AS site_city,
                   si.state_code AS site_state, si.postal_code
              FROM sessions s JOIN sites si ON si.id = s.site_id WHERE s.id = :s"""), {"s": session_id}).mappings().one()
    return {**reg, **dict(s)}


@handler("ghl", "instructor_class_notice")
def instructor_class_notice(job: dict) -> None:
    """An instructor's class was cancelled, changed, or lost its helper instructor at the cutoff: the class on their
    contact (field NBC Awarded Class, reused for the class in question), then the tag."""
    p = job["payload"]
    with db.engine().connect() as conn:
        a = conn.execute(text("""
            SELECT a.id, a.instructor_id, a.role, s.public_id, s.starts_at, s.ends_at, s.time_zone,
                   cf.name AS course_name, si.name AS site_name, m.name AS city_name
              FROM assignments a JOIN sessions s ON s.id = a.session_id
              JOIN course_families cf ON cf.id = s.course_family_id JOIN sites si ON si.id = s.site_id
              JOIN metros m ON m.id = s.metro_id
             WHERE a.id = :a"""), {"a": p["assignment_id"]}).mappings().first()
        to = None
        if p.get("change_id"):
            to = conn.execute(text("""
                SELECT s.public_id, s.starts_at, s.ends_at, s.time_zone, cf.name AS course_name, si.name AS site_name,
                       m.name AS city_name
                  FROM class_changes cc JOIN sessions s ON s.id = cc.to_session_id
                  JOIN course_families cf ON cf.id = s.course_family_id JOIN sites si ON si.id = s.site_id
                  JOIN metros m ON m.id = s.metro_id WHERE cc.id = :c"""), {"c": p["change_id"]}).mappings().first()
    if a is None:
        return
    person = _instructor(a["instructor_id"])
    if person is None or not person["email"]:
        return
    _need_field("contact_awarded_class", "NBC Awarded Class")
    contact_id, _ = upsert_contact(person["first_name"], person["last_name"], person["email"], person["phone_e164"])
    line = class_line(dict(a))
    if to is not None:
        line = f"{line}\nNow: {class_line({**dict(to), 'role': a['role']})}"
    elif p.get("was"):                       # changed in Airtable (12/29): the class above is the new time and place
        line = f"{line}\nWas: {p['was']}"
    set_contact_fields(contact_id, {"contact_awarded_class": line,
                                    "contact_portal_link": _portal_link().replace("/open-classes", "")})
    t = tags()
    tag = {"cancelled": "instructor_class_cancelled", "changed": "instructor_class_change",
           "helper_released": "co_instructor_released"}[p["kind"]]
    add_tags(contact_id, [t["instructor"]])
    _retag(contact_id, t[tag])


# --- Account emails the engine writes (0036) --------------------------------------------------

def _p(*lines: str) -> str:
    return "".join(f'<p style="margin:0 0 14px 0">{line}</p>' for line in lines if line)


def _password_box(email: str, pw: str | None) -> str:
    """How to sign in: the email and, for a new account, the temporary password."""
    import html as _h
    if not pw:
        return _p(f"Sign in with <b>{_h.escape(email)}</b> and your usual password (or “Forgot your password?” on "
                  "the sign-in page).")
    return ('<table role="presentation" cellpadding="0" cellspacing="0" width="100%" style="background:#f4f6fb;'
            'border-radius:10px;margin:0 0 14px 0"><tr><td style="padding:14px 18px;font-size:15px;line-height:1.6">'
            f'<b>Your sign-in</b><br>Email: {_h.escape(email)}<br>Temporary password: '
            f'<span style="font-family:monospace;font-size:17px;letter-spacing:1px"><b>{_h.escape(pw)}</b></span>'
            '<br><span style="color:#5a6785;font-size:13px">You\'ll choose your own password right after you sign '
            'in.</span></td></tr></table>')


def _details_box(text_: str) -> str:
    import html as _h
    return ('<table role="presentation" cellpadding="0" cellspacing="0" width="100%" style="border:1px solid #dde3ef;'
            'border-radius:10px;margin:0 0 14px 0"><tr><td style="padding:14px 18px;font-size:15px;line-height:1.6">'
            + "<br>".join(_h.escape(x) for x in text_.splitlines()) + "</td></tr></table>")


def account_message_content(job: dict) -> dict | None:
    """The words of one account email -> {email, first, last, phone, subject, eyebrow, heading, body, button, link},
    or None when there's nothing to send. Makes the temporary password (a new account), so call it once per send."""
    import html as _h
    from .. import account_setup
    from ..waitlist import base_url
    p = job["payload"]
    kind, uid = p["kind"], p["user_id"]
    with db.engine().connect() as conn:
        acct = conn.execute(text("SELECT id, email, display_name, status FROM user_accounts WHERE id = :u"),
                            {"u": uid}).mappings().first()
    if acct is None or acct["status"] != "active":
        return None
    first, _, last = (acct["display_name"] or "").partition(" ")
    out = {"email": acct["email"], "first": first, "last": last, "phone": None}
    site = base_url()
    sign_in = f"{site}/sign-in?email={acct['email']}"
    pw = None
    if kind != "welcome":
        with db.transaction() as conn:
            pw = account_setup.issue_temp_password(conn, uid)
    hi = f"Hi {_h.escape(first or 'there')},"
    if kind == "welcome":
        out.update(subject="Welcome to Nation's Best CPR", eyebrow="Your account", heading="Welcome aboard",
                   body=_p(hi, "Your Nation's Best CPR account is ready. Book a class, see your classes and find your "
                           "certificates any time from your account.",
                           f"You sign in with <b>{_h.escape(acct['email'])}</b> and the password you chose."),
                   button="Find a class", link=f"{site}/")
    elif kind in ("booked_for_you", "phone_booking"):
        reg = _registration(p["registration_id"])
        if reg is None or reg["status"] not in ("confirmed", "awaiting_payment"):
            return None
        out["phone"] = reg["attendee_phone_e164"]
        details = class_details([reg], paid_cents=None)
        if kind == "booked_for_you":
            who = _h.escape(f"{reg['buyer_first_name']} {reg['buyer_last_name']}".strip())
            out.update(subject=f"{reg['buyer_first_name']} booked you a CPR class",
                       eyebrow="You're booked", heading="A seat is waiting for you",
                       body=_p(hi, f"{who} booked you a seat with Nation's Best CPR."
                               + (" It's paid for, so there's nothing to buy." if reg["status"] == "confirmed"
                                  else "")) + _details_box(details) + _password_box(acct["email"], pw)
                       + _p("Your account shows the class, directions, what to bring and, afterwards, your "
                            "certificate."),
                       button="Sign in to see my class", link=sign_in)
        else:
            pay = p.get("payment_url") or f"{site}/my/bookings/{reg['public_id']}"
            out.update(subject="Your Nation's Best CPR booking: set up and pay", eyebrow="Almost booked",
                       heading="Your seat is held",
                       body=_p(hi, "Thanks for calling Nation's Best CPR. We're holding this seat for you:")
                       + _details_box(details) + _password_box(acct["email"], pw)
                       + _p("Two quick steps: sign in to set up your account, then pay for your seat with the "
                            "button below. Your seat is confirmed once it's paid."),
                       button="Pay for my seat", link=pay)
    elif kind == "company_contact":
        code = p.get("code", "")
        out.update(subject="Your Nation's Best CPR company code", eyebrow="Company account",
                   heading="Your company code is ready",
                   body=_p(hi, f"Your company code for <b>{_h.escape(p.get('company', ''))}</b> is ready: "
                           f'<span style="font-family:monospace;font-size:17px"><b>{_h.escape(code)}</b></span> '
                           f"({int(p.get('seats') or 0)} seats).",
                           "Your staff enter the code when they book, and nothing is charged for those seats. Your "
                           "account shows who has used it and their certificates.")
                   + _password_box(acct["email"], pw),
                   button="Sign in to my company page", link=f"{site}/sign-in?email={acct['email']}&next=/my/company")
    else:
        return None
    return out


@handler("ghl", "account_message")
def account_message(job: dict) -> None:
    """One account email: its words on the contact's NBC Message fields, then the nbc-engine-message tag (GHL's
    "Engine message" workflow sends them in the branded layout)."""
    email = db.fetch_value("SELECT email FROM user_accounts WHERE id = :u", u=job["payload"]["user_id"])
    if email and is_practice_address(email):
        raise NotSent(f"{email} is a made-up test address; GHL is never sent one.")
    for key, label in (("contact_message_subject", "NBC Message Subject"), ("contact_message_body", "NBC Message Body"),
                       ("contact_message_link", "NBC Message Link")):
        _need_field(key, label)
    m = account_message_content(job)
    if m is None:
        return
    contact_id, made = upsert_contact(m["first"] or None, m["last"] or None, m["email"], m["phone"])
    if made:
        # This email made the GHL contact: their first booking still counts as a new customer (sync_registration).
        with db.transaction() as conn:
            conn.execute(text("""
                INSERT INTO notifications (kind, audience, channel, provider, recipient, dedupe_key, status, sent_at)
                VALUES ('ghl_contact_by_account_email', 'customer', 'email', 'ghl', :to, :d, 'sent', now())
                ON CONFLICT (dedupe_key) DO NOTHING
            """), {"to": m["email"].lower(), "d": f"contact-made:{m['email'].lower()}"})
    body = m["body"]
    if len(body) > 2900:                       # GHL's text fields hold about 3,000 characters
        body = body[:2900]
    set_contact_fields(contact_id, {"contact_message_subject": m["subject"], "contact_message_eyebrow": m["eyebrow"],
                                    "contact_message_heading": m["heading"], "contact_message_body": body,
                                    "contact_message_button": m["button"], "contact_message_link": m["link"]})
    _retag(contact_id, tags()["engine_message"])
    with db.transaction() as conn:
        if job["payload"].get("registration_id") and job["payload"]["kind"] == "booked_for_you":
            conn.execute(text("""
                INSERT INTO notifications (kind, audience, channel, provider, recipient, subject_type, subject_id,
                                           dedupe_key, status, sent_at)
                VALUES ('attendee_invite', 'customer', 'email', 'ghl', :to, 'registration', :r, :d, 'sent', now())
                ON CONFLICT (dedupe_key) DO NOTHING
            """), {"to": m["email"], "r": job["payload"]["registration_id"],
                   "d": f"invite:{job['payload']['registration_id']}:{uuid.uuid4().hex}"})
        conn.execute(text("""
            INSERT INTO notifications (kind, audience, channel, provider, recipient, subject_type, subject_id,
                                       dedupe_key, status, sent_at)
            VALUES (:k, 'customer', 'email', 'ghl', :to, 'user_account', :u, :d, 'sent', now())
            ON CONFLICT (dedupe_key) DO NOTHING
        """), {"k": f"account_{job['payload']['kind']}", "to": m["email"], "u": job["payload"]["user_id"],
               "d": f"acct-msg:{job['payload']['user_id']}:{uuid.uuid4().hex}"})
