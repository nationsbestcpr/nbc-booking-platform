"""The vendor instructor application (/become-a-vendor) and the staff pages that read it."""

from __future__ import annotations

import io
import re
import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import text

from app import db

PDF = b"%PDF-1.4\n% test\n"
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
FUTURE = (date.today() + timedelta(days=400)).isoformat()
PAST = (date.today() - timedelta(days=3)).isoformat()


class _DB:
    """Read the database between requests, each read in its own app context (so `g` never outlives a request)."""
    def __init__(self, app):
        self.app = app

    def __getattr__(self, name):
        fn = getattr(db, name)

        def call(*args, **kwargs):
            with self.app.app_context():
                return fn(*args, **kwargs)
        return call


@pytest.fixture()
def dbq(app):
    return _DB(app)


def token(client, path="/become-a-vendor"):
    """The application form's own token (a signed-in page also has the sign-out form's)."""
    html = client.get(path).get_data(as_text=True)
    html = html[html.index('id="vendor-form"'):]
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def answers(**overrides):
    email = f"vendor-{uuid.uuid4().hex[:8]}@example.test"
    data = {
        "path": "vendor_associate", "first_name": "Morgan", "last_name": "Hale", "email": email,
        "phone": "(804) 555-0142", "heard_from": "Referral", "referred_by": "Jamie Ortiz",
        "address_line1": "12 Grove Ave", "city": "Richmond", "state_code": "VA", "postal_code": "23220",
        "will_drive_two_hours": "yes", "instructor_stage": "part_time_years",
        "red_cross_login_email": email, "documents_consent": "yes",
        # The certificates as read at upload and confirmed: one file holding two Red Cross certificates
        "cert_1_title": ["First Aid/CPR/AED Instructor r.25", "Basic Life Support Instructor r.25"],
        "cert_1_org": ["ARC", "ARC"], "cert_1_level": ["instructor", "instructor"],
        "cert_1_expires": [FUTURE, FUTURE], "cert_1_discipline": ["fa_cpr_aed", "bls"],
        "cert_1_name": ["Morgan Hale", "Morgan  Hale "], "cert_1_issued": ["2025-01-10", ""],
        "cert_1_version": ["r.25", "r.25"], "cert_1_number": ["GRW7AB12", ""],
        "handbook_read": "yes",
        # Associate Partner only asks the organizations and courses instead (no uploads on that path)
        "certifying_orgs": ["ARC", "AHA"], "courses": ["FA/CPR/AED", "BLS"],
        "adult_manikins": "4", "infant_manikins": "4", "aed_trainers": "5", "limb_trainers": "4",
        "adult_bvms": "", "infant_bvms": "2", "has_laptop_hdmi": "yes", "has_printer": "no",
        "long_term_goal": "Subcontracting: teaching for other CPR businesses",
        "support_wanted": ["Just send me teaching opportunities"],
        "background": "I have taught Red Cross classes at my fire station for six years.",
        "attest": "yes", "video_watched": "1", "source_page": "https://nationsbestcpr.com/become-a-vendor",
        "password": "a-long-test-password", "password_confirm": "a-long-test-password",
        # The Associate Partner questions (the path is Vendor + Associate Partner)
        "business_name": "Hale CPR LLC", "business_status": "running", "yearly_students": "100_499",
        "call_times": ["mornings"], "liability_insurance": "yes", "red_cross_instructor": "yes",
        "growth_support": "marketing", "certs_last_year": "120",
        # Step 10: the agreements and the signature
        "responsibilities_agree": "yes", "associate_terms_agree": "yes", "signature_name": "Morgan Hale",
    }
    data.update(overrides)
    if "signature_name" not in overrides:              # signs with the name in step 3
        data["signature_name"] = f"{data.get('first_name') or ''} {data.get('last_name') or ''}".strip()
    return data


def files(**overrides):
    f = {
        "cert_1": (PDF, "certificates.pdf"),
        "doc_resume": (PDF, "resume.pdf"), "doc_drivers_license": (JPEG, "license.jpg"),
        "doc_background_check": (PDF, "background.pdf"), "doc_w9": (PDF, "w9.pdf"),
        "doc_equipment_photo": (PNG, "equipment.png"),
    }
    f.update(overrides)
    return {k: (io.BytesIO(v[0]), v[1]) for k, v in f.items() if v is not None}


