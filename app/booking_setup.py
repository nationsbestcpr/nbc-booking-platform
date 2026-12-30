"""What the booking page asks and offers, set up by staff (no code change needed).

    questions_for(session)   active booking questions for this class: {'attendee': [...], 'booking': [...]}
    addons_for(session)      add-ons shown on this class's booking page: {'seat': [...], 'booking': [...]}
    bring_a_friend()         {'enabled', 'discount_cents', 'price_cents', 'family_ids'} from Business settings
    bring_a_friend_for(s)    the same, switched off for a course that doesn't offer it
    read_answers(...)        the answers in a submitted form, checked against the questions
    same_course_clashes(...) emails that already have this course within the 18-month window

Questions and add-ons live in booking_questions / addons (Admin → Booking
questions, Add-ons). A question or add-on with no course rows applies to every
course; a question may also be limited to blended or classroom classes, and so may each course of an add-on
(0030: course + format is an Enrollware course type, e.g. healthcare CEUs only with in-class First Aid/CPR/AED).
"""

from __future__ import annotations

import re

from typing import Mapping

from . import db

KINDS = {"short_text": "Short answer", "long_text": "Paragraph", "yes_no": "Yes or no", "choice": "Pick one"}
ASKED_FOR = {"attendee": "Each attendee", "booking": "Once per booking"}
MAX_ANSWER = 1000


def setting(key: str, default=None):
    value = db.fetch_value("SELECT value FROM app_settings WHERE key = :k", k=key)
    return default if value is None else value


def bring_a_friend() -> dict:
    """Bring a Friend: on or off, and the friend's price: a set price (bring_a_friend_price_cents, 0026: e.g. $75,
    changed by staff in Business settings for a $65 month) or, when that's empty, the class price less a discount."""
    discount = setting("bring_a_friend_discount_cents")
    price = setting("bring_a_friend_price_cents")
    courses = setting("bring_a_friend_courses")
    family_ids = None
    if isinstance(courses, list):       # 0030: as on Enrollware, not with Instructor Training
        family_ids = {r["id"] for r in db.fetch_all("SELECT id FROM course_families WHERE code = ANY(:c)",
                                                    c=[str(c) for c in courses])}
    return {"enabled": bool(setting("bring_a_friend_enabled", False)),
            "discount_cents": int(discount) if isinstance(discount, (int, float)) and discount > 0 else 0,
            "price_cents": int(price) if isinstance(price, (int, float)) and price >= 0 else None,
            "family_ids": family_ids}


def bring_a_friend_for(session: Mapping | None) -> dict:
    """bring_a_friend(), switched off for a class whose course doesn't offer it (bring_a_friend_courses)."""
    cfg = bring_a_friend()
    if cfg["family_ids"] is not None and (session is None or session.get("course_family_id") not in cfg["family_ids"]):
        cfg = {**cfg, "enabled": False}
    return cfg


def friend_price(price_cents: int) -> int:
    cfg = bring_a_friend()
    if cfg["price_cents"] is not None:
        return min(price_cents, cfg["price_cents"])
    return max(price_cents - cfg["discount_cents"], 0)


def business_tiers() -> list[dict]:
    """Business booking price tiers (0041, Business settings "business_price_tiers"): a list of
    {"min_seats": n, "percent_off": p} or {"min_seats": n, "off_cents": c}, the discount per seat once a business
    books at least n seats. Empty: business seats cost the same as individual ones."""
    raw = setting("business_price_tiers", [])
    tiers = []
    for t in raw if isinstance(raw, list) else []:
        try:
            n = int(t.get("min_seats"))
            pct, off = t.get("percent_off"), t.get("off_cents")
            if n >= 2 and ((pct is not None and 0 < float(pct) <= 100) or (off is not None and int(off) > 0)):
                tiers.append({"min_seats": n, "percent_off": float(pct) if pct is not None else None,
                              "off_cents": int(off) if off is not None and pct is None else None})
        except (TypeError, ValueError, AttributeError):
            continue
    return sorted(tiers, key=lambda t: t["min_seats"])


def business_price(price_cents: int, seats: int) -> tuple[int, dict | None]:
    """The per-seat price for a business booking of this many seats, and the tier that set it."""
    best = None
    for t in business_tiers():
        if seats >= t["min_seats"]:
            best = t
    if not best:
        return price_cents, None
    off = round(price_cents * best["percent_off"] / 100) if best["percent_off"] is not None else best["off_cents"]
    return max(price_cents - off, 0), best


def tier_label(t: dict) -> str:
    off = f"{t['percent_off']:g}% off" if t.get("percent_off") is not None else f"${t['off_cents'] / 100:,.2f} off"
    return f"{t['min_seats']}+ seats: {off} each"


