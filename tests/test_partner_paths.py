"""Three ways to apply, the Associate Partner track and the documents applicants download (0018)."""

from __future__ import annotations

import io
import re
import uuid

import pytest
from sqlalchemy import text

from test_vendor_apply import PDF, answers, dbq, files, send  # noqa: F401  (dbq is a fixture)
from test_vendor_checks import GOOD, _follow_path, _sign_out, judge, reading


def associate_only(**overrides):
    """Associate Partner only: no address, drive, equipment, documents or goals."""
    data = answers(path="associate", **overrides)
    for k in ("address_line1", "will_drive_two_hours", "adult_manikins", "infant_manikins", "aed_trainers",
              "limb_trainers", "adult_bvms", "infant_bvms", "has_laptop_hdmi", "has_printer", "long_term_goal",
              "support_wanted", "background", "arc_2025_update", "aha_2025_update"):
        data.pop(k, None)
    return data


def _csrf(client, path):
    html = client.get(path).get_data(as_text=True)
    return re.findall(r'name="csrf_token" value="([^"]+)"', html)[-1]


@pytest.fixture()
def downloads_ready(app):
    """The Handbook and the agreement uploaded on Recruiting settings, for one test (then taken down again)."""
    from app import db
    with app.app_context():
        with db.transaction() as conn:
            for code in ("instructor_handbook", "responsibilities_agreement"):
                conn.execute(text("""
                    UPDATE vendor_form_downloads SET file_name = :n, content_type = 'application/pdf', size_bytes = :s,
                           sha256 = repeat('a', 64), data = :d WHERE code = :c
                """), {"n": f"{code}.pdf", "s": len(PDF), "d": PDF, "c": code})
    yield
    with app.app_context():
        with db.transaction() as conn:
            conn.execute(text("""
                UPDATE vendor_form_downloads SET file_name = NULL, content_type = NULL, size_bytes = NULL, sha256 = NULL,
                       data = NULL, link_url = CASE code WHEN 'w9' THEN 'https://www.irs.gov/pub/irs-pdf/fw9.pdf' END
            """))


# --- The form --------------------------------------------------------------------------------------------------

def test_step_one_explains_every_path_and_step_two_offers_all_three(client):
    html = client.get("/become-a-vendor").get_data(as_text=True)
    assert html.index("Ways to work with us") < html.index('data-step="2"')
    for value in ("vendor", "vendor_associate", "associate"):
        assert f'name="path" value="{value}"' in html
    assert 'data-step="8" data-paths="vendor_associate associate"' in html
    assert 'data-step="6" data-paths="vendor vendor_associate"' in html
    assert "SentryLink" not in html and "sentrylink" not in html        # any background check provider
    assert "W-9 form" in html and "Coming soon" not in html              # the Dec 2026 Handbook and agreement ship
    assert re.search(r'/become-a-vendor/downloads/instructor_handbook\?t=[\w.-]+', html)       # a signed link
    assert "welcome video is coming soon" in html and "Gaven" not in html


def test_associate_partner_only_needs_no_vendor_answers_or_documents(client, dbq):
    data = associate_only()
    r = send(client, data, {})
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert "/my/associate-application?sent=AP-" in body["redirect"]
    assert dbq.fetch_value("SELECT count(*) FROM vendor_applications WHERE email = :e", e=data["email"]) == 0
    a = dbq.fetch_one("SELECT * FROM associate_applications WHERE email = :e", e=data["email"])
    assert a["status"] == "applied" and a["vendor_application_id"] is None and a["business_name"] == "Hale CPR LLC"
    assert a["call_times"] == ["mornings"] and a["certifying_orgs"] == ["ARC", "AHA"] and a["user_account_id"]
    page = client.get(body["redirect"], follow_redirects=True).get_data(as_text=True)
    assert "Application sent" in page and "Call with the Associate Partner Coordinator" in page and a["reference"] in page
    assert "Gaven" not in page
    assert "Vendor application" in page and "Associate Partner application" in page     # both tabs
    vendor_tab = client.get("/my/vendor-application").get_data(as_text=True)
    assert "No vendor application on this account" in vendor_tab and "path=vendor" in vendor_tab


