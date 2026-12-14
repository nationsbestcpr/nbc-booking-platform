"""The Associate Partner application: its own track, separate from the vendor application.

Applicants start in the same place (/become-a-vendor) and choose Vendor, Vendor + Associate Partner, or Associate
Partner only. The Associate Partner program (its Associate Partner Coordinator), not Vendor Relations, runs this
track, at its own pace:

    Application sent -> Call with the Associate Partner Coordinator -> Red Cross agreement -> Finalized

Pages name roles, never people (Recruiting meeting, 12/11).

The statuses are a fixed list (the database refuses others); a staff change always carries a note, and can carry a
message the applicant reads on their Associate Partner tab. Applying to the program grants nothing: roles come from
an admin, as for every account.
"""

from __future__ import annotations

import hashlib
import re
import secrets

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from . import db

CONTACT = {"name": "the Associate Partner program", "phone": "434-200-8442",
           "email": "vendorrelations@nationsbestcpr.com", "hours": "Monday to Friday, 8 am to 5:30 pm Eastern"}

BUSINESS_STATUS = [("running", "I already run a CPR training business"),
                   ("starting", "I'm starting one")]
YEARLY_STUDENTS = [("under_100", "Under 100"), ("100_499", "100 to 499"), ("500_1999", "500 to 1,999"),
                   ("2000_plus", "2,000 or more")]
CALL_TIMES = [("mornings", "Mornings"), ("afternoons", "Afternoons"), ("evenings", "Evenings")]
# From the ARC Associate Agreement form (nationsbestcpr.com/arc-associates), 12/11.
LIABILITY_INSURANCE = [("yes", "Yes"),
                       ("by_agreement", "No, but I will have it by the time I sign my Red Cross Associate agreement")]
RED_CROSS_INSTRUCTOR = [("yes", "Yes"),
                        ("will_bridge", "No, but I will have completed the free Instructor Bridge before signing my "
                                        "Red Cross Associate agreement")]
GROWTH_SUPPORT = [("certifications_only", "Just the cheaper certifications is enough"),
                  ("group_calls", "I'd like group calls for training and talking with other CPR business owners"),
                  ("marketing", "I need help with marketing: getting more customers"),
                  ("operations", "I need help with running my business: operations and processes"),
                  ("other", "Other")]


def form_lists() -> dict:
    """The answer lists the Associate Partner questions need (templates)."""
    return {"business_status": BUSINESS_STATUS, "yearly_students": YEARLY_STUDENTS, "call_times": CALL_TIMES,
            "liability_insurance": LIABILITY_INSURANCE, "red_cross_instructor": RED_CROSS_INSTRUCTOR,
            "growth_support": GROWTH_SUPPORT}


def check_terms(form, v: dict, e: dict) -> None:
    """The Associate terms and the typed signature (the account form; the application form checks its own)."""
    if form.get("associate_terms_agree") != "yes":
        e["associate_terms_agree"] = "Read the Associate Partner terms and tick the box to agree."
    name = re.sub(r"\s+", " ", (form.get("signature_name") or "").strip())[:160]
    full = f"{v.get('first_name', '')} {v.get('last_name', '')}".strip()
    if not name:
        e["signature_name"] = "Type your full name to sign."
    elif name.lower() != re.sub(r"\s+", " ", full).lower():
        e["signature_name"] = f"Type your name as it is on your application: {full}."
    v["signature_name"] = name or None
    v["sms_transactional"] = form.get("sms_transactional") == "yes"
    v["sms_marketing"] = form.get("sms_marketing") == "yes"


def terms() -> str:
    """The Associate Partner terms applicants sign (Recruiting settings: associate_terms)."""
    return db.fetch_value("SELECT value #>> '{}' FROM app_settings WHERE key = 'associate_terms'") or ""


def terms_version(text_: str) -> str:
    return hashlib.sha256(text_.encode()).hexdigest()[:12]

