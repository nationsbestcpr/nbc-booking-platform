"""Claude's document checks, the status list, staff decisions and the applicant's own page (0016).

Claude is never called for real: app.integrations.http.transport is replaced by FakeClaude, which answers each
document with a reading the test chooses (by what the document was uploaded as)."""

from __future__ import annotations

import io
import json
import json as _json
import re
import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import text

from app import vendor_checks as vc
from app.integrations import http, outbox

from test_vendor_apply import PDF, answers, dbq, files, send  # noqa: F401  (dbq is a fixture)

FUTURE = (date.today() + timedelta(days=400)).isoformat()
PAST = (date.today() - timedelta(days=30)).isoformat()
CONF = {"min_confidence": 0.8, "auto_decline": False, "background_max_age_days": None}
APP = {"first_name": "Morgan", "last_name": "Hale"}


def reading(**fields):
    base = {"readable": True, "is_expected_document": True, "document_kind": "as expected",
            "person_name": "Morgan Hale", "confidence": 0.95, "notes": ""}
    return {**base, **fields}


def cert(title="First Aid/CPR/AED Instructor r.25", **fields):
    """One certificate in a reading of a certificate file (a file can hold several)."""
    base = {"title": title, "organization": "ARC", "organization_name": "American Red Cross", "level": "instructor",
            "discipline": "fa_cpr_aed", "version": "r.25", "person_name": "Morgan Hale", "issue_date": "2025-01-10",
            "expiration_date": FUTURE, "certificate_number": "GRW7AB12"}
    return {**base, **fields}


GOOD = {
    "Resume": reading(),
    "Driver's license": reading(side="front", expiration_date=FUTURE, date_of_birth="1990-04-02", issuing_state="VA"),
    "Instructor certificate": reading(certificates=[
        cert("First Aid/CPR/AED Instructor r.25", discipline="fa_cpr_aed"),
        cert("Basic Life Support Instructor r.25", discipline="bls")]),
    "2025 update": reading(organization="ARC", shows_2025_update=True, completion_date="2025-06-01"),
    "Background check": reading(provider="SentryLink", report_date=date.today().isoformat(),
                                includes_sex_offender_registry_search=True, outcome="clear", registry_listing=False,
                                sexual_or_violent_offense_last_7_years=False, other_findings=False),
    "W-9": reading(is_irs_w9=True, name_filled=True, tin_filled=True, signed=True, signature_date="2026-12-01"),
    "Equipment photo": reading(person_name=None, equipment_out_of_bags=True, adult_manikins=4, infant_manikins=4,
                               aed_trainers=5, limb_trainers=4),
}


class FakeClaude:
    """Answers the Messages API with structured output (the reading as JSON in a text block)."""

    def __init__(self, overrides: dict | None = None):
        self.readings = {**GOOD, **(overrides or {})}
        self.calls: list[dict] = []

    def __call__(self, method, url, headers=None, params=None, json=None, data=None, timeout=None):
        assert url == "https://api.anthropic.com/v1/messages" and headers["x-api-key"] == "test-key"
        assert "tool_choice" not in json and "tools" not in json
        fmt = json["output_config"]["format"]
        assert fmt["type"] == "json_schema" and fmt["schema"]["additionalProperties"] is False
        assert all(k not in v for v in fmt["schema"]["properties"].values() for k in ("minimum", "maximum", "maxLength"))
        ask = next(b["text"] for b in json["messages"][0]["content"] if b["type"] == "text")
        uploaded_as = ask.split("\n", 1)[0].removeprefix("Uploaded as: ")
        self.calls.append({"as": uploaded_as, "blocks": [b["type"] for b in json["messages"][0]["content"]]})
        key = max((k for k in self.readings if uploaded_as.startswith(k)), key=len)
        return _Response({"model": "claude-sonnet-5-5", "stop_reason": "end_turn",
                          "usage": {"input_tokens": 1500, "output_tokens": 120},
                          "content": [{"type": "text", "text": _json.dumps(self.readings[key])}]})


class _Response:
    def __init__(self, body):
        self.status_code, self.headers, self._body = 200, {}, body

    def json(self):
        return self._body

    @property
    def text(self):
        return json.dumps(self._body)


def run_checks(app):
    """Run every due check (other tests' applications may have queued some too)."""
    with app.app_context():
        for _ in range(40):
            if not sum(outbox.run_due(limit=50, targets=["internal"]).values()):
                return