def test_associate_partner_answers_are_checked(client):
    r = send(client, associate_only(business_name="", call_times=[], yearly_students="lots"), {})
    errors = r.get_json()["errors"]
    assert {"business_name", "call_times", "yearly_students"} <= set(errors)
    assert "address_line1" not in errors and "doc_w9" not in errors and "adult_manikins" not in errors


def test_sent_from_another_website_associate_only_signs_in_once(client, dbq):
    r = send(client, associate_only(), {}, embed=True)
    body = r.get_json()
    received = client.get(body["redirect"]).get_data(as_text=True)
    assert "Associate Partner application" in received and "Associate Partner Coordinator" in received
    follow = _follow_path(body)
    _sign_out(client)
    first = client.get(follow)
    assert first.status_code == 302 and first.headers["Location"].endswith("/my/associate-application")
    _sign_out(client)
    assert client.get(follow).status_code == 404


def test_each_track_refuses_a_second_application_but_the_other_track_stays_open(client, dbq):
    data = answers(path="vendor")
    assert send(client, data, files()).status_code == 200
    _sign_out(client)
    check = lambda path: client.get(f"/become-a-vendor/email-check?email={data['email']}&path={path}").get_json()
    assert check("vendor")["exists"] and check("vendor_associate")["exists"] and not check("associate")["exists"]
    later = associate_only(email=data["email"], red_cross_login_email=data["email"])
    r = send(client, later, {})
    assert r.status_code == 200, r.get_json()
    _sign_out(client)
    again = send(client, associate_only(email=data["email"], red_cross_login_email=data["email"]), {})
    assert again.status_code == 400 and "Associate Partner application" in again.get_json()["errors"]["email"]
    assert dbq.fetch_value("SELECT count(*) FROM associate_applications WHERE email = :e", e=data["email"]) == 1


def test_a_vendor_applicant_applies_to_the_associate_program_from_their_account(client, dbq):
    data = answers(path="vendor")
    send(client, data, files())                                  # signs in
    page = client.get("/my/associate-application").get_data(as_text=True)
    assert "No Associate Partner application on this account" in page and "We use the details" in page
    token = _csrf(client, "/my/associate-application")
    bad = client.post("/my/associate-application", data={"csrf_token": token, "business_name": ""})
    assert bad.status_code == 400 and "Enter your business name" in bad.get_data(as_text=True)
    unsigned = {"csrf_token": token, "business_name": "Hale Safety Co", "business_status": "starting",
                "yearly_students": "under_100", "call_times": ["evenings"], "attest": "yes",
                "liability_insurance": "by_agreement", "red_cross_instructor": "yes", "growth_support": "operations"}
    refused = client.post("/my/associate-application", data=unsigned).get_data(as_text=True)
    assert "Associate Partner terms" in refused and "Type your full name to sign" in refused
    ok = client.post("/my/associate-application", data={**unsigned, "associate_terms_agree": "yes",
                                                         "signature_name": "morgan  hale"})
    assert ok.status_code == 302
    v = dbq.fetch_one("SELECT id FROM vendor_applications WHERE email = :e", e=data["email"])
    a = dbq.fetch_one("SELECT * FROM associate_applications WHERE email = :e", e=data["email"])
    assert a["vendor_application_id"] == v["id"] and a["business_status"] == "starting" and a["phone"] == data["phone"]
    assert a["signature_name"] == "morgan hale" and a["terms_version"] and a["liability_insurance"] == "by_agreement"
    assert "Associate Partner Coordinator will call you" in client.get("/my/associate-application").get_data(as_text=True)


# --- Staff -----------------------------------------------------------------------------------------------------