# code -> (label, open?, what the applicant reads, what it means for staff)
STATUSES: dict[str, tuple[str, bool, str, str]] = {
    "applied": ("Application sent", True,
                "We have your Associate Partner application. Our Associate Partner Coordinator will call you to go over the program.",
                "New. Next: the Associate Partner Coordinator calls to go over the program, its benefits and the requirements."),
    "call_booked": ("Call booked", True,
                    "Your call with the Associate Partner Coordinator is booked.",
                    "The call with the Associate Partner Coordinator is scheduled."),
    "requirements": ("Completing requirements", True,
                     "Thanks for your call. Complete the requirements the Associate Partner Coordinator went over with "
                     "you; they'll help with anything you need.",
                     "Call done. The applicant is gathering the requirements."),
    "forwarded": ("Forwarded to the Red Cross", True,
                  "Your information has gone to the American Red Cross. They'll contact you directly to complete "
                  "your Associate agreement.",
                  "Sent to the American Red Cross; they contact the applicant for the Associate agreement."),
    "red_cross_signed": ("Red Cross agreement signed", True,
                         "Your Associate agreement with the American Red Cross is signed. We're finalizing your setup.",
                         "The Red Cross agreement is signed. Next: finalize the setup."),
    "active": ("Active", False,
               "You're a Nation's Best CPR Associate Partner. Welcome aboard!",
               "Finalized: an active Associate Partner."),
    "not_approved": ("Not moving forward", False,
                     "Thank you for your interest. We're not able to move forward with your Associate Partner "
                     "application at this time.",
                     "Closed: not moving forward."),
    "withdrawn": ("Withdrawn", False,
                  "Your Associate Partner application was withdrawn. To apply again, contact us.",
                  "Closed: the applicant withdrew."),
}
CLOSED = ("not_approved", "withdrawn")
STATUS_LABELS = {k: v[0] for k, v in STATUSES.items()}

# The applicant's journey on their Associate Partner tab.
JOURNEY = [
    ("Application sent", "Your answers are in."),
    ("Call with the Associate Partner Coordinator", "The Associate Partner Coordinator walks you through the program, its benefits and the requirements, and helps you "
                        "complete them."),
    ("Red Cross agreement", "We forward your information to the American Red Cross. They contact you directly to "
                            "complete your Associate agreement."),
    ("Finalized", "We finalize your setup and you're an Associate Partner."),
]
# status -> (journey step it's on, 0-based; what the applicant does next)
NEXT_STEPS = {
    "applied": (1, ["Our Associate Partner Coordinator will call you to go over the program. Keep an eye on your phone and email."]),
    "call_booked": (1, ["Join your call with the Associate Partner Coordinator at the time you booked. Bring your questions."]),
    "requirements": (1, ["Complete the requirements the Associate Partner Coordinator went over with you.",
                         "The Associate Partner Coordinator forwards your information to the American Red Cross when they're done."]),
    "forwarded": (2, ["The American Red Cross will contact you directly to complete your Associate agreement.",
                      "Nothing to do with us until then."]),
    "red_cross_signed": (3, ["We're finalizing your setup. We'll let you know when it's done."]),
    "active": (4, ["You're all set."]),
}

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_URL = re.compile(r"^(https?://)?[\w.-]+\.[a-z]{2,}(/\S*)?$", re.I)
_REF_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"

ALREADY_APPLIED = ("We already have an Associate Partner application from this email. Sign in with it to see where "
                   "it stands.")


def check_answers(form, v: dict, e: dict) -> None:
    """The Associate Partner questions (their step on the form, or the form on the account page) into v / e."""
    v["business_name"] = (form.get("business_name") or "").strip()[:160]
    if not v["business_name"]:
        e["business_name"] = "Enter your business name. Starting one? Enter the name you plan to use."
    site = (form.get("business_website") or "").strip()[:200]
    if site and not _URL.match(site):
        e["business_website"] = "Enter a web address like example.com, or leave it empty."
    v["business_website"] = site or None
    v["business_status"] = form.get("business_status")
    if v["business_status"] not in {k for k, _ in BUSINESS_STATUS}:
        e["business_status"] = "Tell us whether you already run a CPR training business."
    v["yearly_students"] = form.get("yearly_students")
    if v["yearly_students"] not in {k for k, _ in YEARLY_STUDENTS}:
        e["yearly_students"] = "About how many students do you certify (or expect to) in a year?"
    v["call_times"] = [t for t, _ in CALL_TIMES if t in form.getlist("call_times")]
    if not v["call_times"]:
        e["call_times"] = "Choose when the Associate Partner Coordinator can call you."
    v["questions"] = (form.get("associate_questions") or "").strip()[:2000] or None
    raw = (form.get("certs_last_year") or "").replace(",", "").strip()
    v["certs_last_year"] = int(raw) if raw.isdigit() and int(raw) <= 1000000 else None
    if raw and v["certs_last_year"] is None:
        e["certs_last_year"] = "Enter a number, or leave it empty."
    for name, choices, message in (
            ("liability_insurance", LIABILITY_INSURANCE, "Tell us whether you have general liability insurance."),
            ("red_cross_instructor", RED_CROSS_INSTRUCTOR, "Tell us whether you're a Red Cross instructor."),
            ("growth_support", GROWTH_SUPPORT, "Choose how we can support your growth.")):
        v[name] = form.get(name)
        if v[name] not in {k for k, _ in choices}:
            e[name] = message
    v["growth_support_other"] = ((form.get("growth_support_other") or "").strip()[:300] or None
                                 if v.get("growth_support") == "other" else None)
    if v.get("growth_support") == "other" and not v["growth_support_other"]:
        e["growth_support_other"] = "Tell us how we can support you."


