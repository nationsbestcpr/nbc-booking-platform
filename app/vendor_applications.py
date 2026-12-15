"""The instructor application (vendor, vendor + Associate Partner, or Associate Partner only): its questions, its
checks on what's sent, and saving it. The Associate Partner track itself is app/associate_applications.py.

The form (/become-a-vendor, app/blueprints/vendors.py) is a step-by-step page that can be embedded on
nationsbestcpr.com. Everything it asks is defined here, so the page, the server's checks and the staff
view read the same lists.

What happens on submit: the answers and the uploads are checked (required answers, typed upload
slots, PDFs and photos only, 10 MB a file, certificates not yet expired), then saved in one
transaction as a vendor_applications row with status 'applied' and one vendor_application_documents
row per file ('received'). The automatic document checks (AI reading, the 2-hour drive check) and the
status emails come after this and move the status on; see docs/vendor-applications.md.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from . import associate_applications as aa
from . import db

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_FILES_PER_SLOT = 5
REQUIRED_EACH = 4                        # 4 adult manikins, 4 infant, 4 AED trainers, 4 limb trainers

# Vendor Relations, on the applicant's pages
CONTACT = {"phone": "434-200-8442", "email": "vendorrelations@nationsbestcpr.com",
           "hours": "Monday to Friday, 8 am to 5:30 pm Eastern"}

PATHS = [
    ("vendor", "Vendor instructor",
     "Teach Nation's Best CPR classes near you as an independent (1099) contractor. We book the students; you "
     "teach and are paid per class."),
    ("vendor_associate", "Vendor + Associate Partner",
     "Both: teach our classes as a vendor, and run your own CPR business as a Red Cross Associate Partner. Two "
     "applications in one form; each has its own onboarding and its own tab on your account."),
    ("associate", "Associate Partner only",
     "Run your own CPR training business as a Red Cross Associate Partner, with lower certification costs and "
     "support from our team. No equipment, background check or documents needed here."),
]
PATH_CODES = {p for p, _, _ in PATHS}


def has_vendor(path: str | None) -> bool:
    """The vendor track: the vendor paths, and an unknown path (so every vendor question is still checked)."""
    return path != "associate"


def has_associate(path: str | None) -> bool:
    return path in ("vendor_associate", "associate")

HEARD_FROM = ["Indeed job post", "Indeed resume search", "Facebook", "LinkedIn", "Referral",
              "NBC instructor class – new registration", "NBC instructor class – completed",
              "NBC community class", "NBCFS instructor training", "Search engine", "Other"]

STAGES = [
    ("not_certified", "Not yet a certified CPR instructor"),
    ("newer_part_time", "Newer instructor, just getting started part-time"),
    ("part_time_years", "I've taught for years, but not full time"),
    ("full_time", "I've made this my full-time job"),
]

ORGS = [("ARC", "American Red Cross"), ("AHA", "American Heart Association"), ("HSI", "Health & Safety Institute")]

COURSES = [
    ("Core", ["FA/CPR/AED", "BLS", "ACLS", "PALS"]),
    ("Instructor Trainer", ["FA/CPR/AED Instructor Trainer", "BLS Instructor Trainer", "AHA Faculty: Instructor Trainer",
                            "HSI Instructor Trainer"]),
    ("Specialty", ["Wilderness", "Wilderness Instructor Trainer", "FAST", "FAST Instructor Trainer", "CPRO",
                   "CPRO Instructor Trainer", "EMR", "EMR Instructor Trainer", "BOOST: Severe Bleeding/Tourniquet",
                   "BOOST: Slings/Splints", "OSHA 10", "OSHA 30"]),
]
ALL_COURSES = {c for _, group in COURSES for c in group}

# Certificate slots: key -> (organization, label, is an instructor certificate)
CERT_SLOTS = [
    ("arc_fa_cpr_aed", "ARC", "Red Cross First Aid/CPR/AED Instructor (r.25)"),
    ("arc_bls", "ARC", "Red Cross BLS Instructor (r.25)"),
    ("arc_fa_cpr_aed_it", "ARC", "Red Cross First Aid/CPR/AED Instructor Trainer (r.25)"),
    ("aha_bls", "AHA", "AHA BLS Instructor"),
    ("hsi_fa_cpr_aed", "HSI", "HSI First Aid/CPR/AED Instructor"),
    ("hsi_bls", "HSI", "HSI BLS Instructor"),
    ("hsi_it", "HSI", "HSI Instructor Trainer"),
]
CERT_KEYS = {k for k, _, _ in CERT_SLOTS}      # the old labeled slots (applications sent before 0019)

# Certificates (0019): open spots, each a file holding one or more certificates, read as it's chosen.
CERT_SPOTS = 6
CERT_ORGS = [("ARC", "Red Cross"), ("AHA", "American Heart"), ("HSI", "HSI"), ("other", "Other")]
CERT_LEVELS = [("instructor", "Instructor"), ("instructor_trainer", "Instructor Trainer"),
               ("provider", "Participant (not instructor)"), ("unknown", "Not sure")]
DISCIPLINES = ("fa_cpr_aed", "bls", "als", "pals", "lifeguarding", "wilderness", "emr", "other")
COORDINATOR = "Associate Partner Coordinator"     # roles, not people's names, on every page (12/11)


def stated_certificates(form, spot: int) -> list[dict]:
    """The certificates the applicant confirmed for one upload spot (filled in from the reading; editable)."""
    rows = []
    titles = form.getlist(f"cert_{spot}_title")
    orgs, levels = form.getlist(f"cert_{spot}_org"), form.getlist(f"cert_{spot}_level")
    expires, disc = form.getlist(f"cert_{spot}_expires"), form.getlist(f"cert_{spot}_discipline")
    names, issued = form.getlist(f"cert_{spot}_name"), form.getlist(f"cert_{spot}_issued")
    versions, numbers = form.getlist(f"cert_{spot}_version"), form.getlist(f"cert_{spot}_number")
    for i, title in enumerate(titles[:12]):
        pick = lambda lst, default=None: (lst[i] if i < len(lst) else default)
        clean = lambda lst, n: re.sub(r"\s+", " ", (pick(lst, "") or "")).strip()[:n]
        row = {"title": (title or "").strip()[:200], "organization": pick(orgs, "other"),
               "level": pick(levels, "unknown"), "expires": (pick(expires, "") or "").strip()[:10],
               "discipline": pick(disc, "other"),
               # 12/15: what else the certificate shows (filled in from the reading; editable)
               "name": clean(names, 120), "issued": clean(issued, 10), "version": clean(versions, 20),
               "number": clean(numbers, 60)}
        if row["organization"] not in {o for o, _ in CERT_ORGS}:
            row["organization"] = "other"
        if row["level"] not in {l for l, _ in CERT_LEVELS}:
            row["level"] = "unknown"
        if row["discipline"] not in DISCIPLINES:
            row["discipline"] = "other"
        if row["title"] or row["expires"]:
            rows.append(row)
    return rows


def red_cross_rows_ok(rows: list[dict], today: date, rule: str) -> bool:
    for r in rows:
        exp = _date(r.get("expires") or "")
        if (r["organization"] == "ARC" and r["level"] in ("instructor", "instructor_trainer") and exp and exp >= today
                and (rule != "fa_cpr_aed" or r.get("discipline") == "fa_cpr_aed")):
            return True
    return False


def same_name(typed: str, first: str, last: str) -> bool:
    norm = lambda x: re.sub(r"\s+", " ", (x or "").strip().lower())
    return bool(norm(typed)) and norm(typed) == norm(f"{first} {last}")

GOALS = ["Teaching occasionally for people I know", "Subcontracting: teaching for other CPR businesses",
         "Building my own CPR business, part-time", "A full-time CPR business"]
SUPPORT = ["Guidance on the basics of teaching a class", "Just send me teaching opportunities",
           "Group mastermind meetings", "Help issuing certifications and setting up classes",
           "Coaching from an expert in the CPR business"]

EQUIPMENT = [
    ("adult_manikins", "Adult manikins", True),
    ("infant_manikins", "Infant manikins", True),
    ("aed_trainers", "AED trainers", True),
    ("limb_trainers", "Limb trainers or pool noodles", True),
    ("adult_bvms", "Adult BVMs (BLS instructors)", False),
    ("infant_bvms", "Infant BVMs (BLS instructors)", False),
]

# Document slots: field name -> (doc_type, label, required, images only, files allowed)
DOC_SLOTS = {
    "doc_resume": ("resume", "Resume", True, False, MAX_FILES_PER_SLOT),
    "doc_drivers_license": ("drivers_license", "Driver's license", True, False, 2),
    "doc_background_check": ("background_check", "Background check and sex offender registry search", True, False,
                             MAX_FILES_PER_SLOT),
    "doc_w9": ("w9", "W-9", True, False, MAX_FILES_PER_SLOT),
    "doc_liability_insurance": ("liability_insurance", "Liability insurance", False, False, MAX_FILES_PER_SLOT),
    "doc_equipment_photo": ("equipment_photo", "Equipment photo", True, True, 1),
    # Required once the agreement is on Recruiting settings for applicants to download (see check()).
    "doc_responsibilities_agreement": ("responsibilities_agreement", "Professional Responsibilities Agreement, signed",
                                       False, False, 3),
}

US_STATES = ["AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS",
             "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC",
             "ND", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY"]

STATUS_LABELS = {
    "applied": "Applied", "needs_fix": "Needs fix", "manual_review": "Manual review",
    "bridge_course": "Bridge course", "not_vendor_eligible": "Not vendor-eligible", "declined": "Declined",
    "verified": "Verified", "call_booked": "Call booked", "signed": "Signed", "active": "Active",
    "withdrawn": "Withdrawn",
}
DOC_LABELS = {"resume": "Resume", "drivers_license": "Driver's license", "instructor_cert": "Instructor certificate",
              "cert_update": "2025 update", "equipment_photo": "Equipment photo",
              "background_check": "Background check", "w9": "W-9", "liability_insurance": "Liability insurance",
              "responsibilities_agreement": "Professional Responsibilities Agreement"}

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_ZIP = re.compile(r"^\d{5}(-\d{4})?$")
_REF_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


@dataclass
class Upload:
    field: str
    doc_type: str
    file_name: str
    content_type: str
    data: bytes
    cert_key: str | None = None
    stated_expires_on: date | None = None
    stated: list[dict] | None = None          # certificates as the applicant confirmed or corrected them


@dataclass
class Checked:
    values: dict = field(default_factory=dict)
    uploads: list[Upload] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)       # field name -> message
    account_password: str | None = field(default=None, repr=False)   # for the account only; never saved here

    @property
    def ok(self) -> bool:
        return not self.errors


def sniff(data: bytes) -> str | None:
    """The real type of an upload from its first bytes (never trust the browser's): PDF or a photo."""
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand in (b"heic", b"heix", b"hevc", b"heim", b"heis"):
            return "image/heic"
        if brand in (b"mif1", b"msf1", b"heif"):
            return "image/heif"
    return None


def _clean(form, name: str, limit: int = 200) -> str:
    return (form.get(name) or "").strip()[:limit]


def _date(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _yes_no(form, name: str) -> bool | None:
    v = form.get(name)
    return True if v == "yes" else False if v == "no" else None


def _read_files(files, name: str, label: str, images_only: bool, limit: int, errors: dict) -> list[tuple[str, str, bytes]]:
    """[(file name, content type, bytes)] for one slot; problems go in errors[name]."""
    out = []
    picked = [f for f in files.getlist(name) if f and f.filename]
    if len(picked) > limit:
        errors[name] = f"Attach at most {limit} file{'s' if limit > 1 else ''} for {label.lower()}."
        return []
    for f in picked:
        data = f.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            errors[name] = f"{f.filename} is over 10 MB. Take a smaller photo or save a smaller PDF."
            return []
        kind = sniff(data)
        if kind is None or (images_only and kind == "application/pdf"):
            errors[name] = (f"{f.filename} isn't a photo. Upload a JPG, PNG or HEIC photo." if images_only else
                            f"{f.filename} isn't a PDF or a photo. Upload a PDF, JPG, PNG or HEIC file.")
            return []
        out.append((f.filename[-200:], kind, data))
    return out


def check(form, files, today: date, *, password_needed: bool = True, min_password: int = 10,
          red_cross_rule: str = "any_instructor",
          downloads_ready: set[str] | frozenset = frozenset()) -> Checked:
    """Check a submitted application. Returns the values to save, the uploads and any errors (by field).

    The path decides the questions: the vendor ones (address, the 2-hour drive, certificates, equipment, documents,
    goals) for Vendor and Vendor + Associate Partner; the Associate Partner ones for Vendor + Associate Partner and
    Associate Partner only.
    password_needed: the applicant isn't signed in, so the application makes (or signs in to) their account with
    the password they chose; it's checked here and kept in `account_password`, never saved with the application.
    downloads_ready: the documents applicants can download now (available_downloads()); the Handbook needs reading
    and the Professional Responsibilities Agreement a signed copy only once they're there."""
    c = Checked()
    e = c.errors
    v = c.values

    # Your path
    v["path"] = form.get("path")
    if v["path"] not in PATH_CODES:
        e["path"] = "Choose how you'd like to work with us."
    vendor, associate = has_vendor(v["path"]), has_associate(v["path"])

    # About you
    for name, label in (("first_name", "your first name"), ("last_name", "your last name")):
        v[name] = _clean(form, name, 80)
        if not v[name]:
            e[name] = f"Enter {label}."
    v["email"] = _clean(form, "email", 200).lower()
    if not _EMAIL.match(v["email"]):
        e["email"] = "Enter an email address like name@example.com."
    if password_needed:
        pw, again = form.get("password", ""), form.get("password_confirm", "")
        if len(pw) < min_password:
            e["password"] = f"Choose a password of at least {min_password} characters."
        elif len(pw) > 200:
            e["password"] = "Use a password of 200 characters or fewer."
        elif pw != again:
            e["password_confirm"] = "The two passwords don't match."
        c.account_password = pw
    v["phone"] = _clean(form, "phone", 40)
    if len(re.sub(r"\D", "", v["phone"])) < 10:
        e["phone"] = "Enter a phone number with area code."
    v["heard_from"] = _clean(form, "heard_from")
    if v["heard_from"] not in HEARD_FROM:
        e["heard_from"] = "Tell us how you heard about us."
    v["referred_by"] = _clean(form, "referred_by", 120) or None
    if v["heard_from"] == "Referral" and not v["referred_by"]:
        e["referred_by"] = "Who referred you? We'd like to thank them."

    # Where you'll teach from (vendor) / where your business is (Associate Partner only)
    v["address_line1"] = _clean(form, "address_line1") if vendor else None
    if vendor and not v["address_line1"]:
        e["address_line1"] = "Enter your street address."
    v["address_line2"] = (_clean(form, "address_line2") or None) if vendor else None
    v["city"] = _clean(form, "city", 100)
    if not v["city"]:
        e["city"] = "Enter your city."
    v["state_code"] = _clean(form, "state_code", 2).upper()
    if v["state_code"] not in US_STATES:
        e["state_code"] = "Choose your state."
    v["postal_code"] = _clean(form, "postal_code", 10)
    if not _ZIP.match(v["postal_code"]):
        e["postal_code"] = "Enter a 5-digit ZIP code."
    v["will_drive_two_hours"] = _yes_no(form, "will_drive_two_hours") if vendor else None
    if vendor and v["will_drive_two_hours"] is None:
        e["will_drive_two_hours"] = "Tell us whether you'll drive up to 2 hours to a class."

    # Certifications
    v["instructor_stage"] = form.get("instructor_stage")
    if v["instructor_stage"] not in {k for k, _ in STAGES}:
        e["instructor_stage"] = "Tell us where you are as an instructor."
    certified = v["instructor_stage"] != "not_certified"
    if vendor:
        # Vendor paths: the certificates themselves, read as they're uploaded (no organization or course questions).
        v["documents_consent"] = form.get("documents_consent") == "yes"
        if not v["documents_consent"]:
            e["documents_consent"] = "Tick the box to say you understand how your documents are stored and read."
        stated_all, any_file = [], False
        for spot in range(1, CERT_SPOTS + 1):
            name = f"cert_{spot}"
            got = _read_files(files, name, "Certificate", False, 1, e)
            rows = stated_certificates(form, spot)
            if got and not rows and name not in e:
                e[name] = "Tell us what this certificate is: its name and expiration date."
            elif rows and not got and name not in e:
                e[name] = "Attach this certificate's file, or remove what you typed for it."
            for row in rows:
                exp = _date(row["expires"])
                if not row["title"]:
                    e.setdefault(name, "Enter the name of each certificate (for example BLS Instructor).")
                elif exp is None:
                    e.setdefault(name, f"Enter the expiration date of {row['title']}.")
                elif row["issued"] and _date(row["issued"]) is None:
                    e.setdefault(name, f"Enter the issue date of {row['title']} as a date, or leave it empty.")
                elif row["issued"] and (_date(row["issued"]) > today or _date(row["issued"]) > exp):
                    e.setdefault(name, f"Check the issue date of {row['title']}: it's after today or after it expires.")
            dates = [d for d in (_date(r["expires"]) for r in rows) if d]
            for fname, kind, data in got:
                c.uploads.append(Upload(name, "instructor_cert", fname, kind, data, None,
                                        min(dates) if dates else None, rows))
            any_file = any_file or bool(got)
            stated_all += rows
        if certified and not any_file and "cert_1" not in e:
            e["cert_1"] = "Upload at least one instructor certificate."
        current = [r for r in stated_all if r["level"] in ("instructor", "instructor_trainer")
                   and (_date(r["expires"]) or date.min) >= today]
        if certified and any_file and not [k for k in e if k.startswith("cert_")]:
            if not current:
                e["cert_1"] = ("None of these is a current instructor certificate. Upload your instructor "
                               "certificate (not a participant card), with its expiration date.")
            elif not red_cross_rows_ok(stated_all, today, red_cross_rule):
                e["cert_1"] = "bridge"           # the form shows the Red Cross Instructor Bridge message
        v["certificates"] = stated_all
        v["certifying_orgs"] = [o for o, _ in ORGS if any(r["organization"] == o for r in current)] if certified else []
        v["courses"] = list(dict.fromkeys(r["title"] for r in current))[:30] if certified else []
    else:
        v["certifying_orgs"] = [o for o, _ in ORGS if o in form.getlist("certifying_orgs")] if certified else []
        v["courses"] = [c_ for c_ in form.getlist("courses") if c_ in ALL_COURSES] if certified else []
        if certified and not v["certifying_orgs"]:
            e["certifying_orgs"] = "Choose the organization(s) you're certified to teach through."
        if certified and not v["courses"]:
            e["courses"] = "Choose the courses you're certified to teach."
    arc = "ARC" in v["certifying_orgs"]
    v["red_cross_login_email"] = _clean(form, "red_cross_login_email", 200).lower() or None if arc else None
    if arc and not (v["red_cross_login_email"] and _EMAIL.match(v["red_cross_login_email"])):
        e["red_cross_login_email"] = "Enter the email you sign in to the Red Cross Learning Center with."
    if associate:
        aa.check_answers(form, v, e)
    _check_signature(form, v, e, vendor, associate)
    if not vendor:          # Associate Partner only: the coordinator goes over the certificates on the call
        v["video_watched"] = form.get("video_watched") == "1"
        v["source_page"] = _clean(form, "source_page", 500) or None
        if form.get("attest") != "yes":
            e["attest"] = "Confirm that everything here is true and that we may verify it."
        return c
    v["arc_2025_update"] = v["aha_2025_update"] = None     # no longer asked (r.21 is retired: 12/11)

    # Equipment
    for name, label, required in EQUIPMENT:
        raw = (form.get(name) or "").strip()
        if not raw:
            v[name] = None
            if required:
                e[name] = f"How many {label.lower()} do you have? Enter 0 if none."
            continue
        if not raw.isdigit() or int(raw) > 99:
            e[name] = "Enter a number from 0 to 99."
            v[name] = None
        else:
            v[name] = int(raw)
    for name, label in (("has_laptop_hdmi", "a laptop with an HDMI cable or adapter"), ("has_printer", "a printer")):
        v[name] = _yes_no(form, name)
        if v[name] is None:
            e[name] = f"Tell us whether you have {label}."

    # Documents
    for name, (doc_type, label, required, images_only, limit) in DOC_SLOTS.items():
        got = _read_files(files, name, label, images_only, limit, e)
        if doc_type == "responsibilities_agreement":
            required = False             # signed on the form now (step 10); an uploaded copy still counts
        if required and not got and name not in e:
            e[name] = {"equipment_photo": "Attach one photo with all your equipment laid out together.",
                       "responsibilities_agreement": "Download the Professional Responsibilities Agreement, sign "
                                                     "it and attach the signed copy."}.get(doc_type,
                                                                                         f"Attach your {label.lower()}.")
        for fname, kind, data in got:
            c.uploads.append(Upload(name, doc_type, fname, kind, data))
    v["handbook_read"] = form.get("handbook_read") == "yes"
    if "instructor_handbook" in downloads_ready and not v["handbook_read"]:
        e["handbook_read"] = "Download and read the Instructor Handbook, then tick this box."

    # Goals
    v["long_term_goal"] = _clean(form, "long_term_goal")
    if v["long_term_goal"] not in GOALS:
        e["long_term_goal"] = "Choose your long-term goal."
    v["support_wanted"] = [s for s in form.getlist("support_wanted") if s in SUPPORT]
    if not v["support_wanted"]:
        e["support_wanted"] = "Choose at least one way we can support you."
    v["background"] = (form.get("background") or "").strip()[:4000]
    if len(v["background"]) < 20:
        e["background"] = "Tell us a little more about your background (a few sentences)."

    # Sign-off
    if form.get("attest") != "yes":
        e["attest"] = "Confirm that everything here is true and that we may verify it."
    v["video_watched"] = form.get("video_watched") == "1"
    v["source_page"] = _clean(form, "source_page", 500) or None
    return c


def _check_signature(form, v: dict, e: dict, vendor: bool, associate: bool) -> None:
    """Step 10: the agreements (the Professional Responsibilities Agreement for vendors, the Associate terms for
    Associate Partners), the typed signature and the message consents."""
    if vendor:
        v["responsibilities_agree"] = form.get("responsibilities_agree") == "yes"
        if not v["responsibilities_agree"]:
            e["responsibilities_agree"] = "Read the Professional Responsibilities Agreement and tick the box to agree."
    if associate:
        v["associate_terms_agree"] = form.get("associate_terms_agree") == "yes"
        if not v["associate_terms_agree"]:
            e["associate_terms_agree"] = "Read the Associate Partner terms and tick the box to agree."
    v["signature_name"] = _clean(form, "signature_name", 160)
    if not v["signature_name"]:
        e["signature_name"] = "Type your full name to sign."
    elif v.get("first_name") and not same_name(v["signature_name"], v["first_name"], v.get("last_name", "")):
        e["signature_name"] = f"Type your name as you entered it in step 3: {v['first_name']} {v.get('last_name', '')}."
    v["sms_transactional"] = form.get("sms_transactional") == "yes"
    v["sms_marketing"] = form.get("sms_marketing") == "yes"


def _reference() -> str:
    return "VA-" + "".join(secrets.choice(_REF_ALPHABET) for _ in range(6))


def save(checked: Checked, client_ip: str | None, *, user_id: int | None = None, sign_in_link: bool = False) -> dict:
    """Save a checked application in one transaction, tied to the applicant's account (user_id): the vendor
    application and its uploads (vendor paths), and the Associate Partner application (Associate paths; with the
    vendor one when both).

    Returns {reference, follow_token, vendor: {id, public_id, reference} | None, associate: {...} | None};
    reference is the vendor application's when there is one. follow_token: a one-time link that signs the
    applicant in on the booking site (for an application sent from a frame on another website, where the browser
    keeps no sign-in); without an account, the link ties the vendor application to whoever opens it and signs in."""
    v = checked.values
    vendor, associate = has_vendor(v["path"]), has_associate(v["path"])
    for attempt in range(5):
        try:
            with db.transaction() as conn:
                saved, follow = None, None
                if vendor:
                    saved = _insert_vendor(conn, checked, client_ip)
                    if user_id:
                        link_account(conn, saved["id"], user_id,
                                     "The applicant's account, made or signed in to when they sent it.")
                    if sign_in_link or not user_id:
                        follow = new_follow_link(conn, saved["id"], hours=SIGN_IN_LINK_HOURS if user_id else None)
                partner = None
                if associate:
                    partner = aa.insert(conn, v, user_id=user_id, vendor_application_id=saved["id"] if saved else None,
                                        client_ip=client_ip, video_watched=v.get("video_watched", False),
                                        sign_in_hours=SIGN_IN_LINK_HOURS if sign_in_link and user_id and not saved
                                        else None)
                    follow = follow or partner.pop("follow_token")
                    partner.pop("follow_token", None)
                    if user_id:
                        _mark_intent(conn, user_id)
            first = saved or partner
            return {"id": first["id"], "public_id": first["public_id"], "reference": first["reference"],
                    "follow_token": follow, "vendor": dict(saved) if saved else None, "associate": partner}
        except IntegrityError as exc:
            if "vendor_applications_reference_key" in str(exc.orig) and attempt < 4:
                continue                          # two applications drew the same reference: draw again
            raise
    raise RuntimeError("unreachable")


def _insert_vendor(conn, checked: Checked, client_ip: str | None) -> dict:
    v = checked.values
    row = {k: v[k] for k in (
        "path", "first_name", "last_name", "email", "phone", "heard_from", "referred_by", "address_line1",
        "address_line2", "city", "state_code", "postal_code", "will_drive_two_hours", "instructor_stage",
        "certifying_orgs", "courses", "red_cross_login_email", "arc_2025_update", "aha_2025_update",
        "adult_manikins", "infant_manikins", "aed_trainers", "limb_trainers", "adult_bvms", "infant_bvms",
        "has_laptop_hdmi", "has_printer", "long_term_goal", "support_wanted", "background", "source_page")}
    saved = conn.execute(text("""
        INSERT INTO vendor_applications (
            reference, path, first_name, last_name, email, phone, heard_from, referred_by, address_line1,
            address_line2, city, state_code, postal_code, will_drive_two_hours, instructor_stage,
            certifying_orgs, courses, red_cross_login_email, arc_2025_update, aha_2025_update,
            adult_manikins, infant_manikins, aed_trainers, limb_trainers, adult_bvms, infant_bvms,
            has_laptop_hdmi, has_printer, long_term_goal, support_wanted, background, source_page,
            video_watched_at, attested_at, client_ip, handbook_read_at, documents_consent_at, signature_name,
            signed_at, responsibilities_signed_at, terms_version, sms_transactional, sms_marketing)
        VALUES (
            :reference, :path, :first_name, :last_name, :email, :phone, :heard_from, :referred_by,
            :address_line1, :address_line2, :city, :state_code, :postal_code, :will_drive_two_hours,
            :instructor_stage, :certifying_orgs, :courses, :red_cross_login_email, :arc_2025_update,
            :aha_2025_update, :adult_manikins, :infant_manikins, :aed_trainers, :limb_trainers,
            :adult_bvms, :infant_bvms, :has_laptop_hdmi, :has_printer, :long_term_goal, :support_wanted,
            :background, :source_page, CASE WHEN :video THEN now() END, now(), CAST(:ip AS inet),
            CASE WHEN :handbook THEN now() END, CASE WHEN :consent THEN now() END, :sig,
            CASE WHEN CAST(:sig AS text) IS NOT NULL THEN now() END, CASE WHEN :pra THEN now() END, :terms, :smst, :smsm)
        RETURNING id, public_id, reference
    """), {**row, "reference": _reference(), "video": v["video_watched"], "ip": client_ip,
           "handbook": v.get("handbook_read", False), "consent": v.get("documents_consent", False),
           "sig": v.get("signature_name") or None, "pra": v.get("responsibilities_agree", False),
           "terms": v.get("terms_version"), "smst": v.get("sms_transactional", False),
           "smsm": v.get("sms_marketing", False)}).mappings().one()
    for u in checked.uploads:
        add_document(conn, saved["id"], u)
    conn.execute(text("""
        INSERT INTO vendor_application_events (vendor_application_id, kind, to_status)
        VALUES (:a, 'submitted', 'applied')
    """), {"a": saved["id"]})
    return dict(saved)


def add_document(conn, app_id: int, u: Upload, *, replaces: int | None = None) -> int:
    """Save one upload and queue its automatic check (app/vendor_checks.py), in the caller's transaction."""
    from . import vendor_checks
    doc_id = conn.execute(text("""
        INSERT INTO vendor_application_documents (vendor_application_id, doc_type, cert_key, stated_expires_on,
            file_name, content_type, size_bytes, sha256, data, source, replaces_document_id, stated_details)
        VALUES (:a, :t, :k, :x, :n, :ct, :s, :h, :d, :src, :r, CAST(:sd AS jsonb))
        RETURNING id
    """), {"a": app_id, "t": u.doc_type, "k": u.cert_key, "x": u.stated_expires_on, "n": u.file_name,
           "ct": u.content_type, "s": len(u.data), "h": hashlib.sha256(u.data).hexdigest(), "d": u.data,
           "sd": json.dumps(u.stated) if u.stated is not None else None,
           "src": "resubmission" if replaces or u.field == "resubmission" else "application", "r": replaces}).scalar_one()
    vendor_checks.queue(conn, doc_id)
    return doc_id


# --- Following an application from an account ----------------------------------------------------------------------
# The page after sending shows a one-time link: opening it signed in (or after making an account) ties the
# application to that account, so the applicant sees its status whenever they sign in. Holding the link proves they
# sent it; only its hash is kept. An account whose email Google or Microsoft confirmed is tied to an application
# with the same email without the link.

FOLLOW_DAYS = 30
SIGN_IN_LINK_HOURS = 2      # the "Track my application" link after sending from another website


def _hash(raw: str) -> bytes:
    return hashlib.sha256(raw.encode()).digest()


def new_follow_link(conn, app_id: int, *, hours: int | None = None) -> str:
    """A one-time link (earlier ones stop working): FOLLOW_DAYS for an application with no account yet, or
    `hours` for the sign-in link of one that has its account."""
    raw = secrets.token_urlsafe(32)
    conn.execute(text("""
        UPDATE vendor_applications SET follow_token_hash = :h,
               follow_token_expires_at = now() + make_interval(days => :d, hours => :hr)
         WHERE id = :a
    """), {"h": _hash(raw), "d": 0 if hours else FOLLOW_DAYS, "hr": hours or 0, "a": app_id})
    return raw


def use_follow_token(conn, app_id: int) -> None:
    conn.execute(text("UPDATE vendor_applications SET follow_token_hash = NULL, follow_token_expires_at = NULL "
                      "WHERE id = :a"), {"a": app_id})


def by_follow_token(raw: str) -> dict | None:
    if not raw or len(raw) > 100:
        return None
    return db.fetch_one("""
        SELECT id, reference, first_name, email, user_account_id FROM vendor_applications
         WHERE follow_token_hash = :h AND follow_token_expires_at > now()
    """, h=_hash(raw))


def link_account(conn, app_id: int, user_id: int, how: str) -> None:
    conn.execute(text("""
        UPDATE vendor_applications SET user_account_id = :u, follow_token_hash = NULL, follow_token_expires_at = NULL
         WHERE id = :a
    """), {"u": user_id, "a": app_id})
    _mark_intent(conn, user_id)
    conn.execute(text("""
        INSERT INTO vendor_application_events (vendor_application_id, kind, note) VALUES (:a, 'account', :n)
    """), {"a": app_id, "n": how})


def _mark_intent(conn, user_id: int) -> None:
    """Applying to teach is the account's sign-up intent (it grants nothing: roles come from an admin)."""
    conn.execute(text("""
        UPDATE user_accounts SET signup_intent = 'instructor' WHERE id = :u AND signup_intent IS DISTINCT FROM 'instructor'
          AND NOT EXISTS (SELECT 1 FROM user_roles WHERE user_account_id = :u AND revoked_at IS NULL
                          AND role_code NOT IN ('user', 'student'))
    """), {"u": user_id})


def for_account(user) -> dict | None:
    """The newest application this account follows. Ties one with the same, confirmed email first."""
    if user.email_verified:
        loose = db.fetch_all("""
            SELECT id FROM vendor_applications WHERE lower(email) = lower(:e) AND user_account_id IS NULL
        """, e=user.email)
        if loose:
            with db.transaction() as conn:
                for r in loose:
                    link_account(conn, r["id"], user.id, "Tied to the account with the same confirmed email.")
    return db.fetch_one("""
        SELECT a.*, s.label AS status_label, s.stage, s.applicant_message
          FROM vendor_applications a JOIN vendor_application_statuses s ON s.code = a.status
         WHERE a.user_account_id = :u
         ORDER BY a.submitted_at DESC LIMIT 1
    """, u=user.id)


def application_stage(user) -> str | None:
    """The stage of the newest application this account has (or would be tied to by its confirmed email), or None.
    For the sidebar and the page after signing in; once per request."""
    from flask import g
    if not hasattr(g, "_vendor_app_stage"):
        g._vendor_app_stage = db.fetch_value("""
            SELECT s.stage FROM vendor_applications a JOIN vendor_application_statuses s ON s.code = a.status
             WHERE a.user_account_id = :u OR (:verified AND lower(a.email) = lower(:e) AND a.user_account_id IS NULL)
             ORDER BY a.submitted_at DESC LIMIT 1
        """, u=user.id, verified=bool(user.email_verified), e=user.email or "")
    return g._vendor_app_stage


# --- Test data (the "Fill with test data" buttons, test site only) -----------------------------------------------
# Sending the test applicant again replaces the earlier test application, so demos can be run again and again.
# Real applicants can't use these addresses: example.com takes no mail, and the server only replaces them when the
# form says it was filled with test data on a site where the buttons are on.

# The test site's "Fill with test data" applicants, one per path (app/static/vendor-apply.js fills them in).
TEST_APPLICANTS = {
    "vendor": "jordan.ellis.demo@example.com",            # Jordan Ellis, Richmond, VA
    "vendor_associate": "renee.carter.demo@example.com",  # Renee Carter, Norfolk, VA
    "associate": "marcus.webb.demo@example.com",          # Marcus Webb, Charlotte, NC
}
DEMO_EMAIL = TEST_APPLICANTS["vendor"]
# A test applicant's address, or an older numbered one (jordan.ellis.demo1600@...) left from earlier test runs.
_DEMO_EMAIL = re.compile(r"^(jordan\.ellis|renee\.carter|marcus\.webb)\.demo(\d{0,4})@example\.com$")


def is_demo_email(email: str | None) -> bool:
    return bool(email) and bool(_DEMO_EMAIL.match(email.strip().lower()))


def _delete_test_applications(conn, emails_like: str) -> list[str]:
    """Delete test applications whose email matches this regular expression (their documents and history go with
    them). Returns the references deleted."""
    gone = [r[0] for r in conn.execute(text("""
        DELETE FROM associate_applications WHERE lower(email) ~ :p RETURNING reference
    """), {"p": emails_like})]
    gone += [r[0] for r in conn.execute(text("""
        DELETE FROM vendor_applications WHERE lower(email) ~ :p RETURNING reference
    """), {"p": emails_like})]
    return gone


def replace_demo(email: str, password: str | None) -> list[str]:
    """Delete the earlier test applications of this test applicant (vendor and Associate Partner, under this email
    or an older numbered one of theirs) and set the test account's password to the one just chosen. Returns the
    references deleted."""
    email = email.strip().lower()
    m = _DEMO_EMAIL.match(email)
    if not m:
        raise ValueError("not a test address")
    from werkzeug.security import generate_password_hash
    with db.transaction() as conn:
        gone = _delete_test_applications(conn, rf"^{re.escape(m.group(1))}\.demo\d{{0,4}}@example\.com$")
        if password:
            conn.execute(text("""
                UPDATE user_identities SET password_hash = :h, failed_attempts = 0, locked_until = NULL
                 WHERE provider = 'password' AND subject = :e
            """), {"h": generate_password_hash(password), "e": email})
        if gone:
            _audit_test_cleanup(conn, {"email": email, "references": gone},
                                'Sent again with the "Fill with test data" buttons (test site)')
    return gone


def remove_test_leftovers() -> list[str]:
    """Test site start: delete test applications left under older numbered test addresses
    (jordan.ellis.demo1600@...), so each test applicant has one application on the lists. Never on the live site."""
    from flask import current_app
    if current_app.config.get("APP_ENV") == "production":
        return []
    with db.transaction() as conn:
        gone = _delete_test_applications(conn, r"^(jordan\.ellis|renee\.carter|marcus\.webb)\.demo\d{1,4}@example\.com$")
        if gone:
            _audit_test_cleanup(conn, {"references": gone}, "Leftover test applications under old test addresses "
                                                            "(test site start)")
    return gone


def _audit_test_cleanup(conn, after: dict, reason: str) -> None:
    conn.execute(text("""
        INSERT INTO audit_log (actor_type, action, entity_type, after, reason)
        VALUES ('system', 'vendor_application.test_data_replaced', 'vendor_application', CAST(:after AS jsonb), :r)
    """), {"after": json.dumps(after), "r": reason})


def existing_application(email: str, user_id: int | None = None) -> dict | None:
    """An application already sent with this email (or by this account), newest first."""
    return db.fetch_one("""
        SELECT a.id, a.reference, a.submitted_at, a.user_account_id, s.stage
          FROM vendor_applications a JOIN vendor_application_statuses s ON s.code = a.status
         WHERE lower(a.email) = lower(:e) OR (CAST(:u AS bigint) IS NOT NULL AND a.user_account_id = :u)
         ORDER BY a.submitted_at DESC LIMIT 1
    """, e=email or "", u=user_id)


ALREADY_APPLIED = ("We already have an application from this email. Sign in with it to see where your application "
                   "stands, or contact Vendor Relations if something needs changing.")


# --- The documents applicants download (W-9, Instructor Handbook, Professional Responsibilities Agreement) ---------
# Each is a link (the W-9: the IRS's own, always the current revision) or a PDF uploaded on Recruiting settings.

# The current versions from Business Brain > Recruiting (Dec 2026), shipped with the app, until staff upload newer
# ones on Recruiting settings.
BUNDLED_DOWNLOADS = {
    "instructor_handbook": "NBC-Vendor-Instructor-Handbook-Dec-2026.pdf",
    "responsibilities_agreement": "NBC-Vendor-Professional-Responsibility-Agreement-Dec-2026.pdf",
}
_BUNDLED_DIR = __import__("pathlib").Path(__file__).resolve().parent / "recruiting_files"


def bundled_download(code: str):
    name = BUNDLED_DOWNLOADS.get(code)
    path = _BUNDLED_DIR / name if name else None
    return path if path and path.is_file() else None


def downloads() -> list[dict]:
    """[{code, label, link_url, file_name, size_bytes, updated_at, ready, bundled}] in order."""
    rows = db.fetch_all("""
        SELECT code, label, link_url, file_name, size_bytes, updated_at FROM vendor_form_downloads ORDER BY sort_order
    """)
    out = []
    for r in rows:
        d = {**dict(r), "bundled": False}
        if not (d["link_url"] or d["file_name"]) and bundled_download(d["code"]):
            path = bundled_download(d["code"])
            d.update(file_name=path.name, size_bytes=path.stat().st_size, bundled=True)
        d["ready"] = bool(d["link_url"] or d["file_name"])
        out.append(d)
    return out


def download_hash(code: str) -> str:
    """A short hash of the file applicants get for this download (which version they signed)."""
    data = db.fetch_value("SELECT data FROM vendor_form_downloads WHERE code = :c", c=code)
    if data is None and bundled_download(code):
        data = bundled_download(code).read_bytes()
    return hashlib.sha256(bytes(data)).hexdigest()[:12] if data is not None else "none"


def available_downloads() -> set[str]:
    return {d["code"] for d in downloads() if d["ready"]}