def test_staff_move_an_associate_application_with_a_note_and_the_applicant_sees_it(client, dbq, sign_in):
    data = answers()                                             # Vendor + Associate Partner
    send(client, data, files())
    a = dbq.fetch_one("SELECT id, reference, vendor_application_id FROM associate_applications WHERE email = :e",
                      e=data["email"])
    sign_in("admin@example.test")
    listing = client.get("/associate-applications").get_data(as_text=True)
    assert a["reference"] in listing and "Hale CPR LLC" in listing
    path = f"/associate-applications/{a['id']}"
    detail = client.get(path).get_data(as_text=True)
    assert "Mornings" in detail and "Business and certifications" in detail
    no_note = client.post(f"{path}/status", data={"status": "call_booked", "note": "", "csrf_token": _csrf(client, path)})
    assert no_note.status_code == 302
    assert dbq.fetch_value("SELECT status FROM associate_applications WHERE id = :a", a=a["id"]) == "applied"
    client.post(f"{path}/status", data={"status": "forwarded", "note": "Requirements done; sent to ARC.",
                                        "message": "Expect an email from the Red Cross this week.",
                                        "csrf_token": _csrf(client, path)})
    assert dbq.fetch_value("SELECT status FROM associate_applications WHERE id = :a", a=a["id"]) == "forwarded"
    assert dbq.fetch_value("""SELECT count(*) FROM audit_log WHERE action = 'associate_application.status'
                               AND entity_id = :a""", a=a["id"]) == 1
    vendor_page = client.get(f"/vendor-applications/{a['vendor_application_id']}").get_data(as_text=True)
    assert a["reference"] in vendor_page and "Forwarded to the Red Cross" in vendor_page
    sign_in(data["email"], "a-long-test-password")
    mine = client.get("/my/associate-application").get_data(as_text=True)
    assert "Expect an email from the Red Cross this week." in mine and "Red Cross agreement" in mine


def test_people_without_the_permission_cant_see_associate_applications(client, sign_in):
    sign_in("instructor@example.test")
    assert client.get("/associate-applications").status_code in (302, 403, 404)


# --- The documents applicants download ---------------------------------------------------------------------------

def test_the_w9_is_the_irs_link_and_the_handbook_needs_a_signed_link(client):
    r = client.get("/become-a-vendor/downloads/w9")
    assert r.status_code == 302 and r.headers["Location"] == "https://www.irs.gov/pub/irs-pdf/fw9.pdf"
    assert client.get("/become-a-vendor/downloads/instructor_handbook").status_code == 403    # confidential
    assert client.get("/become-a-vendor/downloads/instructor_handbook?t=made-up").status_code == 403
    html = client.get("/become-a-vendor").get_data(as_text=True)
    link = re.search(r'(/become-a-vendor/downloads/instructor_handbook\?t=[\w.-]+)', html).group(1)
    r = client.get(link)
    assert r.status_code == 200 and r.data.startswith(b"%PDF") and len(r.data) > 100000      # the Dec 2026 Handbook
    assert "inline" in r.headers["Content-Disposition"] and "no-store" in r.headers["Cache-Control"]
    pra = re.search(r'(/become-a-vendor/downloads/responsibilities_agreement\?t=[\w.-]+)', html).group(1)
    assert client.get(pra).data.startswith(b"%PDF")
    assert client.get("/become-a-vendor/downloads/anything").status_code == 404


def test_admins_upload_the_handbook_and_agreement(client, dbq, sign_in, app):
    sign_in("admin@example.test")
    path = "/vendor-applications/settings"
    assert "Documents applicants download" in client.get(path).get_data(as_text=True)
    try:
        not_pdf = client.post(f"{path}/downloads/instructor_handbook", content_type="multipart/form-data",
                              data={"action": "upload", "csrf_token": _csrf(client, path),
                                    "file": (io.BytesIO(b"hello"), "handbook.txt")})
        assert not_pdf.status_code == 302
        assert dbq.fetch_value("SELECT data FROM vendor_form_downloads WHERE code = 'instructor_handbook'") is None
        client.post(f"{path}/downloads/instructor_handbook", content_type="multipart/form-data",
                    data={"action": "upload", "csrf_token": _csrf(client, path),
                          "file": (io.BytesIO(PDF), "NBC Handbook Dec 2026.pdf")})
        r = client.get("/become-a-vendor/downloads/instructor_handbook")      # staff can open it signed in
        assert r.status_code == 200 and r.data == PDF
        assert dbq.fetch_value("""SELECT count(*) FROM audit_log WHERE action = 'vendor_form_download.update'""") >= 1
        client.post(f"{path}/downloads/instructor_handbook",
                    data={"action": "clear", "csrf_token": _csrf(client, path)})
        back = client.get("/become-a-vendor/downloads/instructor_handbook")
        assert back.status_code == 200 and back.data != PDF                   # the version that ships with the app
    finally:
        with app.app_context():
            from app import db
            with db.transaction() as conn:
                conn.execute(text("""UPDATE vendor_form_downloads SET file_name = NULL, content_type = NULL,
                                     size_bytes = NULL, sha256 = NULL, data = NULL WHERE code = 'instructor_handbook'"""))