@pytest.fixture()
def claude(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")

    def use(overrides=None):
        fake = FakeClaude(overrides)
        monkeypatch.setattr(http, "transport", fake)
        return fake
    return use


def apply_and_check(client, app, dbq, claude, overrides=None, **answer_overrides):
    with app.app_context():                 # no reading cached at upload time: the fake reads each file
        from app import db as _db
        with _db.transaction() as conn:
            conn.execute(text("DELETE FROM certificate_readings"))
    data = answers(**answer_overrides)
    r = send(client, data, files())
    assert r.status_code == 200, (r.status_code, r.get_data(as_text=True)[:800])
    fake = claude(overrides)
    run_checks(app)
    a = dbq.fetch_one("SELECT * FROM vendor_applications WHERE email = :e", e=data["email"])
    docs = dbq.fetch_all("SELECT * FROM vendor_application_documents WHERE vendor_application_id = :a ORDER BY id",
                         a=a["id"])
    return a, docs, fake, r.get_json()


# --- The rules, one document at a time -----------------------------------------------------------------------------

def judge(doc_type, f, cert_key=None, conf=CONF):
    return vc.judge({"doc_type": doc_type, "cert_key": cert_key}, APP, f, date.today(), conf)


def test_low_confidence_or_the_wrong_document_never_passes():
    assert judge("resume", reading(confidence=0.5)).status == "in_review"
    wrong = judge("w9", reading(is_expected_document=False, document_kind="a utility bill"))
    assert wrong.status == "failed" and "utility bill" in wrong.reason
    assert judge("resume", reading(readable=False)).status == "failed"


def test_a_license_needs_the_applicants_name_and_a_future_expiry_and_gives_the_date_of_birth():
    ok = judge("drivers_license", GOOD["Driver's license"])
    assert ok.status == "passed" and ok.date_of_birth == date(1990, 4, 2) and ok.expires_on.isoformat() == FUTURE
    expired = judge("drivers_license", reading(side="front", expiration_date=PAST))
    assert expired.status == "failed" and "expired" in expired.reason
    other = judge("drivers_license", reading(side="front", expiration_date=FUTURE, person_name="Jordan Price"))
    assert other.status == "failed" and "doesn't match" in other.reason
    partial = judge("drivers_license", reading(side="front", expiration_date=FUTURE, person_name="Morgan Smith"))
    assert partial.status == "in_review"
    assert judge("drivers_license", reading(side="back", person_name=None)).status == "passed"


def test_certificates_must_be_instructor_level_and_current():
    assert judge("instructor_cert", GOOD["Instructor certificate"]).status == "passed"
    aha = judge("instructor_cert", reading(certificates=[cert("BLS Instructor", organization="AHA", discipline="bls")]))
    assert aha.status == "passed"                       # a document check; the Red Cross rule is the application's
    other_org = judge("instructor_cert", reading(certificates=[cert("Wilderness First Aid Instructor",
                                                                    organization="other", discipline="wilderness")]))
    assert other_org.status == "passed"                 # any organization is read and accepted as a certificate
    provider = judge("instructor_cert", reading(certificates=[cert("Adult First Aid/CPR/AED", level="provider")]))
    assert provider.status == "failed" and "provider" in provider.reason
    expired = judge("instructor_cert", reading(certificates=[cert(expiration_date=PAST)]))
    assert expired.status == "failed" and "expired" in expired.reason
    one_good = judge("instructor_cert", reading(certificates=[cert(expiration_date=PAST), cert("BLS Instructor")]))
    assert one_good.status == "passed" and one_good.expires_on.isoformat() == FUTURE
    assert judge("instructor_cert", reading(certificates=[])).status == "failed"
    assert judge("instructor_cert", reading(certificates=[cert(person_name="Jordan Price")])).status == "failed"


def test_a_file_of_several_real_certificates_is_read_as_each_one():
    """Shaped like Recruiting's sample (12/14): five Red Cross certificates in one PDF, two name spellings."""
    sample = reading(person_name="Tracy Houston-Madden", certificates=[
        cert("First Aid/CPR/AED r.25 Instructor Trainer and First Aid/CPR/AED Instructor", level="instructor_trainer",
             person_name="Tracy Houston-Madden", expiration_date="2028-05-19"),
        cert("First Aid/CPR/AED r.25 Instructor Trainer and First Aid/CPR/AED Instructor", level="instructor_trainer",
             person_name="Tracy Houston", expiration_date="2028-05-19"),
        cert("Basic Life Support Instructor r.25", discipline="bls", person_name="Tracy Houston",
             expiration_date="2028-01-31"),
        cert("First Aid/CPR/AED Instructor r.25", person_name="Tracy Houston", expiration_date="2027-12-17"),
        cert("Basic Life Support Instructor", discipline="bls", version=None, person_name="Tracy Houston",
             expiration_date="2027-08-31")])
    app = {"first_name": "Tracy", "last_name": "Houston"}
    found = vc.judge({"doc_type": "instructor_cert", "cert_key": None}, app, sample, date(2026, 12, 14), CONF)
    assert found.status == "passed" and found.expires_on == date(2027, 8, 31)
    assert vc.red_cross_ok(vc.certificates_of(sample), date(2026, 12, 14), "fa_cpr_aed")
    rows = vc._cert_rows(sample, "Tracy", "Houston", date(2026, 12, 14))
    assert len(rows) == 5 and all(st == "ok" for _, st in rows)
    assert "Red Cross Basic Life Support Instructor r.25: valid until Jan 31, 2028" in [w for w, _ in rows]
    hyphen = {"first_name": "Tracy", "last_name": "Houston-Madden"}
    assert vc.judge({"doc_type": "instructor_cert", "cert_key": None}, hyphen, sample, date(2026, 12, 14),
                    CONF).status == "passed"            # the first certificate carries the full name


def test_the_red_cross_rule_and_the_bridge():
    today = date.today()
    arc_bls = [cert("BLS Instructor", discipline="bls")]
    assert vc.red_cross_ok(arc_bls, today, "any_instructor") and not vc.red_cross_ok(arc_bls, today, "fa_cpr_aed")
    assert not vc.red_cross_ok([cert(organization="AHA")], today)
    assert not vc.red_cross_ok([cert(expiration_date=PAST)], today)
    docs = [{"doc_type": "instructor_cert", "check_status": "passed", "replaced_at": None,
             "check_details": reading(certificates=[cert("BLS Instructor", organization="AHA", organization_name=None,
                                                          discipline="bls")])}]
    for t in ("resume", "w9", "background_check", "equipment_photo"):
        docs.append({"doc_type": t, "check_status": "passed", "replaced_at": None, "check_details": {}})
    docs.append({"doc_type": "drivers_license", "check_status": "passed", "replaced_at": None,
                 "check_details": {"side": "front"}})
    app = {"instructor_stage": "full_time", "adult_manikins": 4, "infant_manikins": 4, "aed_trainers": 4,
           "limb_trainers": 4, "handbook_read_at": "x", "responsibilities_signed_at": "x"}
    status, note = vc.decide(app, docs, {**CONF, "red_cross_rule": "any_instructor"})
    assert status == "bridge_course" and "American Heart Association" in note
    docs[0]["check_details"] = reading(certificates=[cert()])
    assert vc.decide(app, docs, {**CONF, "red_cross_rule": "any_instructor"})[0] == "verified"
    unsigned = {**app, "responsibilities_signed_at": None}
    status, note = vc.decide(unsigned, docs, CONF)
    assert status == "applied" and "sign the Professional Responsibilities Agreement" in note
    status, note = vc.decide({**app, "handbook_read_at": None}, docs, CONF)
    assert status == "applied" and "Instructor Handbook" in note
    no_w9 = [d for d in docs if d["doc_type"] != "w9"]
    assert "W-9" in vc.decide(app, no_w9, CONF)[1]


def test_what_the_applicant_corrected_goes_to_a_person():
    read = [cert(organization="AHA", expiration_date="2027-01-01")]
    notes = vc.corrections(read, [{"title": "BLS", "organization": "ARC", "level": "instructor", "expires": "2028-01-01"}])
    assert any("organization changed from AHA to ARC" in n for n in notes)
    assert any("expiry changed" in n for n in notes)
    same = [{"title": "X", "organization": "AHA", "level": "instructor", "expires": "2027-01-01"}]
    assert vc.corrections(read, same) == []


def test_background_checks_follow_the_spec():
    assert judge("background_check", GOOD["Background check"]).status == "passed"
    bad = judge("background_check", {**GOOD["Background check"], "registry_listing": True, "result": "findings"})
    assert bad.status == "in_review" and bad.disqualifying
    no_registry = judge("background_check", {**GOOD["Background check"],
                                             "includes_sex_offender_registry_search": False})
    assert no_registry.status == "failed" and "registry" in no_registry.reason
    other = judge("background_check", {**GOOD["Background check"], "result": "findings", "other_findings": True})
    assert other.status == "in_review" and not other.disqualifying
    old = {**GOOD["Background check"], "report_date": (date.today() - timedelta(days=200)).isoformat()}
    assert judge("background_check", old, conf={**CONF, "background_max_age_days": 90}).status == "failed"
    assert judge("background_check", old).status == "passed"          # no age limit set


def test_w9_equipment_and_insurance():
    unsigned = judge("w9", {**GOOD["W-9"], "signed": False})
    assert unsigned.status == "failed" and "signature" in unsigned.reason
    short = judge("equipment_photo", {**GOOD["Equipment photo"], "infant_manikins": 2})
    assert short.status == "in_review" and "2 infant manikins" in short.reason
    assert judge("equipment_photo", {**GOOD["Equipment photo"], "equipment_out_of_bags": False}).status == "failed"
    assert judge("liability_insurance", reading(coverage="auto", expiration_date=FUTURE)).status == "failed"


# --- Deciding the application ----------------------------------------------------------------------------------

def _docs(*rows):
    return [{"doc_type": t, "check_status": s, "check_details": d or {}, "replaced_at": None} for t, s, d in rows]


ALL_PASSED = [("resume", "passed", None), ("drivers_license", "passed", {"side": "front"}),
              ("instructor_cert", "passed", {"certificates": [cert()]}), ("background_check", "passed", None),
              ("w9", "passed", None), ("equipment_photo", "passed", None)]
STATED = {"adult_manikins": 4, "infant_manikins": 4, "aed_trainers": 4, "limb_trainers": 4,
          "instructor_stage": "full_time", "handbook_read_at": "2026-12-14", "responsibilities_signed_at": "2026-12-14"}


def test_the_next_status_follows_the_build_spec():
    assert vc.decide(STATED, _docs(*ALL_PASSED), CONF)[0] == "verified"
    aha_only = [r if r[0] != "instructor_cert" else
                ("instructor_cert", "passed", {"certificates": [cert(organization="AHA", organization_name=None)]})
                for r in ALL_PASSED]
    assert vc.decide(STATED, _docs(*aha_only), CONF)[0] == "bridge_course"
    assert vc.decide(STATED, _docs(*ALL_PASSED, ("w9", "failed", None)), CONF)[0] == "needs_fix"
    flagged = _docs(*ALL_PASSED, ("w9", "failed", None), ("background_check", "in_review", {"disqualifying": True}))
    assert vc.decide(STATED, flagged, CONF)[0] == "manual_review"
    assert vc.decide(STATED, flagged, {**CONF, "auto_decline": True})[0] == "declined"
    assert vc.decide({**STATED, "aed_trainers": 2}, _docs(*ALL_PASSED), CONF)[0] == "not_vendor_eligible"
    assert vc.decide(STATED, _docs(*ALL_PASSED, ("resume", "received", None)), CONF) is None
    assert vc.decide(STATED, _docs(*ALL_PASSED, ("liability_insurance", "failed", None)), CONF)[0] == "verified"


# --- End to end: queued on sending, read by Claude, settled ------------------------------------------------------

def test_every_upload_is_checked_by_claude_and_a_clean_application_is_verified(client, app, dbq, claude):
    a, docs, fake, _ = apply_and_check(client, app, dbq, claude)
    assert len(docs) == 6 and len(fake.calls) >= 5          # the certificate file may reuse its upload reading
    assert {"document", "image"} <= {c["blocks"][0] for c in fake.calls}
    assert all(d["check_status"] == "passed" for d in docs), [(d["doc_type"], d["check_reason"]) for d in docs]
    assert a["status"] == "verified" and a["checks_done_at"] is not None
    assert a["date_of_birth"] == date(1990, 4, 2)
    lic = next(d for d in docs if d["doc_type"] == "drivers_license")
    assert lic["check_details"]["model"] == "claude-sonnet-5-5" and lic["expires_on"].isoformat() == FUTURE
    events = dbq.fetch_all("SELECT kind, to_status, actor_user_id FROM vendor_application_events "
                           "WHERE vendor_application_id = :a ORDER BY id", a=a["id"])
    assert events[0]["kind"] == "submitted" and sum(e["kind"] == "check" for e in events) == len(docs)
    assert events[-1]["kind"] == "status" and events[-1]["to_status"] == "verified" and events[-1]["actor_user_id"] is None


def test_a_certificate_the_applicant_relabeled_goes_to_review(client, app, dbq, claude):
    """Read as AHA, sent as Red Cross: a person looks (the bridge rule is tested on decide above)."""
    a, docs, _, _ = apply_and_check(client, app, dbq, claude, {
        "Instructor certificate": reading(certificates=[cert(organization="AHA"), cert("BLS", organization="AHA")])})
    c = next(d for d in docs if d["doc_type"] == "instructor_cert")
    assert c["check_status"] == "in_review" and "corrected" in c["check_reason"]
    assert a["status"] == "manual_review"


def test_a_reading_made_at_upload_is_reused_by_the_check(client, app, dbq, claude):
    import hashlib
    fake = claude()
    with app.app_context():
        from app import db as _db
        with _db.transaction() as conn:
            conn.execute(text("INSERT INTO certificate_readings (sha256, details) VALUES (:h, CAST(:d AS jsonb)) "
                              "ON CONFLICT (sha256) DO UPDATE SET details = EXCLUDED.details"),
                         {"h": hashlib.sha256(PDF).hexdigest(), "d": _json.dumps(GOOD["Instructor certificate"])})
    data = answers()
    send(client, data, files())
    run_checks(app)
    assert not any(c["as"].startswith("Instructor certificate") for c in fake.calls)
    c = dbq.fetch_one("""SELECT d.check_status, d.check_details FROM vendor_application_documents d
                          JOIN vendor_applications a ON a.id = d.vendor_application_id
                         WHERE a.email = :e AND d.doc_type = 'instructor_cert'""", e=data["email"])
    assert c["check_status"] == "passed" and c["check_details"]["reused_upload_reading"] is True


def test_without_the_api_key_documents_wait(client, app, dbq, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with app.app_context():
        from app import db as _db
        with _db.transaction() as conn:
            conn.execute(text("DELETE FROM certificate_readings"))   # no reading from upload time to reuse
    data = answers()
    send(client, data, files())
    run_checks(app)
    a = dbq.fetch_one("SELECT id, status FROM vendor_applications WHERE email = :e", e=data["email"])
    assert a["status"] == "applied"
    jobs = dbq.fetch_all("""SELECT j.status, j.attempts, j.last_error FROM outbox_jobs j
                             JOIN vendor_application_documents d ON d.id = j.entity_id
                            WHERE j.operation = 'vendor_document_check' AND d.vendor_application_id = :a""", a=a["id"])
    assert jobs and all(j["status"] == "failed" and j["attempts"] == 0 and "ANTHROPIC_API_KEY" in j["last_error"]
                        for j in jobs)


# --- The applicant ---------------------------------------------------------------------------------------------

def _follow_path(body):
    t = re.search(r"[?&]t=([\w-]+)", body["redirect"]).group(1)
    return f"/become-a-vendor/follow/{t}"


def _make_account(client, post_form, email, next_url):
    r = post_form(f"/create-account?next={next_url}", {"first_name": "Morgan", "last_name": "Hale", "email": email,
                                                       "password": "a-long-test-password", "intent": "student",
                                                       "next": next_url})
    assert r.status_code == 302, re.findall(r'class="(?:field-)?error"[^>]*>([^<]+)<', r.get_data(as_text=True))
    return r


def _sign_out(client):
    with client.session_transaction() as sess:
        sess.clear()


def test_sending_makes_the_account_signs_in_and_the_applicant_uploads_a_fix(client, app, dbq, claude, post_form):
    a, docs, _, body = apply_and_check(client, app, dbq, claude, {"W-9": {**GOOD["W-9"], "signed": False}})
    assert a["status"] == "needs_fix" and a["user_account_id"]
    assert body["redirect"].startswith("/my/vendor-application")       # signed in already: straight to the status

    page = client.get("/my/vendor-application").get_data(as_text=True)
    assert "Needs fix" in page and "missing your signature" in page and "Upload the new file" in page
    w9 = next(d for d in docs if d["doc_type"] == "w9")
    # 12/15: Preview opens the applicant's own file, sandboxed, and only theirs.
    assert f"/my/vendor-application/documents/{w9['id']}" in page and "Preview" in page
    r = client.get(f"/my/vendor-application/documents/{w9['id']}")
    assert r.status_code == 200 and r.data.startswith(b"%PDF") and r.mimetype == "application/pdf"
    assert "sandbox" in r.headers["Content-Security-Policy"] and r.headers["Cache-Control"] == "private, no-store"
    other = dbq.fetch_value("""SELECT d.id FROM vendor_application_documents d
                                WHERE d.vendor_application_id <> :a ORDER BY d.id DESC LIMIT 1""", a=a["id"])
    if other:
        assert client.get(f"/my/vendor-application/documents/{other}").status_code == 404
    claude()                                                        # this time the W-9 is fine
    r = client.post(f"/my/vendor-application/documents/{w9['id']}", content_type="multipart/form-data",
                    data={"file": (io.BytesIO(PDF), "w9-signed.pdf"), "csrf_token": _csrf(client)})
    assert r.status_code == 302
    run_checks(app)
    assert dbq.fetch_value("SELECT status FROM vendor_applications WHERE id = :a", a=a["id"]) == "verified"
    old = dbq.fetch_one("SELECT replaced_at FROM vendor_application_documents WHERE id = :d", d=w9["id"])
    assert old["replaced_at"] is not None
    assert "Verified" in client.get("/my/vendor-application").get_data(as_text=True)
    assert client.get(f"/my/vendor-application/documents/{w9['id']}").status_code == 404    # replaced: gone

    # Signing in again with the password from the form lands on the application while it's in progress
    _sign_out(client)
    r = post_form("/sign-in", {"email": a["email"], "password": "a-long-test-password"})
    assert r.headers["Location"].endswith("/my/vendor-application")


def _csrf(client):
    html = client.get("/my/vendor-application").get_data(as_text=True)
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def test_sent_from_another_website_the_track_button_signs_in_once(client, app, dbq):
    data = answers()
    r = send(client, data, files(), embed=True)
    body = r.get_json()
    assert body["ok"] and "/become-a-vendor/received?" in body["redirect"] and "embed=1" in body["redirect"]
    follow = _follow_path(body)
    received = client.get(body["redirect"]).get_data(as_text=True)
    assert follow in received and 'target="_top"' in received and "Track my application" in received
    _sign_out(client)                                   # a framed page keeps no sign-in
    r = client.get(follow)
    assert r.status_code == 302 and r.headers["Location"].endswith("/my/vendor-application")
    page = client.get("/my/vendor-application").get_data(as_text=True)
    assert "Applied" in page and "VA-" in page
    _sign_out(client)
    assert client.get(follow).status_code == 404        # works once


def test_an_existing_account_needs_its_own_password(client, dbq, post_form):
    email = f"existing-{uuid.uuid4().hex[:6]}@example.test"
    _make_account(client, post_form, email, "/")
    _sign_out(client)
    wrong = send(client, answers(email=email, red_cross_login_email=email, password="not-the-password",
                                 password_confirm="not-the-password"), files())
    assert wrong.status_code == 400 and "already uses this email" in wrong.get_json()["errors"]["password"]
    assert dbq.fetch_value("SELECT count(*) FROM vendor_applications WHERE email = :e", e=email) == 0
    right = send(client, answers(email=email, red_cross_login_email=email), files())
    assert right.status_code == 200
    owner = dbq.fetch_value("SELECT id FROM user_accounts WHERE email = :e", e=email)
    assert dbq.fetch_value("SELECT user_account_id FROM vendor_applications WHERE email = :e", e=email) == owner


def test_signed_in_applicants_need_no_password(client, dbq, post_form):
    email = f"signed-in-{uuid.uuid4().hex[:6]}@example.test"
    _make_account(client, post_form, email, "/")
    html = client.get("/become-a-vendor").get_data(as_text=True)
    assert "You're signed in as" in html and 'name="password"' not in html
    data = answers(email=email, red_cross_login_email=email)
    del data["password"], data["password_confirm"]
    r = send(client, data, files())
    assert r.status_code == 200, r.get_json()
    owner = dbq.fetch_value("SELECT id FROM user_accounts WHERE email = :e", e=email)
    assert dbq.fetch_value("SELECT user_account_id FROM vendor_applications WHERE email = :e", e=email) == owner


def test_passwords_must_match_and_be_long_enough(client):
    short = send(client, answers(password="short", password_confirm="short"), files()).get_json()
    assert "at least 10" in short["errors"]["password"]
    different = send(client, answers(password_confirm="something-else-here"), files()).get_json()
    assert different["errors"]["password_confirm"] == "The two passwords don't match."


def test_a_link_staff_send_ties_an_application_with_no_account(client, app, dbq, post_form):
    data = answers()
    send(client, data, files())
    a = dbq.fetch_one("SELECT id FROM vendor_applications WHERE email = :e", e=data["email"])
    with app.app_context():
        from app import db, vendor_applications as va
        with db.transaction() as conn:          # an application from before accounts came with it
            conn.execute(text("UPDATE vendor_applications SET user_account_id = NULL WHERE id = :a"), {"a": a["id"]})
            raw = va.new_follow_link(conn, a["id"])
    _sign_out(client)
    other = f"later-{uuid.uuid4().hex[:6]}@example.test"
    _make_account(client, post_form, other, f"/become-a-vendor/follow/{raw}")
    assert client.get(f"/become-a-vendor/follow/{raw}").status_code == 302
    owner = dbq.fetch_value("SELECT id FROM user_accounts WHERE email = :e", e=other)
    assert dbq.fetch_value("SELECT user_account_id FROM vendor_applications WHERE id = :a", a=a["id"]) == owner


def test_no_application_no_page_for_others(client, post_form):
    _make_account(client, post_form, f"student-{uuid.uuid4().hex[:6]}@example.test", "/my/vendor-application")
    page = client.get("/my/vendor-application").get_data(as_text=True)
    assert "No vendor application on this account" in page


# --- Staff -------------------------------------------------------------------------------------------------------

def test_staff_change_the_status_with_a_note_and_decide_documents(client, app, dbq, claude, sign_in, post_form):
    a, docs, _, _ = apply_and_check(client, app, dbq, claude, {
        "Background check": {**GOOD["Background check"], "result": "findings", "other_findings": True}})
    assert a["status"] == "manual_review"
    sign_in("admin@example.test")
    page = client.get(f"/vendor-applications/{a['id']}").get_data(as_text=True)
    assert "What Claude read" in page and "Change status" in page

    bg = next(d for d in docs if d["doc_type"] == "background_check")
    path = f"/vendor-applications/{a['id']}"
    r = client.post(f"{path}/documents/{bg['id']}/decide",
                    data={"decision": "passed", "note": "Old traffic fine only.", "csrf_token": _page_csrf(client, path)})
    assert r.status_code == 302
    after = dbq.fetch_one("SELECT status FROM vendor_applications WHERE id = :a", a=a["id"])
    assert after["status"] == "verified"                            # the checks carry on from the decision

    no_note = client.post(f"{path}/status", data={"status": "call_booked", "note": "",
                                                  "csrf_token": _page_csrf(client, path)})
    assert no_note.status_code == 302
    assert dbq.fetch_value("SELECT status FROM vendor_applications WHERE id = :a", a=a["id"]) == "verified"
    client.post(f"{path}/status", data={"status": "call_booked", "note": "Booked for Tuesday 10am.",
                                        "message": "See you Tuesday at 10am Eastern.",
                                        "csrf_token": _page_csrf(client, path)})
    assert dbq.fetch_value("SELECT status FROM vendor_applications WHERE id = :a", a=a["id"]) == "call_booked"
    shown = dbq.fetch_all("SELECT note FROM vendor_application_events WHERE vendor_application_id = :a "
                          "AND for_applicant", a=a["id"])
    assert [e["note"] for e in shown] == ["See you Tuesday at 10am Eastern."]
    assert dbq.fetch_value("SELECT count(*) FROM audit_log WHERE entity_type = 'vendor_application' "
                           "AND entity_id = :a AND action LIKE 'vendor_application.%'", a=a["id"]) >= 2


def _page_csrf(client, path):
    html = client.get(path).get_data(as_text=True)
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def test_admins_add_custom_statuses_and_the_checks_leave_them_alone(client, app, dbq, claude, sign_in):
    sign_in("marcus.hale@example.test")
    assert client.get("/vendor-applications/statuses").status_code == 403
    sign_in("admin@example.test")
    path = "/vendor-applications/statuses"
    label = f"Waiting on insurance {uuid.uuid4().hex[:4]}"
    code = label.lower().replace(" ", "_")
    r = client.post(path, data={"label": label, "stage": "waiting_on_applicant",
                                "applicant_message": "Please send us your liability insurance.",
                                "staff_note": "Use when insurance is the last thing missing.",
                                "csrf_token": _page_csrf(client, path)})
    assert r.status_code == 302
    row = dbq.fetch_one("SELECT * FROM vendor_application_statuses WHERE label = :l", l=label)
    assert row["code"] == code and not row["built_in"] and row["created_by_user_id"]
    dup = client.post(path, data={"label": label.upper(), "stage": "with_staff", "applicant_message": "x",
                                  "csrf_token": _page_csrf(client, path)})
    assert dup.status_code == 400

    # Built-in names stay; their messages can be reworded
    client.post(f"{path}/verified", data={"label": "Approved!", "applicant_message": "All checked.",
                                          "csrf_token": _page_csrf(client, path)})
    v = dbq.fetch_one("SELECT label, applicant_message FROM vendor_application_statuses WHERE code = 'verified'")
    assert v["label"] == "Verified" and v["applicant_message"] == "All checked."

    with client.session_transaction() as sess:
        sess.clear()                                                # applicants apply signed out
    a, docs, _, _ = apply_and_check(client, app, dbq, claude, {"W-9": {**GOOD["W-9"], "signed": False}})
    sign_in("admin@example.test")
    detail = f"/vendor-applications/{a['id']}"
    client.post(f"{detail}/status", data={"status": code, "note": "Asked by phone.",
                                          "csrf_token": _page_csrf(client, detail)})
    w9 = next(d for d in docs if d["doc_type"] == "w9")
    claude()
    client.post(f"{detail}/documents/{w9['id']}/check-again", data={"csrf_token": _page_csrf(client, detail)})
    run_checks(app)
    assert dbq.fetch_value("SELECT check_status FROM vendor_application_documents WHERE id = :d", d=w9["id"]) == "passed"
    assert dbq.fetch_value("SELECT status FROM vendor_applications WHERE id = :a", a=a["id"]) == code

    # Switched off: can't be chosen any more
    client.post(f"{path}/{code}", data={"label": label, "stage": "waiting_on_applicant", "applicant_message": "x",
                                        "csrf_token": _page_csrf(client, path)})
    assert dbq.fetch_value("SELECT active FROM vendor_application_statuses WHERE code = :c", c=code) is False
    assert f"{label} (custom)" not in client.get(detail).get_data(as_text=True)


def test_heic_or_big_photos_go_to_review_without_a_converter(client, app, dbq, claude, monkeypatch):
    import builtins
    real_import = builtins.__import__

    def no_pillow(name, *args, **kwargs):
        if name.startswith(("PIL", "pillow_heif")):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", no_pillow)
    heic = b"\x00\x00\x00\x18ftypheic" + b"\x00" * 64
    data = answers()
    send(client, data, files(doc_equipment_photo=(heic, "IMG_0001.HEIC")))
    claude()
    run_checks(app)
    a = dbq.fetch_one("SELECT id, status FROM vendor_applications WHERE email = :e", e=data["email"])
    photo = dbq.fetch_one("SELECT check_status, check_reason, check_details FROM vendor_application_documents "
                          "WHERE vendor_application_id = :a AND doc_type = 'equipment_photo'", a=a["id"])
    assert photo["check_status"] == "in_review" and "HEIC" in photo["check_reason"] and photo["check_details"] is None
    assert a["status"] == "manual_review"
    assert vc.content_for({"doc_type": "resume", "content_type": "image/png", "cert_key": None},
                          b"\x89PNG" + b"\x00" * 10)[0]["source"]["media_type"] == "image/png"


# --- Sending again ---------------------------------------------------------------------------------------------

def test_a_real_applicant_cant_send_twice_and_is_told_early(client, dbq):
    data = answers()
    check = lambda e, path: client.get(f"/become-a-vendor/email-check?email={e}&path={path}").get_json()
    assert check(data["email"], "vendor_associate")["exists"] is False
    assert send(client, data, files()).status_code == 200
    _sign_out(client)
    assert check(data["email"].upper(), "vendor_associate")["exists"] is True
    assert check(data["email"], "vendor")["exists"] is True and check(data["email"], "associate")["exists"] is True
    again = send(client, answers(email=data["email"], red_cross_login_email=data["email"]), files())
    assert again.status_code == 400 and "already have" in again.get_json()["errors"]["email"]
    assert dbq.fetch_value("SELECT count(*) FROM vendor_applications WHERE email = :e", e=data["email"]) == 1


def test_signed_in_with_an_application_the_form_says_so(client, dbq):
    data = answers()
    send(client, data, files())                          # signs in
    html = client.get("/become-a-vendor").get_data(as_text=True)
    assert "You've already applied" in html
    second = answers(email=data["email"], red_cross_login_email=data["email"])
    del second["password"], second["password_confirm"]
    assert send(client, second, files()).status_code == 400


def test_the_test_applicant_is_replaced_every_time(client, dbq):
    demo = "jordan.ellis.demo@example.com"
    check = client.get(f"/become-a-vendor/email-check?email={demo}").get_json()
    assert check == {"exists": False, "test_data": True}
    refs = []
    for pw in ("TestDemo2026!", "AnotherDemo-2026"):
        _sign_out(client)
        data = answers(email=demo, red_cross_login_email=demo, first_name="Jordan", last_name="Ellis",
                       password=pw, password_confirm=pw, demo="1")
        r = send(client, data, files())
        assert r.status_code == 200, r.get_json()
        refs.append(dbq.fetch_value("SELECT reference FROM vendor_applications WHERE email = :e", e=demo))
    assert refs[0] != refs[1]
    assert dbq.fetch_value("SELECT count(*) FROM vendor_applications WHERE email = :e", e=demo) == 1
    assert dbq.fetch_value("SELECT count(*) FROM user_accounts WHERE email = :e", e=demo) == 1
    assert dbq.fetch_value("SELECT count(*) FROM audit_log WHERE action = 'vendor_application.test_data_replaced' "
                           "AND after->'references' ? :r", r=refs[0]) == 1


def test_test_data_is_not_replaced_without_the_fill_button_or_on_the_live_site(app, client, dbq):
    demo = "jordan.ellis.demo@example.com"
    _sign_out(client)
    send(client, answers(email=demo, red_cross_login_email=demo, password="TestDemo2026!",
                         password_confirm="TestDemo2026!", demo="1"), files())
    _sign_out(client)
    plain = send(client, answers(email=demo, red_cross_login_email=demo, password="TestDemo2026!",
                                 password_confirm="TestDemo2026!"), files())
    assert plain.status_code == 400                       # typed by hand: an ordinary duplicate
    app.config["VENDOR_FORM_DEMO_FILL"] = False
    try:
        live = send(client, answers(email=demo, red_cross_login_email=demo, password="TestDemo2026!",
                                    password_confirm="TestDemo2026!", demo="1"), files())
        assert live.status_code == 400
    finally:
        app.config["VENDOR_FORM_DEMO_FILL"] = True


# --- The applicant's page ----------------------------------------------------------------------------------------

def test_the_applicants_page_lays_out_the_steps(client, app, dbq, claude):
    a, _, _, _ = apply_and_check(client, app, dbq, claude, {"W-9": {**GOOD["W-9"], "signed": False}})
    page = client.get("/my/vendor-application").get_data(as_text=True)
    assert "What to do next" in page and "Please upload a new one" in page
    assert "Your steps to teaching with us" in page
    now = re.search(r'<li class="j-now" aria-current="step">.*?<strong>([^<]+)</strong>', page, re.S).group(1)
    assert now == "Document checks"
    assert re.search(r"Documents: \d+ of \d+ accepted.*1 to upload again", page, re.S)
    with app.app_context():
        from app import db
        with db.transaction() as conn:
            conn.execute(text("UPDATE vendor_applications SET status = 'call_booked' WHERE id = :a"), {"a": a["id"]})
    page = client.get("/my/vendor-application").get_data(as_text=True)
    now = re.search(r'<li class="j-now" aria-current="step">.*?<strong>([^<]+)</strong>', page, re.S).group(1)
    assert now == "Onboarding call" and "Join your onboarding call" in page


# --- Tracker and AI check report -------------------------------------------------------------------------------

def test_the_tracker_and_the_ai_report_show_what_happened(client, app, dbq, claude, sign_in):
    a, docs, _, _ = apply_and_check(client, app, dbq, claude, {
        "Background check": {**GOOD["Background check"], "result": "findings", "other_findings": True},
        "Resume": reading(confidence=0.5)})
    assert a["status"] == "manual_review"
    bg = dbq.fetch_one("SELECT check_details FROM vendor_application_documents WHERE vendor_application_id = :a "
                       "AND doc_type = 'background_check'", a=a["id"])["check_details"]
    assert bg["result"] == "in_review" and bg["duration_ms"] >= 0 and bg["threshold"] == 0.8 and bg["result_reason"]

    sign_in("admin@example.test")
    board = client.get("/vendor-applications/tracker").get_data(as_text=True)
    assert f"{a['first_name']} {a['last_name']}" in board and "With Vendor Relations" in board and "Needs a look" in board

    report = client.get("/vendor-applications/ai-checks?days=7").get_data(as_text=True)
    assert "Documents read by Claude" in report and "Check log" in report and "Most common reasons" in report
    assert "The report lists findings that need a decision" in report
    assert "wasn&#39;t sure of its reading (50%)" in report or "wasn't sure of its reading (50%)" in report
    assert "$" in report                                   # estimated cost from the token counts

    detail = client.get(f"/vendor-applications/{a['id']}").get_data(as_text=True)
    assert "Automatic checks report" in detail and "Read by Claude" in detail
    assert "Confidence 50% (needs 80%: too low, so it went to review)" in detail
    assert "Last automatic decision" in detail and "Manual review" in detail


def test_staff_overrides_and_queue_retries_show_in_the_report(client, app, dbq, claude, sign_in, monkeypatch):
    a, docs, _, _ = apply_and_check(client, app, dbq, claude, {"W-9": {**GOOD["W-9"], "signed": False}})
    w9 = next(d for d in docs if d["doc_type"] == "w9")
    sign_in("admin@example.test")
    path = f"/vendor-applications/{a['id']}"
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', client.get(path).get_data(as_text=True)).group(1)
    client.post(f"{path}/documents/{w9['id']}/decide", data={"decision": "passed", "note": "Signed on page 2.",
                                                             "csrf_token": csrf})
    detail = client.get(path).get_data(as_text=True)
    assert "changed by" in detail and "differently from Claude" in detail
    report = client.get("/vendor-applications/ai-checks?days=all").get_data(as_text=True)
    assert "overridden" in report

    # A check that can't run (no key) waits in the queue; staff can send it again
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    client.post(f"{path}/documents/{w9['id']}/check-again", data={"csrf_token": csrf})
    run_checks(app)
    report = client.get("/vendor-applications/ai-checks").get_data(as_text=True)
    assert "ANTHROPIC_API_KEY is not set" in report and "Will try again" in report
    job = dbq.fetch_one("SELECT id FROM outbox_jobs WHERE operation = 'vendor_document_check' AND entity_id = :d "
                        "AND status = 'failed' ORDER BY id DESC LIMIT 1", d=w9["id"])
    r = client.post(f"/vendor-applications/ai-checks/jobs/{job['id']}/retry", data={"csrf_token": csrf})
    assert r.status_code == 302
    assert dbq.fetch_value("SELECT status FROM outbox_jobs WHERE id = :j", j=job["id"]) == "pending"


def test_customer_service_cant_see_the_recruiting_pages(client, sign_in):
    sign_in("marcus.hale@example.test")
    assert client.get("/vendor-applications/tracker").status_code == 403
    assert client.get("/vendor-applications/ai-checks").status_code == 403


# --- The request Claude gets (structured outputs, 12/11) -----------------------------------------------------------

def test_the_schema_is_sent_the_way_structured_outputs_take_it():
    from app.integrations.anthropic import strict_schema
    s = strict_schema(vc.schema_for("equipment_photo"))
    assert s["additionalProperties"] is False and set(s["required"]) == set(s["properties"])
    conf = s["properties"]["confidence"]
    assert "minimum" not in conf and "maximum" not in conf and "minimum 0" in conf["description"]
    assert "maxLength" not in s["properties"]["notes"]


def test_a_refusal_or_a_cut_off_answer_is_an_error_not_a_reading(monkeypatch):
    from app.integrations import anthropic
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    for stop in ("refusal", "max_tokens"):
        monkeypatch.setattr(http, "transport", lambda *a, **k: _Response(
            {"model": "m", "stop_reason": stop, "content": [{"type": "text", "text": "{"}]}))
        with pytest.raises(http.IntegrationError):
            anthropic.read(system="s", content=[{"type": "text", "text": "x"}], schema=vc.schema_for("resume"))


# --- What staff see of the checks (12/11) ----------------------------------------------------------------------------

def test_a_sample_copy_fails_for_a_real_applicant_but_not_for_the_test_applicant():
    f = reading(side="front", expiration_date=FUTURE, marked_sample=True)
    real = vc.judge({"doc_type": "drivers_license", "cert_key": None}, {**APP, "email": "morgan@example.test"}, f, date.today(), CONF)
    assert real.status == "failed" and "sample or test copy" in real.reason
    demo = vc.judge({"doc_type": "drivers_license", "cert_key": None},
                    {"first_name": "Morgan", "last_name": "Hale", "email": "jordan.ellis.demo@example.com"}, f, date.today(), CONF)
    assert demo.status == "passed"


def test_each_reading_has_a_one_line_summary():
    line = vc.summary("instructor_cert", GOOD["Instructor certificate"])
    assert "Morgan Hale" in line and "Red Cross" in line and "Basic Life Support Instructor r.25" in line
    assert f"expires {FUTURE}" in line and " | " in line
    assert "4 adult" in vc.summary("equipment_photo", GOOD["Equipment photo"])
    assert vc.summary("w9", None) == ""


def test_staff_see_each_documents_result_and_reading_without_opening_it(client, app, dbq, claude, sign_in):
    a, docs, _, _ = apply_and_check(client, app, dbq, claude, {"W-9": reading(is_irs_w9=True, name_filled=True, tin_filled=False, signed=True)})
    sign_in("admin@example.test")
    page = client.get(f"/vendor-applications/{a['id']}").get_data(as_text=True)
    assert 'class="table check-table"' in page and "Read:</strong> Morgan Hale" in page
    assert "missing your SSN or EIN" in page
    listing = client.get("/vendor-applications").get_data(as_text=True)
    assert "Document checks" in listing and "✗" in listing and "W-9" in listing