def questions_for(session: Mapping) -> dict[str, list[dict]]:
    rows = db.fetch_all("""
        SELECT q.id, q.label, q.help_text, q.kind, q.choices, q.is_required, q.asked_for, q.follow_up
          FROM booking_questions q
         WHERE q.is_active
           AND (q.delivery_mode IS NULL OR q.delivery_mode = :mode)
           AND (NOT EXISTS (SELECT 1 FROM booking_question_courses c WHERE c.question_id = q.id)
                OR EXISTS (SELECT 1 FROM booking_question_courses c
                            WHERE c.question_id = q.id AND c.course_family_id = :fam))
         ORDER BY q.sort_order, q.id
    """, mode=session["delivery_mode"], fam=session["course_family_id"])
    return {"attendee": [q for q in rows if q["asked_for"] == "attendee"],
            "booking": [q for q in rows if q["asked_for"] == "booking"]}


def addons_for(session: Mapping) -> dict[str, list[dict]]:
    rows = db.fetch_all("""
        SELECT a.id, a.code, a.name, a.description, a.price_cents, a.per, a.ships, a.books_virtual_course
          FROM addons a
         WHERE a.show_on_booking_page
           AND (NOT EXISTS (SELECT 1 FROM addon_courses c WHERE c.addon_id = a.id)
                OR EXISTS (SELECT 1 FROM addon_courses c WHERE c.addon_id = a.id AND c.course_family_id = :fam
                              AND (c.delivery_mode IS NULL OR c.delivery_mode = :mode)))
         ORDER BY a.sort_order, a.name
    """, fam=session["course_family_id"], mode=session.get("delivery_mode"))
    from . import virtual
    for a in rows:
        # 0033: an add-on that comes with a seat in a virtual class lists the classes it can book.
        a["classes"] = virtual.classes_for_addon(a["books_virtual_course"]) if a.get("books_virtual_course") else []
    return {"seat": [a for a in rows if a["per"] == "seat"], "booking": [a for a in rows if a["per"] == "booking"]}


def read_answers(form: Mapping[str, str], questions: list[dict], suffix: str, who: str, *,
                 optional: bool = False) -> tuple[dict[int, str], str | None]:
    """Answers named q<id>_<suffix> in the form. Returns ({question id: answer}, error or None).
    `who` names the person in the error ("Seat 2", "Your friend", "This booking"). optional: someone else's seat
    (12/30), where a required question may be left for them."""
    answers: dict[int, str] = {}
    for q in questions:
        raw = (form.get(f"q{q['id']}_{suffix}") or "").strip()
        if q["kind"] == "yes_no" and raw not in ("", "Yes", "No"):
            raw = ""
        if q["kind"] == "choice" and raw and raw not in (q["choices"] or []):
            raw = ""
        if not raw:
            if q["is_required"] and not optional:
                return answers, f"{who}: answer “{q['label']}”."
            continue
        if q.get("follow_up") == "contact" and raw == "Yes":
            # 0041: a Yes names the person (the certificate copy question): "Yes: Name <email>".
            name = re.sub(r"\s+", " ", form.get(f"q{q['id']}_{suffix}_name") or "").strip()[:120]
            email = (form.get(f"q{q['id']}_{suffix}_email") or "").strip().lower()[:200]
            if not name or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
                return answers, f"{who}: give the name and email of the person who should receive the copy."
            raw = f"Yes: {name} <{email}>"
        answers[q["id"]] = raw[:MAX_ANSWER]
    return answers, None


def read_addons(form: Mapping[str, str], addons: list[dict], suffix: str) -> list[int]:
    return [a["id"] for a in addons if form.get(f"addon{a['id']}_{suffix}") == "yes"]


def same_course_clashes(session_id: int, emails: list[str]) -> list[dict]:
    """Emails that already have a seat in this course within the same-course window
    (the database refuses those seats; this finds them first to say which person)."""
    months = setting("same_course_block_months", 0)
    if not isinstance(months, int) or months <= 0 or not emails:
        return []
    return db.fetch_all("""
        SELECT DISTINCT ON (r.attendee_email) r.attendee_email AS email, cf.name AS course_name,
               s.starts_at, s.time_zone, :months AS months
          FROM sessions me
          JOIN course_families cf ON cf.id = me.course_family_id
          JOIN sessions s ON s.course_family_id = me.course_family_id
          JOIN registrations r ON r.session_id = s.id
         WHERE me.id = :sid AND r.attendee_email = ANY(CAST(:emails AS citext[]))
           AND s.starts_at > me.starts_at - make_interval(months => :months)
           AND s.starts_at < me.starts_at + make_interval(months => :months)
           AND (r.status IN ('awaiting_payment', 'confirmed', 'completed', 'displaced')
                OR (r.status = 'pending' AND EXISTS (SELECT 1 FROM seat_holds h WHERE h.id = r.seat_hold_id
                                                       AND h.status = 'active' AND h.expires_at > now())))
         ORDER BY r.attendee_email, s.starts_at
    """, sid=session_id, emails=[e.lower() for e in emails], months=months)