def test_the_handbook_is_read_and_the_agreement_signed_on_the_form(client, dbq):
    html = client.get("/become-a-vendor").get_data(as_text=True)
    assert 'name="doc_responsibilities_agreement"' not in html and 'name="handbook_read"' in html
    assert 'name="responsibilities_agree"' in html and 'name="signature_name"' in html
    missing = send(client, answers(handbook_read=None, responsibilities_agree=None, signature_name="Someone Else"),
                   files()).get_json()["errors"]
    assert {"handbook_read", "responsibilities_agree", "signature_name"} <= set(missing)
    assert "Morgan Hale" in missing["signature_name"]
    data = answers()
    r = send(client, data, files())
    assert r.status_code == 200, r.get_json()
    a = dbq.fetch_one("SELECT handbook_read_at, responsibilities_signed_at FROM vendor_applications WHERE email = :e",
                      e=data["email"])
    assert a["handbook_read_at"] and a["responsibilities_signed_at"]


def test_an_earlier_applicant_does_them_on_their_tab(client, dbq, app):
    data = answers()
    send(client, data, files())
    from app import db
    with app.app_context():
        with db.transaction() as conn:       # as if sent before the Handbook and agreement were on the form
            conn.execute(text("UPDATE vendor_applications SET handbook_read_at = NULL, responsibilities_signed_at = NULL "
                              "WHERE email = :e"), {"e": data["email"]})
    page = client.get("/my/vendor-application").get_data(as_text=True)
    assert "Still to do before you're verified" in page and "Read the Instructor Handbook below" in page
    assert 'action="/my/vendor-application/agreement/sign"' in page
    token = _csrf(client, "/my/vendor-application")
    client.post("/my/vendor-application/handbook", data={"csrf_token": token, "handbook_read": "yes"})
    wrong = client.post("/my/vendor-application/agreement/sign",
                        data={"csrf_token": token, "responsibilities_agree": "yes", "signature_name": "Pat Lee"})
    assert wrong.status_code == 302
    assert dbq.fetch_value("SELECT responsibilities_signed_at FROM vendor_applications WHERE email = :e",
                           e=data["email"]) is None
    client.post("/my/vendor-application/agreement/sign",
                data={"csrf_token": token, "responsibilities_agree": "yes", "signature_name": "Morgan Hale"})
    a = dbq.fetch_one("SELECT handbook_read_at, responsibilities_signed_at, terms_version FROM vendor_applications "
                      "WHERE email = :e", e=data["email"])
    assert a["handbook_read_at"] and a["responsibilities_signed_at"] and "pra:" in a["terms_version"]
    page = client.get("/my/vendor-application").get_data(as_text=True)
    assert "Read the Instructor Handbook below" not in page and "/agreement/sign" not in page


def test_the_signed_agreement_check():
    ok = judge("responsibilities_agreement", reading(is_nbc_agreement=True, signed=True))
    assert ok.status == "passed"
    unsigned = judge("responsibilities_agreement", reading(is_nbc_agreement=True, signed=False))
    assert unsigned.status == "failed" and "isn't signed" in unsigned.reason
    other = judge("responsibilities_agreement", reading(is_nbc_agreement=False, signed=True))
    assert other.status == "failed"