def send(client, data, upload, fetch=True, embed=False):
    path = "/become-a-vendor" + ("?embed=1" if embed else "")
    body = {k: v for k, v in {**data, **upload, "csrf_token": token(client, path)}.items() if v is not None}
    if embed:
        body["embed"] = "1"
    headers = {"X-Requested-With": "fetch"} if fetch else {}
    return client.post("/become-a-vendor", data=body, content_type="multipart/form-data", headers=headers)


def test_the_form_shows_every_step_and_may_be_framed_by_nbc(client):
    r = client.get("/become-a-vendor")
    html = r.get_data(as_text=True)
    assert r.status_code == 200
    for step in ("Your path", "About you", "Your location", "Your certifications", "Your equipment",
                 "Your documents", "Associate Partner", "Your goals", "Review and send", "Ways to work with us",
                 "Associate Partner only"):
        assert step in html
    assert r.headers["Content-Security-Policy"] == "frame-ancestors *"          # any website, by default
    embedded = client.get("/become-a-vendor?embed=1").get_data(as_text=True)
    assert 'class="topbar"' in html and 'class="topbar"' not in embedded
    assert 'name="embed" value="1"' in embedded


def test_a_complete_application_is_saved_with_each_upload_in_its_slot(client, dbq):
    data = answers()
    r = send(client, data, files())
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["ok"] and "/my/vendor-application?sent=VA-" in body["redirect"]
    a = dbq.fetch_one("SELECT * FROM vendor_applications WHERE email = :e", e=data["email"])
    account = dbq.fetch_one("SELECT id, signup_intent FROM user_accounts WHERE email = :e", e=data["email"])
    assert a["user_account_id"] == account["id"] and account["signup_intent"] == "instructor"
    page = client.get(body["redirect"], follow_redirects=True).get_data(as_text=True)
    assert "Your account is set up" in page and a["reference"] in page and "Applied" in page
    assert a["status"] == "applied" and a["path"] == "vendor_associate"
    partner = dbq.fetch_one("SELECT * FROM associate_applications WHERE email = :e", e=data["email"])
    assert partner["vendor_application_id"] == a["id"] and partner["user_account_id"] == account["id"]
    assert partner["status"] == "applied" and partner["business_name"] == "Hale CPR LLC"
    assert a["certifying_orgs"] == ["ARC"] and a["will_drive_two_hours"] is True
    assert a["courses"] == ["First Aid/CPR/AED Instructor r.25", "Basic Life Support Instructor r.25"]
    assert a["adult_bvms"] is None and a["infant_bvms"] == 2 and a["video_watched_at"] is not None
    docs = dbq.fetch_all("""SELECT doc_type, cert_key, stated_expires_on, stated_details, content_type, check_status
                             FROM vendor_application_documents WHERE vendor_application_id = :a ORDER BY id""", a=a["id"])
    kinds = sorted((d["doc_type"], d["cert_key"]) for d in docs)
    assert kinds == sorted([("instructor_cert", None), ("resume", None), ("drivers_license", None),
                            ("background_check", None), ("w9", None), ("equipment_photo", None)])
    assert all(d["check_status"] == "received" for d in docs)
    first = next(d for d in docs if d["doc_type"] == "instructor_cert")
    assert [c["title"] for c in first["stated_details"]] == ["First Aid/CPR/AED Instructor r.25",
                                                             "Basic Life Support Instructor r.25"]
    assert first["stated_details"][0]["organization"] == "ARC" and first["content_type"] == "application/pdf"
    assert first["stated_expires_on"].isoformat() == FUTURE
    one, two = first["stated_details"]                      # 12/15: name, issue date, version and ID kept too
    assert (one["name"], one["issued"], one["version"], one["number"]) == ("Morgan Hale", "2025-01-10", "r.25", "GRW7AB12")
    assert (two["name"], two["issued"], two["number"]) == ("Morgan Hale", "", "")
    assert a["signature_name"] == "Morgan Hale" and a["signed_at"] and a["responsibilities_signed_at"]
    assert a["documents_consent_at"] and a["handbook_read_at"] and a["terms_version"].startswith("pra:")
    assert partner["signature_name"] == "Morgan Hale" and partner["red_cross_instructor"] == "yes"
    assert partner["certs_last_year"] == 120 and partner["growth_support"] == "marketing"


