"""The vendor instructor application, and the staff pages that read it.

Public (no account needed):
  GET  /become-a-vendor               the step-by-step application (?embed=1: no header or footer, for an iframe)
  POST /become-a-vendor               check and save it (app/vendor_applications.py)
  GET  /become-a-vendor/received      "We have your application", with its reference

These pages may be framed by the sites in VENDOR_FORM_FRAME_ANCESTORS (nationsbestcpr.com by default),
and the form carries a signed token instead of the session's (app/security.py), so it works inside a
cross-site frame where the browser sends no cookie.

Staff (permission vendor_application.view):
  GET  /vendor-applications                       the list, newest first, by status
  GET  /vendor-applications/<id>                  one application with its documents
  GET  /vendor-applications/<id>/documents/<doc>  open a document (?download=1 to save it)
"""

from __future__ import annotations

import re
from datetime import date
from urllib.parse import parse_qs, urlparse

from flask import (Blueprint, Response, abort, current_app, jsonify, redirect, render_template, request,
                   url_for)
from sqlalchemy import text

from .. import audit, auth, db
from .. import vendor_applications as va

bp = Blueprint("vendors", __name__)

DEFAULT_FRAME_ANCESTORS = "https://nationsbestcpr.com https://*.nationsbestcpr.com"


def _video() -> dict | None:
    """The intro video setting as {kind: youtube|vimeo|file, src}; None when not set."""
    url = db.fetch_value("SELECT value #>> '{}' FROM app_settings WHERE key = 'vendor_intro_video_url'")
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


def _embedded() -> bool:
    return request.args.get("embed") == "1" or request.form.get("embed") == "1"


@bp.after_request
def allow_framing(resp: Response) -> Response:
    """The public pages may sit in an iframe on NBC's own sites (and nowhere else)."""
    if request.endpoint in ("vendors.apply", "vendors.apply_submit", "vendors.received"):
        ancestors = current_app.config.get("VENDOR_FORM_FRAME_ANCESTORS") or DEFAULT_FRAME_ANCESTORS
        resp.headers["Content-Security-Policy"] = f"frame-ancestors 'self' {ancestors}"
    return resp


def _page(errors: dict | None = None, form: dict | None = None, status: int = 200):
    return render_template(
        "vendors/apply.html", errors=errors or {}, form=form or {}, embed=_embedded(), video=_video(),
        paths=va.PATHS, heard_from=va.HEARD_FROM, stages=va.STAGES, orgs=va.ORGS, courses=va.COURSES,
        cert_slots=va.CERT_SLOTS, goals=va.GOALS, support=va.SUPPORT, equipment=va.EQUIPMENT,
        doc_slots=va.DOC_SLOTS, states=va.US_STATES, contact=va.CONTACT, need_each=va.REQUIRED_EACH,
        today=date.today().isoformat()), status


@bp.get("/become-a-vendor")
def apply():
    return _page()


@bp.post("/become-a-vendor")
def apply_submit():
    """Check and save. The page's script posts with fetch and expects JSON; without script, a page comes back."""
    wants_json = request.headers.get("X-Requested-With") == "fetch"
    if request.form.get("website"):                     # the hidden field only bots fill in
        return jsonify({"ok": True, "redirect": url_for("vendors.received")}) if wants_json else \
            redirect(url_for("vendors.received"))
    checked = va.check(request.form, request.files, date.today())
    if not checked.ok:
        if wants_json:
            return jsonify({"ok": False, "errors": checked.errors}), 400
        form = {k: (request.form.getlist(k) if len(request.form.getlist(k)) > 1 else request.form.get(k))
                for k in request.form.keys() if k not in ("csrf_token",)}
        return _page(checked.errors, form, 400)
    saved = va.save(checked, request.remote_addr)
    current_app.logger.info("Vendor application %s received", saved["reference"])
    done = url_for("vendors.received", ref=saved["reference"], embed="1" if _embedded() else None)
    return jsonify({"ok": True, "redirect": done}) if wants_json else redirect(done)


@bp.get("/become-a-vendor/received")
def received():
    ref = request.args.get("ref", "")
    return render_template("vendors/received.html", ref=ref if re.fullmatch(r"VA-[A-Z0-9]{6}", ref) else None,
                           embed=_embedded(), contact=va.CONTACT)


# --- Staff -------------------------------------------------------------------------------------------------------

@bp.get("/vendor-applications")
@auth.permission_required("vendor_application.view")
def applications():
    status = request.args.get("status", "")
    q = request.args.get("q", "").strip()
    rows = db.fetch_all("""
        SELECT a.id, a.reference, a.status, a.path, a.first_name, a.last_name, a.email, a.city, a.state_code,
               a.instructor_stage, a.certifying_orgs, a.submitted_at,
               (SELECT count(*) FROM vendor_application_documents d WHERE d.vendor_application_id = a.id) AS docs
          FROM vendor_applications a
         WHERE (:status = '' OR a.status = :status)
           AND (:q = '' OR a.first_name || ' ' || a.last_name ILIKE '%' || :q || '%' OR a.email ILIKE '%' || :q || '%'
                OR a.reference ILIKE :q)
         ORDER BY a.submitted_at DESC
         LIMIT 200
    """, status=status, q=q)
    counts = {r["status"]: r["n"] for r in db.fetch_all(
        "SELECT status, count(*) AS n FROM vendor_applications GROUP BY status")}
    return render_template("vendors/applications.html", rows=rows, counts=counts, status=status, q=q,
                           labels=va.STATUS_LABELS, stages=dict(va.STAGES), paths={p: l for p, l, _ in va.PATHS},
                           embed_url=url_for("vendors.apply", embed="1", _external=True))


@bp.get("/vendor-applications/<int:app_id>")
@auth.permission_required("vendor_application.view")
def application(app_id: int):
    a = db.fetch_one("SELECT * FROM vendor_applications WHERE id = :id", id=app_id)
    if a is None:
        abort(404)
    docs = db.fetch_all("""
        SELECT id, doc_type, cert_key, stated_expires_on, file_name, content_type, size_bytes, check_status,
               check_reason, created_at
          FROM vendor_application_documents WHERE vendor_application_id = :id ORDER BY id
    """, id=app_id)
    return render_template("vendors/application.html", a=a, docs=docs, labels=va.STATUS_LABELS,
                           doc_labels=va.DOC_LABELS, cert_labels={k: l for k, _, l in va.CERT_SLOTS},
                           stages=dict(va.STAGES), paths={p: l for p, l, _ in va.PATHS}, equipment=va.EQUIPMENT,
                           need_each=va.REQUIRED_EACH)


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
    safe_name = re.sub(r'[^\w.\- ]', "_", d["file_name"]) or "document"
    disposition = "attachment" if request.args.get("download") == "1" else "inline"
    return Response(bytes(d["data"]), mimetype=d["content_type"], headers={
        "Content-Disposition": f'{disposition}; filename="{safe_name}"',
        "Content-Security-Policy": "sandbox; default-src 'none'; img-src 'self'; style-src 'unsafe-inline'",
        "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})