def test_the_journey_has_no_separate_signing_step():
    from app.blueprints import vendors
    assert [t for t, _ in vendors.JOURNEY] == ["Application sent", "Document checks", "Verified", "Onboarding call",
                                              "Active"]


def test_the_test_applicant_replaces_both_applications(client, dbq):
    demo = "jordan.ellis.demo@example.com"
    for pw in ("TestDemo2026!", "AnotherDemo-2026"):
        _sign_out(client)
        data = answers(email=demo, red_cross_login_email=demo, first_name="Jordan", last_name="Ellis",
                       password=pw, password_confirm=pw, demo="1")
        assert send(client, data, files()).status_code == 200
    assert dbq.fetch_value("SELECT count(*) FROM vendor_applications WHERE email = :e", e=demo) == 1
    assert dbq.fetch_value("SELECT count(*) FROM associate_applications WHERE email = :e", e=demo) == 1


def test_one_test_applicant_per_path_each_with_their_own_documents():
    """The Fill with test data buttons use a different fictional person for each path, and every file they attach
    is on the test site."""
    import re as _re
    from pathlib import Path
    from app import vendor_applications as va
    root = Path(__file__).resolve().parent.parent
    js = (root / "app/static/vendor-apply.js").read_text()
    emails = _re.findall(r'email: "([a-z.]+demo@example\.com)"', js)
    assert sorted(emails) == sorted(va.TEST_APPLICANTS.values()) and len(set(emails)) == 3
    assert all(va.is_demo_email(e) for e in emails)
    for name in set(_re.findall(r'"((?:RC_)?\d\d_Step\d_[\w.-]+\.(?:pdf|jpg))"', js)):
        assert (root / "app/demo_files/vendor" / name).is_file(), name
    assert "Renee" in js and "Marcus" in js and "Jordan" in js


def test_sending_a_test_applicant_again_also_clears_their_older_numbered_leftovers(client, app, dbq):
    old = "jordan.ellis.demo1600@example.com"
    _sign_out(client)
    send(client, answers(email=old, red_cross_login_email=old, first_name="Jordan", last_name="Ellis"), files())
    assert dbq.fetch_value("SELECT count(*) FROM vendor_applications WHERE email = :e", e=old) == 1
    renee = "renee.carter.demo@example.com"
    _sign_out(client)
    send(client, answers(email=renee, red_cross_login_email=renee, first_name="Renee", last_name="Carter",
                         demo="1"), files())
    assert dbq.fetch_value("SELECT count(*) FROM vendor_applications WHERE email = :e", e=old) == 1   # not hers
    demo = "jordan.ellis.demo@example.com"
    _sign_out(client)
    send(client, answers(email=demo, red_cross_login_email=demo, first_name="Jordan", last_name="Ellis",
                         demo="1"), files())
    assert dbq.fetch_value("SELECT count(*) FROM vendor_applications WHERE email = :e", e=old) == 0
    assert dbq.fetch_value("SELECT count(*) FROM vendor_applications WHERE email IN (:a, :b)", a=demo, b=renee) == 2


def test_the_test_site_start_removes_leftover_test_applications_only(client, app, dbq):
    from app import vendor_applications as va
    old, keep = "marcus.webb.demo77@example.com", "marcus.webb.demo@example.com"
    for email in (old, keep):
        _sign_out(client)
        send(client, answers(email=email, red_cross_login_email=email, first_name="Marcus", last_name="Webb",
                             path="associate"), files())
    with app.app_context():
        gone = va.remove_test_leftovers()
    assert len(gone) == 1 and gone[0].startswith("AP-")
    assert dbq.fetch_value("SELECT count(*) FROM associate_applications WHERE email = :e", e=old) == 0
    assert dbq.fetch_value("SELECT count(*) FROM associate_applications WHERE email = :e", e=keep) == 1
    app.config["APP_ENV"], env = "production", app.config["APP_ENV"]
    try:
        with app.app_context():
            assert va.remove_test_leftovers() == []
    finally:
        app.config["APP_ENV"] = env
