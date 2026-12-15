"""The vendor instructor application, and the staff pages that read it.

Public (no account needed):
  GET  /become-a-vendor               the step-by-step application (?embed=1: no header or footer, for an iframe)
  POST /become-a-vendor               check and save it (app/vendor_applications.py)
  GET  /become-a-vendor/received      "We have your application", with its reference and the one-time follow link
  GET  /become-a-vendor/follow/<token> tie the application to the signed-in account (or make one first)
  GET  /become-a-vendor/demo-files/<name>  the test documents the "Fill with test data" buttons attach
                                      (test site and local only: app/demo_files/vendor)
  GET  /become-a-vendor/downloads/<code>   the W-9, Instructor Handbook or Professional Responsibilities Agreement

The applicant, signed in (their account follows the application):
  GET  /my/vendor-application                         status, what to do next, each document's result
  GET  /my/vendor-application/documents/<doc>         open one of the applicant's own files (Preview)
  POST /my/vendor-application/documents/<doc>         upload a new file for a document that needs fixing
  POST /my/vendor-application/certificate             add a Red Cross instructor certificate (Bridge course)
  POST /my/vendor-application/agreement               upload the signed Professional Responsibilities Agreement
  POST /my/vendor-application/handbook                "I've read the Instructor Handbook"
The Associate Partner application (its tab, and the staff pages) is app/blueprints/associates.py.

These pages may be framed by the sites in VENDOR_FORM_FRAME_ANCESTORS (nationsbestcpr.com by default),
and the form carries a signed token instead of the session's (app/security.py), so it works inside a
cross-site frame where the browser sends no cookie.

Staff (permission vendor_application.view):
  GET  /vendor-applications                       the list, newest first, by status
  GET  /vendor-applications/<id>                  one application with its documents
  GET  /vendor-applications/<id>/documents/<doc>  open a document (?download=1 to save it)
Staff (permission vendor_application.manage):
  POST /vendor-applications/<id>/status            set a status from the list, with a note (and a message for the applicant)
  POST /vendor-applications/<id>/notes             add a note (staff only, or shown to the applicant)
  POST /vendor-applications/<id>/documents/<doc>/decide        pass a document, or ask for a new one
  POST /vendor-applications/<id>/documents/<doc>/check-again   send it to Claude again
  POST /vendor-applications/<id>/follow-link       a fresh follow link to send the applicant
  POST /vendor-applications/<id>/account           tie it to an account that already exists (by its email)
Staff (permission vendor_application.view):
  GET  /vendor-applications/tracker                every application on a board by stage, what needs attention
  GET  /vendor-applications/ai-checks              the AI check report: totals, by document, reasons, queue, log
  POST /vendor-applications/ai-checks/jobs/<id>/retry   send a failed check again (vendor_application.manage)
Admins (permission vendor_application.statuses):
  GET/POST /vendor-applications/statuses           the status list: built-in ones' messages, custom ones
Admins (permission settings.manage):
  GET/POST /vendor-applications/settings           the intro video and the document checks' settings
  POST /vendor-applications/settings/downloads/<code>  the documents applicants download (a PDF or a link)
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from pathlib import Path
from datetime import date, datetime, timezone
from urllib.parse import parse_qs, urlparse

from flask import (Blueprint, Response, abort, current_app, flash, jsonify, redirect, render_template, request,
                   send_from_directory, url_for)
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from .. import associate_applications as aa
from .. import audit, auth, db
from .. import vendor_applications as va
from .. import vendor_checks as vc
from ..integrations import anthropic

bp = Blueprint("vendors", __name__)

DEFAULT_FRAME_ANCESTORS = "https://nationsbestcpr.com https://*.nationsbestcpr.com"


BUILT_IN_VIDEO = "video/nbc-vendor-intro.mp4"     # app/static: the NBC video, with a poster and captions


def _video_from(url: str | None) -> dict | None:
    """A video link as {kind: youtube|vimeo|file, ...}; None when empty or not one we can play."""
    if not url:
        return None
    u = urlparse(url)
    host = (u.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    if host in ("youtube.com", "youtube-nocookie.com"):
        vid = parse_qs(u.query).get("v", [None])[0] or (u.path.split("/")[-1] if "/embed/" in u.path else None)
        if vid and re.fullmatch(r"[\w-]{6,20}", vid):
            return {"kind": "youtube", "id": vid}
    if host == "youtu.be" and re.fullmatch(r"/[\w-]{6,20}", u.path):
        return {"kind": "youtube", "id": u.path[1:]}
    if host in ("vimeo.com", "player.vimeo.com"):
        m = re.search(r"/(\d{6,12})(?:$|[/?])", u.path + "/")
        if m:
            return {"kind": "vimeo", "id": m.group(1)}
    if u.scheme == "https" and u.path.lower().endswith((".mp4", ".webm", ".m4v")):
        return {"kind": "file", "src": url}
    return None


def _video() -> dict | None:
    """The intro video: the link in the setting vendor_intro_video_url. Without one the form shows a "coming soon"
    placeholder (Recruiting, 12/14: the video Recruiting sent replaces ours; ours names staff, so it's not shown).
    Applicants don't have to watch anything to continue then."""
    chosen = _video_from(db.fetch_value("SELECT value #>> '{}' FROM app_settings WHERE key = 'vendor_intro_video_url'"))
    if chosen:
        return chosen
    return None


def _built_in_video() -> dict | None:
    """The NBC paths video that ships with the app (app/static/video): kept for when it's wanted again."""
    path = Path(current_app.static_folder) / BUILT_IN_VIDEO
    if path.is_file():
        # ?v= changes with the file, so a browser never keeps showing a video that was replaced
        v = str(int(path.stat().st_size))
        return {"kind": "file", "src": url_for("static", filename=BUILT_IN_VIDEO, v=v),
                "poster": url_for("static", filename="video/nbc-vendor-intro.jpg", v=v),
                "captions": url_for("static", filename="video/nbc-vendor-intro.vtt", v=v)}
    return None


def bridge_url() -> str:
    url = db.fetch_value("SELECT value #>> '{}' FROM app_settings WHERE key = 'recruiting_bridge_url'")
    return url if url and url.startswith("https://") else "https://www.redcross.org/take-a-class/instructor-training/bridge-courses"


def terms_version(path: str | None) -> str:
    """Which agreement text was signed: the Professional Responsibilities Agreement file and/or the Associate terms."""
    parts = []
    if va.has_vendor(path or ""):
        parts.append("pra:" + va.download_hash("responsibilities_agreement"))
    if va.has_associate(path or ""):
        parts.append("ap:" + aa.terms_version(aa.terms()))
    return " ".join(parts) or None


def _embedded() -> bool:
    return request.args.get("embed") == "1" or request.form.get("embed") == "1"


@bp.after_request
def allow_framing(resp: Response) -> Response:
    """The public pages may sit in a frame on the websites Recruiting settings lists (any website by default)."""
    if request.endpoint in ("vendors.apply", "vendors.apply_submit", "vendors.received", "vendors.demo_file",
                            "vendors.email_check", "vendors.download"):
        sites = embed_sites()
        resp.headers["Content-Security-Policy"] = "frame-ancestors " + ("*" if sites == ["*"] else
                                                                        " ".join(["'self'", *sites]))
    return resp


_SITE = re.compile(r"^https://(\*\.)?[a-z0-9-]+(\.[a-z0-9-]+)+(:\d+)?$|^http://(localhost|127\.0\.0\.1)(:\d+)?$")


def parse_sites(raw: str) -> tuple[list[str], list[str]]:
    """'https://a.com https://*.b.com' -> (sites, the entries that aren't a site). '*' alone means any website."""
    parts = [p.strip().rstrip("/").lower() for p in re.split(r"[\s,]+", raw or "") if p.strip()]
    if "*" in parts:
        return ["*"], [p for p in parts if p != "*"] if len(parts) > 1 else []
    return [p for p in parts if _SITE.match(p)], [p for p in parts if not _SITE.match(p)]


def embed_sites() -> list[str]:
    raw = db.fetch_value("SELECT value #>> '{}' FROM app_settings WHERE key = 'vendor_form_embed_sites'")
    if raw is None:
        raw = current_app.config.get("VENDOR_FORM_FRAME_ANCESTORS") or DEFAULT_FRAME_ANCESTORS
    sites, _ = parse_sites(raw)
    return sites or parse_sites(DEFAULT_FRAME_ANCESTORS)[0]


DEMO_DIR = Path(__file__).resolve().parent.parent / "demo_files" / "vendor"


def demo_fill_on() -> bool:
    """The "Fill with test data" buttons: test site and local copies only, never the live site."""
    return current_app.config["APP_ENV"] != "production" and bool(current_app.config.get("VENDOR_FORM_DEMO_FILL", True))


@bp.get("/become-a-vendor/demo-files/<name>")
def demo_file(name: str):
    if not demo_fill_on() or not re.fullmatch(r"[\w.-]+\.(pdf|jpg)", name) or not (DEMO_DIR / name).is_file():
        abort(404)
    return send_from_directory(DEMO_DIR, name, max_age=300)


def _page(errors: dict | None = None, form: dict | None = None, status: int = 200):
    user = auth.current_user()
    form = form or {}
    if not form and request.args.get("path") in va.PATH_CODES:
        form = {"path": request.args["path"]}            # "Apply" from an account tab
    return render_template(
        "vendors/apply.html", errors=errors or {}, form=form, embed=_embedded(), video=_video(),
        paths=va.PATHS, heard_from=va.HEARD_FROM, downloads={d["code"]: d for d in va.downloads()},
        stages=va.STAGES, orgs=va.ORGS, courses=va.COURSES, **aa.form_lists(),
        cert_spots=va.CERT_SPOTS, cert_orgs=va.CERT_ORGS, cert_levels=va.CERT_LEVELS, bridge_url=bridge_url(),
        red_cross_rule=vc.red_cross_rule(), associate_terms=aa.terms(), goals=va.GOALS, support=va.SUPPORT, equipment=va.EQUIPMENT,
        doc_slots=va.DOC_SLOTS, states=va.US_STATES, contact=va.CONTACT, need_each=va.REQUIRED_EACH,
        today=date.today().isoformat(), demo=demo_fill_on(), signed_in=user,
        already=(va.existing_application("", user.id) if user else None),
        already_associate=(aa.existing("", user.id) if user else None),
        email_check_url=url_for("vendors.email_check"), sign_in_url=url_for("account.sign_in", next="/my/vendor-application"),
        min_password=current_app.config["PASSWORD_MIN_LENGTH"],
        demo_files=url_for("vendors.demo_file", name="x")[:-1]), status


@bp.get("/become-a-vendor")
def apply():
    return _page()


@bp.post("/become-a-vendor")
def apply_submit():
    """Check and save. The page's script posts with fetch and expects JSON; without script, a page comes back.

    The application comes with an account: the signed-in one, or one made now with the password the applicant
    chose (or, if an account already uses that email, signed in to with its password). Sent from our own page, the
    applicant lands signed in on their application's status. Sent from a frame on another website, where browsers
    keep no sign-in, the page after sending carries a one-time "Track my application" link that signs them in."""
    wants_json = request.headers.get("X-Requested-With") == "fetch"
    if request.form.get("website"):                     # the hidden field only bots fill in
        return jsonify({"ok": True, "redirect": url_for("vendors.received")}) if wants_json else \
            redirect(url_for("vendors.received"))
    user = auth.current_user()
    checked = va.check(request.form, request.files, date.today(), password_needed=user is None,
                       min_password=current_app.config["PASSWORD_MIN_LENGTH"],
                       downloads_ready=va.available_downloads(), red_cross_rule=vc.red_cross_rule())
    checked.values["terms_version"] = terms_version(checked.values.get("path"))
    if checked.errors.get("cert_1") == "bridge":
        checked.errors["cert_1"] = (f"You'll need a current Red Cross instructor certificate first. AHA and HSI "
                                    f"instructors can get one with the free online Red Cross Instructor Bridge "
                                    f"({bridge_url()}). Or choose Associate Partner only in step 2.")

    def refuse(errors: dict):
        if wants_json:
            return jsonify({"ok": False, "errors": errors}), 400
        form = {k: (request.form.getlist(k) if len(request.form.getlist(k)) > 1 else request.form.get(k))
                for k in request.form.keys() if k not in ("csrf_token", "password", "password_confirm")}
        return _page(errors, form, 400)

    if not checked.ok:
        return refuse(checked.errors)
    v = checked.values
    if demo_fill_on() and request.form.get("demo") == "1" and va.is_demo_email(v["email"]):
        gone = va.replace_demo(v["email"], checked.account_password)
        if gone:
            current_app.logger.info("Test application(s) %s replaced", ", ".join(gone))
    else:
        clash = _already(v["email"], v["path"], user.id if user else None)
        if clash:
            return refuse({"email": clash})
    if user is not None:
        user_id = user.id
    else:
        try:
            user_id = auth.create_account(first_name=v["first_name"], last_name=v["last_name"], email=v["email"],
                                          password=checked.account_password, intent="instructor")
        except auth.SignUpError as exc:
            if exc.field != "email":
                return refuse({exc.field if exc.field in ("password",) else "email": exc.message})
            try:                                        # the email has an account: its password signs in
                user_id = auth.authenticate(v["email"], checked.account_password)
            except auth.SignInError as err:
                message = str(err)
                if "match" in message:
                    message = ("An NBC account already uses this email. Enter that account's password, "
                               "or use a different email.")
                return refuse({"password": message})
    embedded = _embedded()
    try:
        saved = va.save(checked, request.remote_addr, user_id=user_id, sign_in_link=embedded)
    except aa.AlreadyApplied:
        return refuse({"email": aa.ALREADY_APPLIED})
    refs = [x["reference"] for x in (saved["vendor"], saved["associate"]) if x]
    current_app.logger.info("Application(s) %s received", ", ".join(refs))
    if embedded:
        done = url_for("vendors.received", ref=refs, t=saved["follow_token"], embed="1")
    elif saved["vendor"]:
        done = url_for("vendors.my_application", sent=saved["reference"])
    else:
        done = url_for("associates.my_application", sent=saved["reference"])
    return jsonify({"ok": True, "redirect": done}) if wants_json else redirect(done)


@bp.post("/become-a-vendor/certificates/read")
def read_certificate():
    """Step 5 sends each certificate file here as soon as it's chosen. The document reader lists every certificate
    in it (title, organization, level, expiry, name) for the applicant to confirm or correct before sending; the
    check after sending reuses the reading. Needs the consent tick box. JSON only."""
    if request.form.get("documents_consent") != "yes":
        return jsonify({"ok": False, "error": "Tick the box about how your documents are stored and read first."}), 400
    file = request.files.get("file")
    if file is None or not file.filename:
        return jsonify({"ok": False, "error": "Choose a file."}), 400
    data = file.read(va.MAX_FILE_BYTES + 1)
    kind = va.sniff(data)
    if len(data) > va.MAX_FILE_BYTES:
        return jsonify({"ok": False, "error": f"That file is over {va.MAX_FILE_BYTES // (1024 * 1024)} MB."}), 400
    if kind is None:
        return jsonify({"ok": False, "error": "Upload a PDF or a photo (JPG, PNG, HEIC or WebP)."}), 400
    try:
        found = vc.read_upload(data, kind, client_ip=request.remote_addr,
                               email=(request.form.get("email") or "").strip().lower() or None)
    except vc.TooManyReadings:
        return jsonify({"ok": True, "manual": True,
                        "message": "We've read a lot of files from here in the past hour. Type in what this "
                                   "certificate says, and we'll check it after you send."})
    except vc.Unreadable:
        return jsonify({"ok": True, "manual": True,
                        "message": "We can't read this kind of photo automatically. Type in what it says, or upload "
                                   "a PDF or JPG instead."})
    except Exception:                                     # the reader is down: the applicant can still go on
        current_app.logger.exception("certificate reading failed")
        return jsonify({"ok": True, "manual": True,
                        "message": "We couldn't read this file automatically just now. Type in what it says; we'll "
                                   "check it after you send."})
    if found is None:
        return jsonify({"ok": True, "manual": True, "message": "Type in what this certificate says."})
    rule = vc.red_cross_rule()
    certs = found["certificates"]
    today = date.today()
    for c in certs:
        c["counts"] = vc.current_instructor(c, today)
        c["red_cross"] = vc.red_cross_ok([c], today, rule)
    return jsonify({"ok": True, "manual": False, "certificates": certs, "readable": found["readable"],
                    "document_kind": found["document_kind"],
                    "message": None if certs else "We couldn't find a certificate in this file. Check it's your "
                                                  "instructor certificate, or type in what it says."})


@bp.get("/become-a-vendor/email-check")
def email_check():
    """Step 3 asks, as soon as an email is typed, whether that email already applied (so nobody fills in the
    whole form twice). Says only yes or no; the test applicant's address says it will be replaced."""
    email = request.args.get("email", "").strip().lower()[:200]
    if not va._EMAIL.match(email):
        return jsonify({"exists": False})
    if demo_fill_on() and va.is_demo_email(email):
        return jsonify({"exists": False, "test_data": True})
    vendor, associate = va.existing_application(email) is not None, aa.existing(email) is not None
    path = request.args.get("path", "")
    clash = (vendor and va.has_vendor(path)) or (associate and va.has_associate(path))
    return jsonify({"exists": bool(clash), "vendor": vendor, "associate": associate,
                    "message": _already(email, path) if clash else None})


def _already(email: str, path: str, user_id: int | None = None) -> str | None:
    """Why this email can't send this path again, or None. A vendor application (any status) blocks another vendor
    one; an open Associate Partner application blocks another Associate one. The other track stays open."""
    vendor = va.has_vendor(path) and va.existing_application(email, user_id)
    associate = va.has_associate(path) and aa.existing(email, user_id)
    if vendor and associate:
        return ("We already have a vendor application and an Associate Partner application from this email. Sign in "
                "with it to see where they stand.")
    if vendor:
        return va.ALREADY_APPLIED + (" To add the Associate Partner program, choose Associate Partner only."
                                     if va.has_associate(path) else "")
    if associate:
        return aa.ALREADY_APPLIED + (" To add the vendor application, choose Vendor instructor."
                                     if path == "vendor_associate" else "")
    return None


@bp.get("/become-a-vendor/received")
def received():
    refs = [r for r in request.args.getlist("ref") if re.fullmatch(r"(VA|AP)-[A-Z0-9]{6}", r)][:2]
    token = request.args.get("t", "")
    return render_template("vendors/received.html", refs=refs, vendor=[r for r in refs if r.startswith("VA-")],
                           partner=[r for r in refs if r.startswith("AP-")],
                           follow=token if re.fullmatch(r"[\w-]{20,80}", token) else None,
                           embed=_embedded(), contact=va.CONTACT)


@bp.get("/become-a-vendor/follow/<token>")
def follow(token: str):
    """A one-time link to an application.
    * It has its account (the "Track my application" link after sending from another website): opening it signs
      that account in on this site and shows the application.
    * It has no account yet (a link staff sent): sign in or make an account, and that account follows it."""
    found = va.by_follow_token(token)
    user = auth.current_user()
    if found is None:
        partner = aa.by_follow_token(token)           # an Associate Partner only application, sent from a frame
        if partner is None or not partner["user_account_id"]:
            return render_template("vendors/follow.html", found=None, contact=va.CONTACT), 404
        with db.transaction() as conn:
            aa.use_follow_token(conn, partner["id"])
        if user is None or user.id != partner["user_account_id"]:
            if user is not None:
                auth.sign_out()
            auth._start_session(partner["user_account_id"])
        flash("You're signed in. This is where your application stands; sign in with your email and password "
              "any time to check it.", "ok")
        return redirect(url_for("associates.my_application"))
    if found["user_account_id"]:
        with db.transaction() as conn:
            va.use_follow_token(conn, found["id"])
        if user is None or user.id != found["user_account_id"]:
            if user is not None:
                auth.sign_out()
            auth._start_session(found["user_account_id"])
        flash("You're signed in. This is where your application stands; sign in with your email and password "
              "any time to check it.", "ok")
        return redirect(url_for("vendors.my_application"))
    if user is None:
        here = url_for("vendors.follow", token=token)
        return render_template("vendors/follow.html", found=found, contact=va.CONTACT,
                               create=url_for("account.create_account", next=here, email=found["email"]),
                               sign_in=url_for("account.sign_in", next=here))
    with db.transaction() as conn:
        va.link_account(conn, found["id"], user.id, "Followed from a link Vendor Relations sent.")
    flash("Your application is linked to this account. You'll see its status here whenever you sign in.", "ok")
    return redirect(url_for("vendors.my_application"))


# --- The applicant -------------------------------------------------------------------------------------------------

APPLICANT_CAN_UPLOAD = ("checking", "waiting_on_applicant", "with_staff")

# The applicant's journey (build spec: steps 2 to 6), shown on their page. The Professional Responsibilities
# Agreement and the Handbook are done with the documents, before the onboarding call (Recruiting, Dec 2026).
JOURNEY = [
    ("Application sent", "Your answers and documents are in."),
    ("Document checks", "We check each document automatically; Vendor Relations looks at anything unclear."),
    ("Verified", "Every required document passed, including your W-9 and signed Professional Responsibilities "
                 "Agreement."),
    ("Onboarding call", "A call with Vendor Relations to welcome you and answer your questions."),
    ("Active", "After the Enrollware tutorial, you request open classes near you."),
]
# status -> (journey step it's on, 0-based; what the applicant does next)
NEXT_STEPS = {
    "applied": (1, ["We're checking your documents now. It usually takes a few minutes: refresh this page to see "
                    "each result.", "Nothing for you to do yet."]),
    "needs_fix": (1, ["Look for the documents marked \"Please upload a new one\" below: each says why.",
                      "Upload a new copy of each one. We check it again straight away."]),
    "bridge_course": (1, ["Vendor Relations will send you the details of the free virtual Red Cross Bridge Course.",
                          "Take the course. When you pass, upload your new Red Cross instructor certificate below.",
                          "We check it straight away and move your application on."]),
    "manual_review": (1, ["Vendor Relations is looking at one or more of your documents by hand.",
                          "Nothing for you to do right now: we'll contact you if we need anything."]),
    "verified": (3, ["Vendor Relations will contact you to book your onboarding call.",
                     "Keep an eye on your email and phone (calls and texts come from 434-200-8442)."]),
    "call_booked": (3, ["Join your onboarding call at the time you booked.",
                        "On the call you go over how classes work and how you're paid. Bring your questions."]),
    "signed": (4, ["Complete the Enrollware tutorial we email you.",
                   "Then your account opens for class requests."]),
    "active": (5, ["You're all set: request open classes near you from your instructor portal."]),
}
STAGE_STEP = {"checking": 1, "waiting_on_applicant": 1, "with_staff": 1, "approved": 3, "active": 5, "closed": None}
# Before the onboarding call: what's left of the Handbook and the agreement (with the downloads ready).
BEFORE_CALL_STAGES = ("checking", "waiting_on_applicant", "with_staff", "approved")
APPLICANT_CHECK = {"received": "Being checked", "passed": "Accepted", "failed": "Please upload a new one",
                   "in_review": "Being reviewed by Vendor Relations"}


@bp.get("/my/vendor-application")
@auth.login_required
def my_application():
    user = auth.current_user()
    if request.args.get("sent"):
        flash("Thank you, we have your application. Your account is set up: sign in with your email and password "
              "any time to see where it stands.", "ok")
        return redirect(url_for("vendors.my_application"))
    a = va.for_account(user)
    tabs = _tabs(user)
    downloads = va.downloads()
    if a is None:
        return render_template("vendors/mine.html", a=None, contact=va.CONTACT, tabs=tabs, downloads=downloads)
    docs = db.fetch_all("""
        SELECT id, doc_type, cert_key, file_name, check_status, check_reason, created_at, checked_at, check_details
          FROM vendor_application_documents
         WHERE vendor_application_id = :a AND replaced_at IS NULL
         ORDER BY CASE doc_type WHEN 'instructor_cert' THEN 1 WHEN 'cert_update' THEN 2 ELSE 3 END, id
    """, a=a["id"])
    messages = db.fetch_all("""
        SELECT note, created_at FROM vendor_application_events
         WHERE vendor_application_id = :a AND for_applicant ORDER BY created_at DESC
    """, a=a["id"])
    step, todo = NEXT_STEPS.get(a["status"], (STAGE_STEP.get(a["stage"]), [a["applicant_message"]]))
    if a["stage"] == "closed":
        step, todo = None, []
    counts = {k: sum(1 for d in docs if d["check_status"] == k) for k in ("passed", "failed", "in_review", "received")}
    for d in docs:
        d["checklist"] = vc.applicant_checklist(d["doc_type"], d["check_details"], d["check_status"],
                                                a["first_name"], a["last_name"])
        d["check_details"] = None                    # nothing else of the reading goes to the page
    ready = {d["code"] for d in downloads if d["ready"]}
    agreement = next((d for d in docs if d["doc_type"] == "responsibilities_agreement"), None)
    before_call = a["stage"] in BEFORE_CALL_STAGES
    owed = []                                     # what's left before the onboarding call
    if (before_call and "responsibilities_agreement" in ready and agreement is None
            and not a.get("responsibilities_signed_at")):
        owed.append("responsibilities_agreement")
    if before_call and "instructor_handbook" in ready and not a["handbook_read_at"]:
        owed.append("instructor_handbook")
    if owed and step is not None:
        todo = [*({"responsibilities_agreement": "Download the Professional Responsibilities Agreement below, sign "
                                              "it and upload the signed copy.",
                   "instructor_handbook": "Read the Instructor Handbook below and confirm you've read it."}[o]
                  for o in owed),
                *todo]
    return render_template("vendors/mine.html", a=a, docs=docs, messages=messages, contact=va.CONTACT,
                           tabs=tabs, downloads=downloads, owed=owed, before_call=before_call,
                           journey=JOURNEY, step=step, todo=todo, counts=counts,
                           doc_labels=va.DOC_LABELS, cert_labels={k: l for k, _, l in va.CERT_SLOTS},
                           check_labels=APPLICANT_CHECK, can_upload=a["stage"] in APPLICANT_CAN_UPLOAD,
                           arc_slots=[], bridge_url=bridge_url(),
                           today=date.today().isoformat())


def _own_application() -> dict:
    user = auth.current_user()
    a = va.for_account(user)
    if a is None:
        abort(404)
    if a["stage"] not in APPLICANT_CAN_UPLOAD:
        flash("This application can't take new uploads. Contact Vendor Relations if something needs changing.", "error")
        abort(redirect(url_for("vendors.my_application")))
    return a


def _one_upload(field: str, label: str, images_only: bool = False) -> tuple[str, str, bytes]:
    errors: dict[str, str] = {}
    files = va._read_files(request.files, field, label, images_only, 1, errors)
    if errors or not files:
        flash(errors.get(field) or "Choose a file to upload.", "error")
        abort(redirect(url_for("vendors.my_application")))
    return files[0]


def _file_response(d: dict) -> Response:
    """An uploaded file, inline (or ?download=1). Sandboxed and never sniffed as HTML: it's applicant content."""
    safe_name = re.sub(r'[^\w.\- ]', "_", d["file_name"]) or "document"
    disposition = "attachment" if request.args.get("download") == "1" else "inline"
    return Response(bytes(d["data"]), mimetype=d["content_type"], headers={
        "Content-Disposition": f'{disposition}; filename="{safe_name}"',
        "Content-Security-Policy": "sandbox; default-src 'none'; img-src 'self'; style-src 'unsafe-inline'",
        "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})


@bp.get("/my/vendor-application/documents/<int:doc_id>")
@auth.login_required
def my_document(doc_id: int):
    """The applicant's own uploaded file, to check what they sent (Preview on their Documents tab)."""
    a = va.for_account(auth.current_user())
    if a is None:
        abort(404)
    d = db.fetch_one("""
        SELECT file_name, content_type, data FROM vendor_application_documents
         WHERE id = :d AND vendor_application_id = :a AND replaced_at IS NULL
    """, d=doc_id, a=a["id"])
    if d is None:
        abort(404)
    return _file_response(d)


@bp.post("/my/vendor-application/documents/<int:doc_id>")
@auth.login_required
def my_replace(doc_id: int):
    """A new file for a document the checks (or Vendor Relations) asked to have uploaded again."""
    a = _own_application()
    old = db.fetch_one("""
        SELECT id, doc_type, cert_key, stated_expires_on FROM vendor_application_documents
         WHERE id = :d AND vendor_application_id = :a AND replaced_at IS NULL AND check_status = 'failed'
    """, d=doc_id, a=a["id"])
    if old is None:
        abort(404)
    label = va.DOC_LABELS.get(old["doc_type"], "document")
    name, kind, data = _one_upload("file", label, images_only=old["doc_type"] == "equipment_photo")
    expires = va._date(request.form.get("expires_on", "")) if old["cert_key"] else None
    with db.transaction() as conn:
        conn.execute(text("SELECT 1 FROM vendor_applications WHERE id = :a FOR NO KEY UPDATE"), {"a": a["id"]})
        gone = conn.execute(text("""
            UPDATE vendor_application_documents SET replaced_at = now()
             WHERE id = :d AND replaced_at IS NULL AND check_status = 'failed'
        """), {"d": doc_id}).rowcount
        if not gone:
            abort(409)
        new_id = va.add_document(conn, a["id"], va.Upload("resubmission", old["doc_type"], name, kind, data,
                                                          old["cert_key"], expires or old["stated_expires_on"]),
                                 replaces=doc_id)
        conn.execute(text("""
            INSERT INTO vendor_application_events (vendor_application_id, kind, document_id, note)
            VALUES (:a, 'upload', :d, :n)
        """), {"a": a["id"], "d": new_id, "n": f"The applicant uploaded a new {label.lower()}."})
    flash(f"Thank you. Your new {label.lower()} is being checked.", "ok")
    return redirect(url_for("vendors.my_application"))


@bp.post("/my/vendor-application/certificate")
@auth.login_required
def my_certificate():
    """Add a Red Cross instructor certificate (after the Bridge Course, or one that was missing)."""
    a = _own_application()
    slot, expires = None, None              # the document reader reads which certificate it is and its expiry
    login = request.form.get("red_cross_login_email", "").strip()[:200] or a["red_cross_login_email"]
    if not login or not va._EMAIL.match(login):
        flash("Enter the email you sign in to the Red Cross Learning Center with.", "error")
        return redirect(url_for("vendors.my_application"))
    name, kind, data = _one_upload("file", "Red Cross instructor certificate")
    with db.transaction() as conn:
        conn.execute(text("SELECT 1 FROM vendor_applications WHERE id = :a FOR NO KEY UPDATE"), {"a": a["id"]})
        new_id = va.add_document(conn, a["id"], va.Upload("resubmission", "instructor_cert", name, kind, data,
                                                          slot, expires))
        conn.execute(text("""
            UPDATE vendor_applications
               SET red_cross_login_email = :login,
                   certifying_orgs = CASE WHEN 'ARC' = ANY (certifying_orgs) THEN certifying_orgs
                                          ELSE array_append(certifying_orgs, 'ARC') END
             WHERE id = :a
        """), {"a": a["id"], "login": login})
        conn.execute(text("""
            INSERT INTO vendor_application_events (vendor_application_id, kind, document_id, note)
            VALUES (:a, 'upload', :d, 'The applicant added a Red Cross instructor certificate.')
        """), {"a": a["id"], "d": new_id})
    flash("Thank you. Your Red Cross certificate is being checked.", "ok")
    return redirect(url_for("vendors.my_application"))


def _before_call_application() -> dict:
    a = va.for_account(auth.current_user())
    if a is None:
        abort(404)
    if a["stage"] not in BEFORE_CALL_STAGES:
        flash("This application is past its onboarding call. Contact Vendor Relations if something needs changing.",
              "error")
        abort(redirect(url_for("vendors.my_application")))
    return a


@bp.post("/my/vendor-application/agreement/sign")
@auth.login_required
def my_agreement_sign():
    """Sign the Professional Responsibilities Agreement electronically from the account page (its section X allows
    electronic signatures): tick to agree and type the name on the application."""
    a = _before_call_application()
    typed = (request.form.get("signature_name") or "").strip()[:160]
    if request.form.get("responsibilities_agree") != "yes" or not va.same_name(typed, a["first_name"], a["last_name"]):
        flash(f"Tick the box to agree, and type your name as it is on your application: {a['first_name']} "
              f"{a['last_name']}.", "error")
        return redirect(url_for("vendors.my_application") + "#agreement")
    with db.transaction() as conn:
        done = conn.execute(text("""
            UPDATE vendor_applications
               SET responsibilities_signed_at = now(), signature_name = COALESCE(signature_name, :n),
                   signed_at = COALESCE(signed_at, now()),
                   terms_version = trim(COALESCE(terms_version, '') || ' pra:' || :v)
             WHERE id = :a AND responsibilities_signed_at IS NULL
        """), {"a": a["id"], "n": typed, "v": va.download_hash("responsibilities_agreement")}).rowcount
        if done:
            conn.execute(text("""
                INSERT INTO vendor_application_events (vendor_application_id, kind, note)
                VALUES (:a, 'upload', 'The applicant signed the Professional Responsibilities Agreement electronically.')
            """), {"a": a["id"]})
            vc.settle(conn, a["id"])
    flash("Thank you. Your agreement is signed.", "ok")
    return redirect(url_for("vendors.my_application"))


@bp.post("/my/vendor-application/agreement")
@auth.login_required
def my_agreement():
    """A signed copy of the Professional Responsibilities Agreement, uploaded (still accepted; signing on the page is
    simpler)."""
    a = _before_call_application()
    name, kind, data = _one_upload("file", "Professional Responsibilities Agreement")
    with db.transaction() as conn:
        conn.execute(text("SELECT 1 FROM vendor_applications WHERE id = :a FOR NO KEY UPDATE"), {"a": a["id"]})
        old = conn.execute(text("""
            SELECT id FROM vendor_application_documents
             WHERE vendor_application_id = :a AND doc_type = 'responsibilities_agreement' AND replaced_at IS NULL
        """), {"a": a["id"]}).scalar()
        if old:
            conn.execute(text("UPDATE vendor_application_documents SET replaced_at = now() WHERE id = :d"), {"d": old})
        new_id = va.add_document(conn, a["id"], va.Upload("resubmission" if old else "agreement",
                                                          "responsibilities_agreement", name, kind, data),
                                 replaces=old)
        conn.execute(text("""
            INSERT INTO vendor_application_events (vendor_application_id, kind, document_id, note)
            VALUES (:a, 'upload', :d, 'The applicant uploaded the signed Professional Responsibilities Agreement.')
        """), {"a": a["id"], "d": new_id})
    flash("Thank you. Your signed agreement is being checked.", "ok")
    return redirect(url_for("vendors.my_application"))


@bp.post("/my/vendor-application/handbook")
@auth.login_required
def my_handbook():
    a = _before_call_application()
    if request.form.get("handbook_read") != "yes":
        flash("Tick the box to confirm you've read the Instructor Handbook.", "error")
        return redirect(url_for("vendors.my_application"))
    with db.transaction() as conn:
        done = conn.execute(text("""
            UPDATE vendor_applications SET handbook_read_at = now() WHERE id = :a AND handbook_read_at IS NULL
        """), {"a": a["id"]}).rowcount
        if done:
            conn.execute(text("""
                INSERT INTO vendor_application_events (vendor_application_id, kind, note)
                VALUES (:a, 'upload', 'The applicant confirmed they read the Instructor Handbook.')
            """), {"a": a["id"]})
            vc.settle(conn, a["id"])
    flash("Thank you for reading the Instructor Handbook.", "ok")
    return redirect(url_for("vendors.my_application"))


def _tabs(user) -> list[dict]:
    """The two application tabs on the account: each track is separate; either, both or neither."""
    return [{"endpoint": "vendors.my_application", "label": "Vendor application",
             "on": va.application_stage(user) is not None, "current": request.endpoint.startswith("vendors.")},
            {"endpoint": "associates.my_application", "label": "Associate Partner application",
             "on": aa.has_application(user), "current": request.endpoint.startswith("associates.")}]


DOWNLOAD_LINK_HOURS = 24


def _download_signer():
    from itsdangerous import URLSafeTimedSerializer
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt="vendor-download")


def download_url(code: str) -> str:
    """A link to one of the applicant documents. The W-9 is the IRS's public form; the Handbook (confidential) and
    the agreement get a signed link that works for DOWNLOAD_LINK_HOURS, not a fixed public address."""
    if code == "w9":
        return url_for("vendors.download", code=code)
    return url_for("vendors.download", code=code, t=_download_signer().dumps(code))


@bp.app_template_global("download_url")
def _download_url_global(code: str) -> str:
    return download_url(code)


@bp.get("/become-a-vendor/downloads/<code>")
def download(code: str):
    """The W-9, the Instructor Handbook or the Professional Responsibilities Agreement: the link (the IRS's W-9),
    the PDF uploaded on Recruiting settings, or the version that ships with the app. The Handbook and agreement need
    the signed link from the form or the applicant's page (or staff who can see applications)."""
    row = db.fetch_one("SELECT label, link_url, file_name, data FROM vendor_form_downloads WHERE code = :c", c=code)
    if row is None:
        abort(404)
    if row["link_url"]:
        return redirect(row["link_url"])
    from itsdangerous import BadSignature, SignatureExpired
    user = auth.current_user()
    try:
        allowed = _download_signer().loads(request.args.get("t", ""), max_age=DOWNLOAD_LINK_HOURS * 3600) == code
    except (BadSignature, SignatureExpired):
        allowed = False
    allowed = allowed or bool(user and (user.can("vendor_application.view") or va.application_stage(user)
                                       or aa.has_application(user)))
    if not allowed:
        abort(403, description="This link has expired. Open the application form or your application page again "
                               "for a new one.")
    if row["data"] is not None:
        data, name = bytes(row["data"]), row["file_name"]
    elif va.bundled_download(code):
        path = va.bundled_download(code)
        data, name = path.read_bytes(), path.name
    else:
        abort(404)
    safe = re.sub(r"[^\w.-]+", "_", name)[:120] or "document.pdf"
    resp = Response(data, mimetype="application/pdf")
    resp.headers["Content-Disposition"] = f'inline; filename="{safe}"'
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "private, no-store"
    resp.headers["X-Robots-Tag"] = "noindex"
    return resp


# --- Staff -------------------------------------------------------------------------------------------------------

STAGES = [("checking", "Being checked"), ("waiting_on_applicant", "Waiting on the applicant"),
          ("with_staff", "With Vendor Relations"), ("approved", "Approved, onboarding"), ("active", "Active"),
          ("closed", "Closed")]
STAGE_LABELS = dict(STAGES)


def statuses(*, active_only: bool = False) -> list[dict]:
    return db.fetch_all("""
        SELECT code, label, stage, applicant_message, staff_note, built_in, active, sort_order
          FROM vendor_application_statuses
         WHERE (NOT :only OR active)
         ORDER BY array_position(ARRAY['checking', 'waiting_on_applicant', 'with_staff', 'approved', 'active',
                                       'closed'], stage), sort_order, label
    """, only=active_only)


@bp.get("/vendor-applications")
@auth.permission_required("vendor_application.view")
def applications():
    status = request.args.get("status", "")
    q = request.args.get("q", "").strip()
    rows = db.fetch_all("""
        SELECT a.id, a.reference, a.status, s.label AS status_label, s.stage, a.path, a.first_name, a.last_name,
               a.email, a.city, a.state_code, a.instructor_stage, a.certifying_orgs, a.submitted_at,
               a.status_changed_at,
               count(d.id) FILTER (WHERE d.replaced_at IS NULL) AS docs,
               count(d.id) FILTER (WHERE d.replaced_at IS NULL AND d.check_status = 'passed') AS passed,
               count(d.id) FILTER (WHERE d.replaced_at IS NULL AND d.check_status = 'failed') AS failed,
               count(d.id) FILTER (WHERE d.replaced_at IS NULL AND d.check_status = 'in_review') AS flagged,
               count(d.id) FILTER (WHERE d.replaced_at IS NULL AND d.check_status = 'received') AS unchecked,
               max(d.checked_at) AS last_checked,
               string_agg(CASE WHEN d.replaced_at IS NULL AND d.check_status IN ('failed', 'in_review')
                               THEN d.doc_type END, ',') AS problem_types
          FROM vendor_applications a
          JOIN vendor_application_statuses s ON s.code = a.status
          LEFT JOIN vendor_application_documents d ON d.vendor_application_id = a.id
         WHERE (:status = '' OR a.status = :status)
           AND (:q = '' OR a.first_name || ' ' || a.last_name ILIKE '%' || :q || '%' OR a.email ILIKE '%' || :q || '%'
                OR a.reference ILIKE :q)
         GROUP BY a.id, s.label, s.stage
         ORDER BY a.status_changed_at DESC
         LIMIT 200
    """, status=status, q=q)
    counts = {r["status"]: r["n"] for r in db.fetch_all(
        "SELECT status, count(*) AS n FROM vendor_applications GROUP BY status")}
    tabs = [s for s in statuses() if s["active"] or counts.get(s["code"])]
    for r in rows:
        r["problems"] = sorted({va.DOC_LABELS.get(t, t) for t in (r["problem_types"] or "").split(",") if t})
    return render_template("vendors/applications.html", rows=rows, counts=counts, status=status, q=q, tabs=tabs,
                           stages=dict(va.STAGES), paths={p: l for p, l, _ in va.PATHS},
                           checks_on=anthropic.configured(),
                           embed_url=url_for("vendors.apply", embed="1", _external=True))


@bp.get("/vendor-applications/<int:app_id>")
@auth.permission_required("vendor_application.view")
def application(app_id: int):
    a = db.fetch_one("""
        SELECT a.*, s.label AS status_label, s.stage, s.staff_note AS status_note, u.display_name AS account_name,
               u.email AS account_email
          FROM vendor_applications a
          JOIN vendor_application_statuses s ON s.code = a.status
          LEFT JOIN user_accounts u ON u.id = a.user_account_id
         WHERE a.id = :id
    """, id=app_id)
    if a is None:
        abort(404)
    docs = db.fetch_all("""
        SELECT d.id, d.doc_type, d.cert_key, d.stated_expires_on, d.expires_on, d.file_name, d.content_type,
               d.size_bytes, d.stated_details, d.check_status, d.check_reason, d.check_details, d.checked_at, d.source, d.replaced_at,
               d.created_at, u.display_name AS decided_by
          FROM vendor_application_documents d LEFT JOIN user_accounts u ON u.id = d.decided_by_user_id
         WHERE d.vendor_application_id = :id
         ORDER BY d.replaced_at IS NOT NULL, d.id
    """, id=app_id)
    events = db.fetch_all("""
        SELECT e.kind, e.note, e.for_applicant, e.created_at, f.label AS from_label, t.label AS to_label,
               u.display_name AS actor
          FROM vendor_application_events e
          LEFT JOIN vendor_application_statuses f ON f.code = e.from_status
          LEFT JOIN vendor_application_statuses t ON t.code = e.to_status
          LEFT JOIN user_accounts u ON u.id = e.actor_user_id
         WHERE e.vendor_application_id = :id
         ORDER BY e.created_at DESC, e.id DESC
    """, id=app_id)
    current = [d for d in docs if d["replaced_at"] is None]
    read = [d for d in docs if (d["check_details"] or {}).get("model")]
    for d in docs:
        f = d["check_details"] or {}
        d["claude_result"] = f.get("result") or (d["check_status"] if f.get("model") and not d["decided_by"] else None)
        d["cost"] = vc.cost(f)
        d["summary"] = vc.summary(d["doc_type"], d["check_details"])
    costs = [d["cost"] for d in read if d["cost"] is not None]
    jobs = db.fetch_all("""
        SELECT j.status, j.attempts, j.last_error, j.run_after, d.doc_type
          FROM outbox_jobs j JOIN vendor_application_documents d ON d.id = j.entity_id
         WHERE j.target = 'internal' AND j.operation = 'vendor_document_check' AND d.vendor_application_id = :a
           AND j.status IN ('pending', 'running', 'failed', 'dead') AND d.replaced_at IS NULL
    """, a=app_id)
    ai = {"read": len(read), "current": len(current),
          "passed": sum(1 for d in read if d["claude_result"] == "passed"),
          "failed": sum(1 for d in read if d["claude_result"] == "failed"),
          "in_review": sum(1 for d in read if d["claude_result"] == "in_review"),
          "overridden": sum(1 for d in read if d["decided_by"] and d["claude_result"]
                            and d["claude_result"] != d["check_status"]),
          "by_staff": sum(1 for d in current if d["decided_by"]),
          "waiting": sum(1 for d in current if d["check_status"] == "received"),
          "tokens": sum(int((d["check_details"] or {}).get("input_tokens") or 0)
                        + int((d["check_details"] or {}).get("output_tokens") or 0) for d in read),
          "cost": sum(costs) if costs else None,
          "seconds": sum(int((d["check_details"] or {}).get("duration_ms") or 0) for d in read) / 1000,
          "last": max((d["checked_at"] for d in read if d["checked_at"]), default=None),
          "models": sorted({str(d["check_details"].get("model")) for d in read}),
          "decision": next((e for e in events if e["kind"] == "status" and not e["actor"]), None),
          "jobs": jobs}
    user = auth.current_user()
    partner = db.fetch_one("""
        SELECT id, reference, status FROM associate_applications
         WHERE vendor_application_id = :id OR lower(email) = lower(:e)
         ORDER BY vendor_application_id = :id DESC NULLS LAST, submitted_at DESC LIMIT 1
    """, id=app_id, e=a["email"])
    return render_template("vendors/application.html", a=a, docs=docs, events=events, ai=ai,
                           partner=partner, partner_labels=aa.STATUS_LABELS,
                           can_see_partner="associate_application.view" in user.permissions,
                           detail_keys=vc.DETAIL_KEYS,
                           statuses=statuses(active_only=True), stage_labels=STAGE_LABELS,
                           can_manage="vendor_application.manage" in user.permissions,
                           doc_labels=va.DOC_LABELS, cert_labels={k: l for k, _, l in va.CERT_SLOTS},
                           check_labels=vc.CHECK_LABELS, stages=dict(va.STAGES), paths={p: l for p, l, _ in va.PATHS},
                           equipment=va.EQUIPMENT, need_each=va.REQUIRED_EACH, checks_on=anthropic.configured(),
                           auto_statuses=vc.AUTO_STATUSES)


def _app_or_404(conn, app_id: int) -> dict:
    a = conn.execute(text("SELECT * FROM vendor_applications WHERE id = :a FOR NO KEY UPDATE"),
                     {"a": app_id}).mappings().first()
    if a is None:
        abort(404)
    return dict(a)


def _back(app_id: int):
    return redirect(url_for("vendors.application", app_id=app_id))


@bp.post("/vendor-applications/<int:app_id>/status")
@auth.permission_required("vendor_application.manage")
def set_status(app_id: int):
    """Set a status from the list. Staff always say why (the note); a message for the applicant is optional."""
    user = auth.current_user()
    code = request.form.get("status", "")
    note = request.form.get("note", "").strip()[:2000]
    message = request.form.get("message", "").strip()[:2000]
    if not note:
        flash("Write a note saying why the status changes.", "error")
        return _back(app_id)
    chosen = db.fetch_one("SELECT code, label FROM vendor_application_statuses WHERE code = :c AND active", c=code)
    if chosen is None:
        flash("Choose a status from the list.", "error")
        return _back(app_id)
    with db.transaction() as conn:
        a = _app_or_404(conn, app_id)
        if a["status"] == code:
            flash(f"It's already {chosen['label']}.", "error")
            return _back(app_id)
        conn.execute(text("UPDATE vendor_applications SET status = :s WHERE id = :a"), {"s": code, "a": app_id})
        conn.execute(text("""
            INSERT INTO vendor_application_events (vendor_application_id, kind, from_status, to_status, note, actor_user_id)
            VALUES (:a, 'status', :f, :t, :n, :u)
        """), {"a": app_id, "f": a["status"], "t": code, "n": note, "u": user.id})
        if message:
            conn.execute(text("""
                INSERT INTO vendor_application_events (vendor_application_id, kind, note, for_applicant, actor_user_id)
                VALUES (:a, 'note', :n, true, :u)
            """), {"a": app_id, "n": message, "u": user.id})
        audit.record(conn, "vendor_application.status", "vendor_application", app_id,
                     before={"status": a["status"]}, after={"status": code, "message_to_applicant": bool(message)},
                     reason=note)
    flash(f"Status set to {chosen['label']}.", "ok")
    return _back(app_id)


@bp.post("/vendor-applications/<int:app_id>/notes")
@auth.permission_required("vendor_application.manage")
def add_note(app_id: int):
    user = auth.current_user()
    note = request.form.get("note", "").strip()[:2000]
    shown = request.form.get("for_applicant") == "1"
    if not note:
        flash("Write the note first.", "error")
        return _back(app_id)
    with db.transaction() as conn:
        _app_or_404(conn, app_id)
        conn.execute(text("""
            INSERT INTO vendor_application_events (vendor_application_id, kind, note, for_applicant, actor_user_id)
            VALUES (:a, 'note', :n, :shown, :u)
        """), {"a": app_id, "n": note, "shown": shown, "u": user.id})
        audit.record(conn, "vendor_application.note", "vendor_application", app_id, after={"for_applicant": shown})
    flash("Note added" + (" (the applicant sees it)." if shown else "."), "ok")
    return _back(app_id)


@bp.post("/vendor-applications/<int:app_id>/documents/<int:doc_id>/decide")
@auth.permission_required("vendor_application.manage")
def decide_document(app_id: int, doc_id: int):
    """Vendor Relations decides a document by hand (the manual review queue): pass it, or ask for a new one."""
    user = auth.current_user()
    decision = request.form.get("decision", "")
    note = request.form.get("note", "").strip()[:2000]
    reason = request.form.get("reason", "").strip()[:500]
    if decision not in ("passed", "failed"):
        abort(400)
    if not note:
        flash("Write a note saying why.", "error")
        return _back(app_id)
    if decision == "failed" and not reason:
        flash("Say what the applicant should upload instead (they read this).", "error")
        return _back(app_id)
    with db.transaction() as conn:
        a = _app_or_404(conn, app_id)
        d = conn.execute(text("""
            SELECT id, doc_type, check_status FROM vendor_application_documents
             WHERE id = :d AND vendor_application_id = :a AND replaced_at IS NULL
        """), {"d": doc_id, "a": app_id}).mappings().first()
        if d is None:
            abort(404)
        conn.execute(text("""
            UPDATE vendor_application_documents
               SET check_status = :s, check_reason = :r, decided_by_user_id = :u, checked_at = now()
             WHERE id = :d
        """), {"s": decision, "r": reason if decision == "failed" else None, "u": user.id, "d": doc_id})
        label = va.DOC_LABELS.get(d["doc_type"], d["doc_type"])
        conn.execute(text("""
            INSERT INTO vendor_application_events (vendor_application_id, kind, document_id, note, actor_user_id)
            VALUES (:a, 'document_decision', :d, :n, :u)
        """), {"a": app_id, "d": doc_id, "u": user.id,
               "n": f"{label}: {'passed' if decision == 'passed' else 'asked for a new one'}. {note}"})
        audit.record(conn, "vendor_application.document_decision", "vendor_application", app_id,
                     before={"document_id": doc_id, "check_status": d["check_status"]},
                     after={"document_id": doc_id, "check_status": decision}, reason=note)
        moved = vc.settle(conn, app_id)
    flash(f"{label} {'passed' if decision == 'passed' else 'sent back to the applicant'}."
          + (" The application moved on automatically." if moved else ""), "ok")
    return _back(app_id)


@bp.post("/vendor-applications/<int:app_id>/documents/<int:doc_id>/check-again")
@auth.permission_required("vendor_application.manage")
def check_again(app_id: int, doc_id: int):
    with db.transaction() as conn:
        _app_or_404(conn, app_id)
        n = conn.execute(text("""
            UPDATE vendor_application_documents
               SET check_status = 'received', check_reason = NULL, checked_at = NULL, decided_by_user_id = NULL
             WHERE id = :d AND vendor_application_id = :a AND replaced_at IS NULL
        """), {"d": doc_id, "a": app_id}).rowcount
        if not n:
            abort(404)
        vc.queue(conn, doc_id, again=datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f"))
        audit.record(conn, "vendor_application.check_again", "vendor_application", app_id,
                     after={"document_id": doc_id})
    flash("Sent to Claude again. The result shows here in a minute or two." if anthropic.configured() else
          "Queued. It's checked once ANTHROPIC_API_KEY is set.", "ok")
    return _back(app_id)


@bp.post("/vendor-applications/<int:app_id>/follow-link")
@auth.permission_required("vendor_application.manage")
def new_follow_link(app_id: int):
    with db.transaction() as conn:
        a = _app_or_404(conn, app_id)
        if a["user_account_id"]:
            flash("This application already has an account following it.", "error")
            return _back(app_id)
        raw = va.new_follow_link(conn, app_id)
        audit.record(conn, "vendor_application.follow_link", "vendor_application", app_id)
    link = url_for("vendors.follow", token=raw, _external=True)
    flash(f"Send this link to {a['first_name']} (it works once, for {va.FOLLOW_DAYS} days; earlier links stop "
          f"working): {link}", "ok")
    return _back(app_id)


@bp.post("/vendor-applications/<int:app_id>/account")
@auth.permission_required("vendor_application.manage")
def link_to_account(app_id: int):
    """Tie the application to an account that already exists (the applicant signs in with another email than the
    one they applied with). They then follow it there: status, messages and their document checks."""
    email = (request.form.get("email") or "").strip()
    with db.transaction() as conn:
        a = _app_or_404(conn, app_id)
        if a["user_account_id"]:
            flash("This application already has an account following it.", "error")
            return _back(app_id)
        account = conn.execute(text("""
            SELECT id, display_name, email, status FROM user_accounts WHERE lower(email) = lower(:e)
        """), {"e": email}).mappings().first()
        if account is None or account["status"] != "active":
            flash(f"No active account uses {email or 'that email'}. Check the spelling, or send them a follow "
                  "link instead.", "error")
            return _back(app_id)
        va.link_account(conn, app_id, account["id"], f"Tied by staff to the account {account['email']}.")
        audit.record(conn, "vendor_application.link_account", "vendor_application", app_id,
                     after={"user_account_id": account["id"], "email": account["email"]})
    flash(f"{account['display_name']} ({account['email']}) now follows this application when they sign in.", "ok")
    return _back(app_id)


# --- Tracker and AI check report (permission vendor_application.view) ----------------------------------------

@bp.get("/vendor-applications/tracker")
@auth.permission_required("vendor_application.view")
def tracker():
    """Every application on one board, one column per stage, with what needs staff attention first."""
    rows = db.fetch_all("""
        SELECT a.id, a.reference, a.first_name, a.last_name, a.city, a.state_code, a.status, s.label AS status_label,
               s.stage, a.status_changed_at, a.submitted_at, a.user_account_id,
               extract(day FROM now() - a.status_changed_at)::int AS days_in_status,
               count(d.id) FILTER (WHERE d.replaced_at IS NULL) AS docs,
               count(d.id) FILTER (WHERE d.replaced_at IS NULL AND d.check_status = 'passed') AS passed,
               count(d.id) FILTER (WHERE d.replaced_at IS NULL AND d.check_status = 'failed') AS failed,
               count(d.id) FILTER (WHERE d.replaced_at IS NULL AND d.check_status = 'in_review') AS flagged,
               count(d.id) FILTER (WHERE d.replaced_at IS NULL AND d.check_status = 'received') AS unchecked
          FROM vendor_applications a
          JOIN vendor_application_statuses s ON s.code = a.status
          LEFT JOIN vendor_application_documents d ON d.vendor_application_id = a.id
         WHERE :closed OR s.stage <> 'closed' OR a.status_changed_at > now() - interval '30 days'
         GROUP BY a.id, s.label, s.stage
         ORDER BY a.status_changed_at
    """, closed=request.args.get("closed") == "all")
    for r in rows:
        r["attention"] = (r["stage"] == "with_staff" or r["flagged"] > 0
                          or (r["stage"] == "waiting_on_applicant" and r["days_in_status"] >= 7)
                          or (r["stage"] == "checking" and r["days_in_status"] >= 1))
    columns = [(code, label, [r for r in rows if r["stage"] == code]) for code, label in STAGES]
    return render_template("vendors/tracker.html", columns=columns, total=len(rows),
                           attention=sum(1 for r in rows if r["attention"]),
                           show_closed=request.args.get("closed") == "all", checks_on=anthropic.configured())


REPORT_PERIODS = {"7": 7, "30": 30, "all": None}


@bp.get("/vendor-applications/ai-checks")
@auth.permission_required("vendor_application.view")
def ai_report():
    """What the automatic checks did: totals, by document type, common reasons, the queue and a log of checks."""
    period = request.args.get("days", "30")
    days = REPORT_PERIODS.get(period, 30)
    since = "now() - make_interval(days => :days)" if days else "'-infinity'::timestamptz"
    checked = db.fetch_all(f"""
        SELECT d.id, d.vendor_application_id AS app_id, a.reference, a.first_name, a.last_name, d.doc_type,
               d.cert_key, d.check_status, d.check_reason, d.check_details AS f, d.checked_at,
               d.decided_by_user_id IS NOT NULL AS decided_by_staff, u.display_name AS decided_by, d.replaced_at
          FROM vendor_application_documents d
          JOIN vendor_applications a ON a.id = d.vendor_application_id
          LEFT JOIN user_accounts u ON u.id = d.decided_by_user_id
         WHERE d.check_details ? 'model' AND d.checked_at >= {since}
         ORDER BY d.checked_at DESC
    """, days=days or 0)
    for r in checked:
        f = r["f"] or {}
        r["claude_result"] = f.get("result") or (r["check_status"] if not r["decided_by_staff"] else None)
        r["confidence"] = f.get("confidence")
        r["cost"] = vc.cost(f)
    n = len(checked)
    by_result = {k: sum(1 for r in checked if r["claude_result"] == k) for k in ("passed", "failed", "in_review")}
    overridden = [r for r in checked if r["decided_by_staff"] and r["claude_result"]]
    agreed = sum(1 for r in overridden if r["claude_result"] == r["check_status"])
    confs = [float(r["confidence"]) for r in checked if isinstance(r["confidence"], (int, float))]
    durations = [r["f"].get("duration_ms") for r in checked if (r["f"] or {}).get("duration_ms")]
    costs = [r["cost"] for r in checked if r["cost"] is not None]
    summary = {
        "checked": n, **by_result,
        "auto_decided": by_result["passed"] + by_result["failed"],
        "avg_confidence": sum(confs) / len(confs) if confs else None,
        "low_confidence": sum(1 for r in checked if isinstance(r["confidence"], (int, float))
                              and float(r["confidence"]) < float((r["f"] or {}).get("threshold") or 0.8)),
        "overridden": len(overridden), "agreed": agreed,
        "input_tokens": sum(int((r["f"] or {}).get("input_tokens") or 0) for r in checked),
        "output_tokens": sum(int((r["f"] or {}).get("output_tokens") or 0) for r in checked),
        "cost": sum(costs) if costs else None, "avg_seconds": (sum(durations) / len(durations) / 1000) if durations else None,
        "disqualifying": sum(1 for r in checked if (r["f"] or {}).get("disqualifying")),
        "models": sorted({str((r["f"] or {}).get("model")) for r in checked}),
    }
    by_type = []
    for t, label in va.DOC_LABELS.items():
        rows = [r for r in checked if r["doc_type"] == t]
        if not rows:
            continue
        c = [float(r["confidence"]) for r in rows if isinstance(r["confidence"], (int, float))]
        by_type.append({"label": label, "n": len(rows),
                        **{k: sum(1 for r in rows if r["claude_result"] == k) for k in ("passed", "failed", "in_review")},
                        "avg_confidence": sum(c) / len(c) if c else None})
    reasons: dict[tuple[str, str], int] = {}
    for r in checked:
        reason = (r["f"] or {}).get("result_reason") or (r["check_reason"] if not r["decided_by_staff"] else None)
        if r["claude_result"] in ("failed", "in_review") and reason:
            text_ = re.sub(r"\s+", " ", reason).strip()
            key = (va.DOC_LABELS.get(r["doc_type"], r["doc_type"]), text_ if len(text_) <= 240 else text_[:237] + "…")
            reasons[key] = reasons.get(key, 0) + 1
    top_reasons = sorted(reasons.items(), key=lambda kv: -kv[1])[:8]
    jobs = db.fetch_all("""
        SELECT j.id, j.status, j.attempts, j.max_attempts, j.last_error, j.run_after, j.created_at, j.updated_at,
               d.id AS doc_id, d.doc_type, a.id AS app_id, a.reference, a.first_name, a.last_name
          FROM outbox_jobs j
          LEFT JOIN vendor_application_documents d ON d.id = j.entity_id
          LEFT JOIN vendor_applications a ON a.id = d.vendor_application_id
         WHERE j.target = 'internal' AND j.operation = 'vendor_document_check'
           AND j.status IN ('pending', 'running', 'failed', 'dead')
         ORDER BY j.status = 'dead' DESC, j.status = 'failed' DESC, j.created_at
         LIMIT 200
    """)
    user = auth.current_user()
    return render_template("vendors/ai_report.html", summary=summary, by_type=by_type, top_reasons=top_reasons,
                           log=checked[:150], more=max(0, n - 150), jobs=[j for j in jobs if j["doc_id"]],
                           period=period, periods=[("7", "Last 7 days"), ("30", "Last 30 days"), ("all", "All time")],
                           doc_labels=va.DOC_LABELS, check_labels=vc.CHECK_LABELS, checks_on=anthropic.configured(),
                           model=anthropic.model(), conf=vc.settings(), prices=vc.PRICES,
                           can_manage="vendor_application.manage" in user.permissions)


@bp.post("/vendor-applications/ai-checks/jobs/<int:job_id>/retry")
@auth.permission_required("vendor_application.manage")
def retry_check(job_id: int):
    from ..integrations import outbox
    with db.transaction() as conn:
        ok = outbox.retry(conn, job_id)
        if ok:
            audit.record(conn, "vendor_application.check_retry", "outbox_job", job_id)
    flash("Queued again: the worker picks it up within a minute." if ok else "That check isn't waiting to be retried.",
          "ok" if ok else "error")
    return redirect(url_for("vendors.ai_report", days=request.form.get("days") or None) + "#queue")


# --- Recruiting settings (permission settings.manage) -----------------------------------------------------------

@bp.route("/vendor-applications/settings", methods=["GET", "POST"])
@auth.permission_required("settings.manage")
def recruiting_settings():
    """The intro video and the document checks' settings (app_settings), with their own checks."""
    keys = ("vendor_intro_video_url", "vendor_checks_min_confidence", "vendor_checks_auto_decline",
            "vendor_background_check_max_age_days", "vendor_form_embed_sites")
    now = {r["key"]: r["value"] for r in db.fetch_all("SELECT key, value FROM app_settings WHERE key = ANY(:k)",
                                                      k=list(keys))}
    errors: dict[str, str] = {}
    if request.method == "POST":
        new = dict(now)
        link = request.form.get("video_url", "").strip()
        if link and _video_from(link) is None:
            errors["video_url"] = "Use a YouTube or Vimeo link, or an https link to an .mp4 or .webm file."
        new["vendor_intro_video_url"] = link or None
        try:
            pct = float(request.form.get("min_confidence", "").strip().rstrip("%"))
            if not 50 <= pct <= 100:
                raise ValueError
            new["vendor_checks_min_confidence"] = round(pct / 100, 2)
        except ValueError:
            errors["min_confidence"] = "Use a number from 50 to 100."
        new["vendor_checks_auto_decline"] = request.form.get("auto_decline") == "yes"
        if request.form.get("embed_anywhere") == "yes":
            new["vendor_form_embed_sites"] = "*"
        else:
            sites, bad = parse_sites(request.form.get("embed_sites", ""))
            if bad or not sites or sites == ["*"]:
                errors["embed_sites"] = ("List websites like https://nationsbestcpr.com or https://*.example.com, "
                                         "separated by spaces." + (f" Not a website: {', '.join(bad)}." if bad else ""))
            else:
                new["vendor_form_embed_sites"] = " ".join(sites)
        age = request.form.get("max_age_days", "").strip()
        if age:
            if not age.isdigit() or not 1 <= int(age) <= 3650:
                errors["max_age_days"] = "Use a number of days (1 or more), or leave it empty for no limit."
            else:
                new["vendor_background_check_max_age_days"] = int(age)
        else:
            new["vendor_background_check_max_age_days"] = None
        if not errors:
            changed = {k: v for k, v in new.items() if v != now.get(k)}
            if changed:
                user = auth.current_user()
                with db.transaction() as conn:
                    for k, v in changed.items():
                        conn.execute(text("""
                            UPDATE app_settings SET value = CAST(:v AS jsonb), updated_by_user_id = :u, updated_at = now()
                             WHERE key = :k
                        """), {"v": json.dumps(v), "u": user.id, "k": k})
                        audit.record(conn, "setting.update", "app_setting", None,
                                     before={"key": k, "value": now.get(k)}, after={"key": k, "value": v})
                flash("Saved.", "ok")
            else:
                flash("No change to save.", "ok")
            return redirect(url_for("vendors.recruiting_settings"))
        now = new
    return render_template("vendors/settings.html", s=now, errors=errors, video=_video(), downloads=va.downloads(),
                           embed_url=url_for("vendors.apply", embed="1", _external=True),
                           built_in=url_for("static", filename=BUILT_IN_VIDEO), form=request.form), \
        (400 if errors else 200)


MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024


@bp.post("/vendor-applications/settings/downloads/<code>")
@auth.permission_required("settings.manage")
def download_edit(code: str):
    """A document applicants download: upload a PDF, give a link instead, or take it down."""
    row = db.fetch_one("SELECT code, label, link_url, file_name, sha256 FROM vendor_form_downloads WHERE code = :c",
                       c=code)
    if row is None:
        abort(404)
    action = request.form.get("action")
    back = redirect(url_for("vendors.recruiting_settings") + "#downloads")
    if action == "upload":
        f = request.files.get("file")
        data = f.read(MAX_DOWNLOAD_BYTES + 1) if f and f.filename else b""
        if not data:
            flash(f"Choose the {row['label']} PDF to upload.", "error")
            return back
        if len(data) > MAX_DOWNLOAD_BYTES or va.sniff(data) != "application/pdf":
            flash(f"Upload the {row['label']} as a PDF of 20 MB or less.", "error")
            return back
        new = {"link_url": None, "file_name": (f.filename or "document.pdf")[-200:], "content_type": "application/pdf",
               "size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "data": data}
    elif action == "link":
        link = request.form.get("link_url", "").strip()
        if not re.fullmatch(r"https://[^\s]{4,500}", link):
            flash("Use a full https:// link.", "error")
            return back
        new = {"link_url": link, "file_name": None, "content_type": None, "size_bytes": None, "sha256": None,
               "data": None}
    elif action == "clear":
        new = {"link_url": None, "file_name": None, "content_type": None, "size_bytes": None, "sha256": None,
               "data": None}
    else:
        abort(400)
    user = auth.current_user()
    with db.transaction() as conn:
        conn.execute(text("""
            UPDATE vendor_form_downloads SET link_url = :link_url, file_name = :file_name, content_type = :content_type,
                   size_bytes = :size_bytes, sha256 = :sha256, data = :data, updated_by_user_id = :u
             WHERE code = :c
        """), {**new, "u": user.id, "c": code})
        audit.record(conn, "vendor_form_download.update", "vendor_form_download", None,
                     before={"code": code, "link_url": row["link_url"], "file_name": row["file_name"],
                             "sha256": row["sha256"]},
                     after={"code": code, "link_url": new["link_url"], "file_name": new["file_name"],
                            "sha256": new["sha256"]})
    flash({"upload": f"{row['label']} uploaded. Applicants can download it now.",
           "link": f"{row['label']} now opens the link you gave.",
           "clear": f"{row['label']} taken down. Applicants see “Coming soon” until you add it again."}[action], "ok")
    return back


# --- The status list (admins) ----------------------------------------------------------------------------------

def _slug(label: str) -> str:
    return (re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_") or "status")[:40].rstrip("_")


@bp.route("/vendor-applications/statuses", methods=["GET", "POST"])
@auth.permission_required("vendor_application.statuses")
def status_list():
    user = auth.current_user()
    errors: dict[str, str] = {}
    form = {"label": "", "stage": "", "applicant_message": "", "staff_note": ""}
    if request.method == "POST":
        form = {k: request.form.get(k, "").strip() for k in form}
        if not form["label"]:
            errors["label"] = "Give the status a name."
        if form["stage"] not in STAGE_LABELS:
            errors["stage"] = "Choose the stage it belongs to."
        if not form["applicant_message"]:
            errors["applicant_message"] = "Write what the applicant reads at this status."
        if not errors:
            code = _slug(form["label"])
            if not re.match(r"^[a-z]", code):
                code = "s_" + code
            try:
                with db.transaction() as conn:
                    if conn.execute(text("SELECT 1 FROM vendor_application_statuses WHERE code = :c"),
                                    {"c": code}).first():
                        code = f"{code[:34]}_{secrets.token_hex(2)}"
                    conn.execute(text("""
                        INSERT INTO vendor_application_statuses (code, label, stage, applicant_message, staff_note,
                                                                 created_by_user_id)
                        VALUES (:c, :l, :s, :m, :n, :u)
                    """), {"c": code, "l": form["label"][:60], "s": form["stage"],
                           "m": form["applicant_message"][:1000], "n": form["staff_note"][:1000] or None,
                           "u": user.id})
                    audit.record(conn, "vendor_application.status_added", "vendor_application_status", None,
                                 after={"code": code, "label": form["label"], "stage": form["stage"]})
            except IntegrityError:
                errors["label"] = "There's already a status with that name."
            else:
                flash(f"Added the status {form['label']}.", "ok")
                return redirect(url_for("vendors.status_list"))
    in_use = {r["status"]: r["n"] for r in db.fetch_all(
        "SELECT status, count(*) AS n FROM vendor_applications GROUP BY status")}
    return render_template("vendors/statuses.html", rows=statuses(), stages=STAGES, stage_labels=STAGE_LABELS,
                           in_use=in_use, errors=errors, form=form), (400 if errors else 200)


@bp.post("/vendor-applications/statuses/<code>")
@auth.permission_required("vendor_application.statuses")
def status_edit(code: str):
    row = db.fetch_one("SELECT * FROM vendor_application_statuses WHERE code = :c", c=code)
    if row is None:
        abort(404)
    label = request.form.get("label", row["label"]).strip()[:60] if not row["built_in"] else row["label"]
    stage = request.form.get("stage", row["stage"]) if not row["built_in"] else row["stage"]
    message = request.form.get("applicant_message", "").strip()[:1000]
    note = request.form.get("staff_note", "").strip()[:1000] or None
    active = row["built_in"] or request.form.get("active") == "1"
    if not label or not message or stage not in STAGE_LABELS:
        flash("A status needs a name, a stage and a message for the applicant.", "error")
        return redirect(url_for("vendors.status_list"))
    try:
        with db.transaction() as conn:
            conn.execute(text("""
                UPDATE vendor_application_statuses
                   SET label = :l, stage = :s, applicant_message = :m, staff_note = :n, active = :act
                 WHERE code = :c
            """), {"l": label, "s": stage, "m": message, "n": note, "act": active, "c": code})
            audit.record(conn, "vendor_application.status_edited", "vendor_application_status", None,
                         before={k: row[k] for k in ("code", "label", "stage", "active")},
                         after={"code": code, "label": label, "stage": stage, "active": active})
    except IntegrityError:
        flash("There's already a status with that name.", "error")
    else:
        flash(f"Saved {label}.", "ok")
    return redirect(url_for("vendors.status_list"))


@bp.get("/vendor-applications/<int:app_id>/documents/<int:doc_id>")
@auth.permission_required("vendor_application.view")
def document(app_id: int, doc_id: int):
    """Open an uploaded file. Served sandboxed, never as HTML; opening one is logged (it holds personal data)."""
    d = db.fetch_one("""
        SELECT id, doc_type, file_name, content_type, data FROM vendor_application_documents
         WHERE id = :d AND vendor_application_id = :a
    """, d=doc_id, a=app_id)
    if d is None:
        abort(404)
    with db.transaction() as conn:
        audit.record(conn, "vendor_application.document_open", "vendor_application", app_id,
                     after={"document_id": doc_id, "doc_type": d["doc_type"]})
    return _file_response(d)