def _reference() -> str:
    return "AP-" + "".join(secrets.choice(_REF_ALPHABET) for _ in range(6))


def _hash(raw: str) -> bytes:
    return hashlib.sha256(raw.encode()).digest()


class AlreadyApplied(Exception):
    """The email already has an open Associate Partner application (the database refused a second one)."""


def insert(conn, v: dict, *, user_id: int | None, vendor_application_id: int | None, client_ip: str | None,
           video_watched: bool, sign_in_hours: int | None = None) -> dict:
    """Save an Associate Partner application in the caller's transaction. v: the answers (about you, location,
    certifications and the Associate questions). Returns {id, reference, follow_token}; follow_token only with
    sign_in_hours (sent from a frame on another website, and no vendor application carries the link)."""
    row = {k: v.get(k) for k in (
        "first_name", "last_name", "email", "phone", "heard_from", "referred_by", "city", "state_code", "postal_code",
        "instructor_stage", "certifying_orgs", "courses", "red_cross_login_email", "business_name",
        "business_website", "business_status", "yearly_students", "call_times", "questions", "source_page",
        "certs_last_year", "liability_insurance", "red_cross_instructor", "growth_support", "growth_support_other",
        "signature_name", "terms_version")}
    row["certifying_orgs"] = row["certifying_orgs"] or []
    row["courses"] = row["courses"] or []
    for attempt in range(5):
        point = conn.begin_nested()
        try:
            saved = conn.execute(text("""
                INSERT INTO associate_applications (reference, vendor_application_id, user_account_id, first_name,
                    last_name, email, phone, heard_from, referred_by, city, state_code, postal_code, instructor_stage,
                    certifying_orgs, courses, red_cross_login_email, business_name, business_website, business_status,
                    yearly_students, call_times, questions, source_page, video_watched_at, attested_at, client_ip,
                    certs_last_year, liability_insurance, red_cross_instructor, growth_support, growth_support_other,
                    signature_name, signed_at, terms_version, sms_transactional, sms_marketing)
                VALUES (:reference, :vendor, :user, :first_name, :last_name, :email, :phone, :heard_from, :referred_by,
                    :city, :state_code, :postal_code, :instructor_stage, :certifying_orgs, :courses,
                    :red_cross_login_email, :business_name, :business_website, :business_status, :yearly_students,
                    :call_times, :questions, :source_page, CASE WHEN :video THEN now() END, now(), CAST(:ip AS inet),
                    :certs_last_year, :liability_insurance, :red_cross_instructor, :growth_support,
                    :growth_support_other, :signature_name, CASE WHEN CAST(:signature_name AS text) IS NOT NULL THEN now() END,
                    :terms_version, :smst, :smsm)
                RETURNING id, public_id, reference
            """), {**row, "reference": _reference(), "vendor": vendor_application_id, "user": user_id,
                   "video": video_watched, "ip": client_ip, "smst": bool(v.get("sms_transactional")),
                   "smsm": bool(v.get("sms_marketing"))}).mappings().one()
            point.commit()
            break
        except IntegrityError as exc:
            point.rollback()
            if "associate_applications_one_open" in str(exc.orig):
                raise AlreadyApplied() from exc
            if "associate_applications_reference_key" in str(exc.orig) and attempt < 4:
                continue
            raise
    conn.execute(text("""
        INSERT INTO associate_application_events (associate_application_id, kind, to_status, note)
        VALUES (:a, 'submitted', 'applied', :n)
    """), {"a": saved["id"], "n": "Sent with the vendor application." if vendor_application_id else None})
    follow = None
    if sign_in_hours:
        follow = secrets.token_urlsafe(32)
        conn.execute(text("""
            UPDATE associate_applications SET follow_token_hash = :h,
                   follow_token_expires_at = now() + make_interval(hours => :hr) WHERE id = :a
        """), {"h": _hash(follow), "hr": sign_in_hours, "a": saved["id"]})
    return {**dict(saved), "follow_token": follow}