def test_missing_answers_and_documents_come_back_by_field_and_nothing_is_saved(client, dbq):
    data = answers(first_name="", will_drive_two_hours=None, attest=None, referred_by="")
    data = {k: v for k, v in data.items() if v is not None}
    r = send(client, data, files(doc_w9=None, doc_equipment_photo=None))
    assert r.status_code == 400
    errors = r.get_json()["errors"]
    for field in ("first_name", "will_drive_two_hours", "attest", "referred_by", "doc_w9", "doc_equipment_photo"):
        assert field in errors
    assert dbq.fetch_value("SELECT count(*) FROM vendor_applications WHERE email = :e", e=data["email"]) == 0


def test_only_pdfs_and_photos_are_accepted_and_the_equipment_slot_takes_photos_only(client):
    r = send(client, answers(), files(doc_resume=(b"PK\x03\x04 a word file", "resume.docx"),
                                      doc_equipment_photo=(PDF, "equipment.pdf")))
    errors = r.get_json()["errors"]
    assert r.status_code == 400
    assert "isn't a PDF or a photo" in errors["doc_resume"]
    assert "isn't a photo" in errors["doc_equipment_photo"]


def test_certificates_need_a_current_expiration_date_and_red_cross_needs_its_login(client):
    r = send(client, answers(cert_1_expires=[PAST, PAST], red_cross_login_email=""), files())
    errors = r.get_json()["errors"]
    assert "current instructor certificate" in errors["cert_1"]
    r = send(client, answers(red_cross_login_email=""), files())
    assert "red_cross_login_email" in r.get_json()["errors"]
    r = send(client, answers(cert_1_title=["", "BLS Instructor"]), files())
    assert "name of each certificate" in r.get_json()["errors"]["cert_1"]
    r = send(client, answers(), files(cert_1=None))
    assert "Attach this certificate" in r.get_json()["errors"]["cert_1"]


def test_without_a_red_cross_instructor_certificate_the_form_points_to_the_bridge(client):
    """Recruiting meeting, 12/11: no Red Cross instructor certificate, no vendor application until the bridge."""
    only_aha = dict(cert_1_title="BLS Instructor", cert_1_org="AHA", cert_1_level="instructor", cert_1_expires=FUTURE,
                    cert_1_discipline="bls", red_cross_login_email="")
    r = send(client, answers(**only_aha), files())
    message = r.get_json()["errors"]["cert_1"]
    assert "Red Cross Instructor Bridge" in message and "redcross.org" in message and "Associate Partner only" in message
    provider = dict(only_aha, cert_1_org="ARC", cert_1_level="provider")
    assert "current instructor certificate" in send(client, answers(**provider), files()).get_json()["errors"]["cert_1"]
    trainer = dict(only_aha, cert_1_org="ARC", cert_1_level="instructor_trainer", red_cross_login_email="rc@example.test")
    assert send(client, answers(**trainer), files()).status_code == 200


def test_the_form_asks_for_no_certificate_slots_and_no_2025_update(client):
    html = client.get("/become-a-vendor").get_data(as_text=True)
    assert "2025 update" not in html and "cert_arc_fa_cpr_aed" not in html
    assert html.count('data-cert-spot="') == 6 and 'name="documents_consent"' in html
    assert "Red Cross Instructor Bridge" in html and "Gaven" not in html


def test_someone_not_yet_certified_can_still_apply(client, dbq):
    data = answers(instructor_stage="not_certified", red_cross_login_email="", path="vendor",
                   cert_1_title=None, cert_1_org=None, cert_1_level=None, cert_1_expires=None, cert_1_discipline=None)
    r = send(client, data, files(cert_1=None))
    assert r.status_code == 200, r.get_json()
    a = dbq.fetch_one("SELECT instructor_stage, certifying_orgs, red_cross_login_email FROM vendor_applications "
                     "WHERE email = :e", e=data["email"])
    assert a == {"instructor_stage": "not_certified", "certifying_orgs": [], "red_cross_login_email": None}


def test_without_script_the_form_posts_and_comes_back_with_errors_or_goes_to_received(client):
    bad = send(client, answers(email="not-an-email"), files(), fetch=False)
    assert bad.status_code == 400 and "Enter an email address" in bad.get_data(as_text=True)
    good = send(client, answers(), files(), fetch=False, embed=True)
    assert good.status_code == 302 and "embed=1" in good.headers["Location"]


def test_the_embedded_form_needs_no_session_cookie_but_a_valid_token(app):
    first, second = app.test_client(), app.test_client()
    t = token(first)
    body = {**answers(), **files(), "csrf_token": t}
    r = second.post("/become-a-vendor", data=body, content_type="multipart/form-data",
                    headers={"X-Requested-With": "fetch"})
    assert r.status_code == 200, r.get_json()
    forged = {**answers(), **files(), "csrf_token": "not-a-token"}
    assert second.post("/become-a-vendor", data=forged, content_type="multipart/form-data").status_code == 400


def test_a_bot_filling_the_hidden_field_is_thanked_but_nothing_is_saved(client, dbq):
    data = answers(website="http://spam.example")
    r = send(client, data, files())
    assert r.status_code == 200 and r.get_json()["ok"]
    assert dbq.fetch_value("SELECT count(*) FROM vendor_applications WHERE email = :e", e=data["email"]) == 0


def test_staff_with_the_permission_see_applications_and_open_documents(client, sign_in, dbq):
    data = answers()
    send(client, data, files())
    app_id = dbq.fetch_value("SELECT id FROM vendor_applications WHERE email = :e", e=data["email"])
    doc_id = dbq.fetch_value("SELECT id FROM vendor_application_documents WHERE vendor_application_id = :a "
                            "AND doc_type = 'resume'", a=app_id)

    sign_in("riley.brooks@example.test")                # a regular user
    assert client.get("/vendor-applications").status_code == 403

    sign_in("admin@example.test")
    listing = client.get("/vendor-applications").get_data(as_text=True)
    assert data["email"] in listing and "Vendor applications" in listing
    detail = client.get(f"/vendor-applications/{app_id}").get_data(as_text=True)
    assert "Morgan" in detail and "Jamie Ortiz" in detail
    f = client.get(f"/vendor-applications/{app_id}/documents/{doc_id}")
    assert f.status_code == 200 and f.data == PDF and f.mimetype == "application/pdf"
    assert "sandbox" in f.headers["Content-Security-Policy"] and f.headers["X-Content-Type-Options"] == "nosniff"
    assert dbq.fetch_value("SELECT count(*) FROM audit_log WHERE action = 'vendor_application.document_open' "
                          "AND entity_id = :a", a=app_id) == 1
    assert client.get(f"/vendor-applications/{app_id}/documents/{doc_id + 99999}").status_code == 404


def test_the_intro_video_setting_becomes_an_embedded_player(app, client):
    with app.app_context(), db.engine().begin() as conn:
        conn.execute(text("UPDATE app_settings SET value = to_jsonb(CAST(:v AS text)) "
                          "WHERE key = 'vendor_intro_video_url'"), {"v": "https://youtu.be/dQw4w9WgXcQ"})
    try:
        html = client.get("/become-a-vendor").get_data(as_text=True)
        assert 'data-video="youtube"' in html and 'data-video-id="dQw4w9WgXcQ"' in html
        assert "Watch it to the end to continue" in html
    finally:
        with app.app_context(), db.engine().begin() as conn:
            conn.execute(text("UPDATE app_settings SET value = 'null' WHERE key = 'vendor_intro_video_url'"))


def test_without_a_link_the_form_shows_a_placeholder_and_needs_no_watching(client):
    """Recruiting, 12/14: hold the video; a placeholder until the one Recruiting sent is in."""
    html = client.get("/become-a-vendor").get_data(as_text=True)
    assert "welcome video is coming soon" in html and "nbc-vendor-intro.mp4" not in html and "<video" not in html