def by_follow_token(raw: str) -> dict | None:
    if not raw or len(raw) > 100:
        return None
    return db.fetch_one("""
        SELECT id, reference, first_name, email, user_account_id FROM associate_applications
         WHERE follow_token_hash = :h AND follow_token_expires_at > now()
    """, h=_hash(raw))


def use_follow_token(conn, app_id: int) -> None:
    conn.execute(text("UPDATE associate_applications SET follow_token_hash = NULL, follow_token_expires_at = NULL "
                      "WHERE id = :a"), {"a": app_id})


def existing(email: str, user_id: int | None = None) -> dict | None:
    """An open Associate Partner application with this email (or on this account)."""
    return db.fetch_one("""
        SELECT id, reference, status, submitted_at FROM associate_applications
         WHERE status NOT IN ('not_approved', 'withdrawn')
           AND (lower(email) = lower(:e) OR (CAST(:u AS bigint) IS NOT NULL AND user_account_id = :u))
         ORDER BY submitted_at DESC LIMIT 1
    """, e=email or "", u=user_id)


def for_account(user) -> dict | None:
    """The newest Associate Partner application this account has. Ties one with the same, confirmed email first."""
    if user.email_verified:
        with db.transaction() as conn:
            tied = conn.execute(text("""
                UPDATE associate_applications SET user_account_id = :u
                 WHERE lower(email) = lower(:e) AND user_account_id IS NULL RETURNING id
            """), {"u": user.id, "e": user.email}).scalars().all()
            for app_id in tied:
                conn.execute(text("""
                    INSERT INTO associate_application_events (associate_application_id, kind, note)
                    VALUES (:a, 'account', 'Tied to the account with the same confirmed email.')
                """), {"a": app_id})
    return db.fetch_one("""
        SELECT * FROM associate_applications WHERE user_account_id = :u ORDER BY submitted_at DESC LIMIT 1
    """, u=user.id)


def has_application(user) -> bool:
    """Whether this account has (or would be tied to) an Associate Partner application. Once per request."""
    from flask import g
    if not hasattr(g, "_associate_app"):
        g._associate_app = db.fetch_value("""
            SELECT status FROM associate_applications
             WHERE user_account_id = :u OR (:verified AND lower(email) = lower(:e) AND user_account_id IS NULL)
             ORDER BY submitted_at DESC LIMIT 1
        """, u=user.id, verified=bool(user.email_verified), e=user.email or "")
    return g._associate_app is not None


def open_status(user) -> str | None:
    has_application(user)
    from flask import g
    return g._associate_app if g._associate_app not in (None, *CLOSED, "active") else None


def set_status(conn, app_id: int, status: str, note: str, actor_user_id: int, message: str | None) -> str:
    """A staff status change (the row locked by the caller). Returns the old status."""
    old = conn.execute(text("SELECT status FROM associate_applications WHERE id = :a FOR NO KEY UPDATE"),
                       {"a": app_id}).scalar_one()
    conn.execute(text("UPDATE associate_applications SET status = :s WHERE id = :a"), {"s": status, "a": app_id})
    conn.execute(text("""
        INSERT INTO associate_application_events (associate_application_id, kind, from_status, to_status, note,
                                                  actor_user_id)
        VALUES (:a, 'status', :f, :t, :n, :u)
    """), {"a": app_id, "f": old, "t": status, "n": note, "u": actor_user_id})
    if message:
        conn.execute(text("""
            INSERT INTO associate_application_events (associate_application_id, kind, note, for_applicant, actor_user_id)
            VALUES (:a, 'note', :n, true, :u)
        """), {"a": app_id, "n": message, "u": actor_user_id})
    return old