def test_admins_set_the_video_and_the_check_settings(client, dbq, sign_in):
    sign_in("marcus.hale@example.test")
    assert client.get("/vendor-applications/settings").status_code == 403
    sign_in("admin@example.test")
    path = "/vendor-applications/settings"
    page = client.get(path).get_data(as_text=True)
    assert "video coming soon" in page
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    bad = client.post(path, data={"video_url": "https://example.com/video.avi", "min_confidence": "80",
                                  "auto_decline": "no", "max_age_days": "", "embed_anywhere": "yes", "csrf_token": csrf})
    assert bad.status_code == 400 and "YouTube or Vimeo" in bad.get_data(as_text=True)
    ok = client.post(path, data={"video_url": "https://vimeo.com/123456789", "min_confidence": "90",
                                 "auto_decline": "no", "max_age_days": "180", "embed_anywhere": "yes", "csrf_token": csrf})
    assert ok.status_code == 302
    values = {r["key"]: r["value"] for r in dbq.fetch_all("SELECT key, value FROM app_settings WHERE key LIKE 'vendor_%'")}
    assert values["vendor_intro_video_url"] == "https://vimeo.com/123456789"
    assert values["vendor_checks_min_confidence"] == 0.9 and values["vendor_background_check_max_age_days"] == 180
    assert 'data-video="vimeo"' in client.get("/become-a-vendor").get_data(as_text=True)
    client.post(path, data={"video_url": "", "min_confidence": "80", "auto_decline": "no", "max_age_days": "",
                            "embed_anywhere": "yes", "csrf_token": csrf})
    values = {r["key"]: r["value"] for r in dbq.fetch_all("SELECT key, value FROM app_settings WHERE key LIKE 'vendor_%'")}
    assert values["vendor_intro_video_url"] is None and values["vendor_background_check_max_age_days"] is None
    assert values["vendor_checks_min_confidence"] == 0.8


def test_test_site_has_fill_buttons_and_test_files(client):
    html = client.get("/become-a-vendor").get_data(as_text=True)
    assert html.count("data-demo-fill=") == 10 and 'data-demo-files="/become-a-vendor/demo-files/"' in html
    r = client.get("/become-a-vendor/demo-files/09_Step7_W-9.pdf")
    assert r.status_code == 200 and r.data.startswith(b"%PDF")
    assert client.get("/become-a-vendor/demo-files/..%2Fvendor_applications.py").status_code == 404


def test_the_live_site_has_no_fill_buttons(app, client):
    app.config["APP_ENV"] = "production"
    try:
        html = client.get("/become-a-vendor").get_data(as_text=True)
        assert "data-demo-fill" not in html and "data-demo-files" not in html
        assert client.get("/become-a-vendor/demo-files/09_Step7_W-9.pdf").status_code == 404
    finally:
        app.config["APP_ENV"] = "local"


def test_every_chosen_file_has_a_preview_beside_remove(client):
    """12/15: each file in an upload box (test files from "Fill with test data" too) can be previewed before sending."""
    js = client.get("/static/vendor-apply.js").get_data(as_text=True)
    assert 'look.textContent = "Preview"' in js and "previewFile(f, look)" in js
    assert js.index("li.appendChild(look)") < js.index("li.appendChild(rm)")          # Preview, then Remove
    assert "URL.createObjectURL(file)" in js and "URL.revokeObjectURL(viewerUrl)" in js  # shown from the device only



def test_a_certificate_issue_date_must_be_a_real_past_date(client, dbq):
    r = send(client, answers(cert_1_issued=["2099-01-01", ""]), files())
    assert r.status_code == 400 and "issue date" in r.get_data(as_text=True)


def test_every_certificate_row_has_name_issued_version_and_id_and_the_review_lists_them(client):
    page = client.get("/become-a-vendor").get_data(as_text=True)
    row = page.split('<template id="cert-row">', 1)[1].split("</template>", 1)[0]
    for k, label in (("name", "Name on certificate"), ("issued", "Issued"), ("version", "Version"),
                     ("number", "Certificate ID")):
        assert f'data-k="{k}"' in row and label in row
    js = client.get("/static/vendor-apply.js").get_data(as_text=True)
    assert 'set("name", c.person_name)' in js and 'set("number", c.certificate_number)' in js
    assert '"Certificate " + (i + 1)' in js and ".cert-row\")" not in js and 'closest(".cert-row")' not in js
