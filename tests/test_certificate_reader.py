"""Certificates read the moment they're uploaded, before the application is sent (Recruiting meeting, 12/11)."""

from __future__ import annotations

import hashlib
import io
import re

from sqlalchemy import text

from test_vendor_apply import PDF, dbq, token  # noqa: F401  (dbq is a fixture)
from test_vendor_checks import FUTURE, GOOD, cert, claude, reading  # noqa: F401  (claude: fixture)

READ = "/become-a-vendor/certificates/read"


def _read(client, data=PDF, consent=True, name="certs.pdf"):
    body = {"csrf_token": token(client), "file": (io.BytesIO(data), name), "email": "morgan@example.test"}
    if consent:
        body["documents_consent"] = "yes"
    return client.post(READ, data=body, content_type="multipart/form-data", headers={"X-Requested-With": "fetch"})


def _clear(app):
    from app import db
    with app.app_context():
        with db.transaction() as conn:
            conn.execute(text("DELETE FROM certificate_readings"))


def test_every_certificate_in_the_file_comes_back_for_the_applicant_to_check(client, app, dbq, claude):
    _clear(app)
    fake = claude({"Instructor certificate": reading(certificates=[
        cert("First Aid/CPR/AED Instructor r.25"), cert("BLS Instructor", organization="AHA", discipline="bls"),
        cert("Adult First Aid/CPR/AED", level="provider")])})
    r = _read(client)
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] and not body["manual"] and len(body["certificates"]) == 3
    first, second, third = body["certificates"]
    assert first["title"] == "First Aid/CPR/AED Instructor r.25" and first["expiration_date"] == FUTURE
    assert (first["person_name"], first["issue_date"], first["version"], first["certificate_number"]) == \
        ("Morgan Hale", "2025-01-10", "r.25", "GRW7AB12")                        # 12/15: for the form's new fields
    assert first["red_cross"] and first["counts"] and not second["red_cross"] and second["counts"]
    assert not third["counts"]
    row = dbq.fetch_one("SELECT details, client_ip, email, bridge_needed FROM certificate_readings WHERE sha256 = :h",
                        h=hashlib.sha256(PDF).hexdigest())
    assert row["email"] == "morgan@example.test" and not row["bridge_needed"]
    assert len(row["details"]["certificates"]) == 3
    calls = len(fake.calls)
    assert _read(client).get_json()["certificates"] == body["certificates"]     # the same file: no second reading
    assert len(fake.calls) == calls


def test_reading_needs_the_consent_box_and_a_real_file(client, app, claude):
    claude()
    assert _read(client, consent=False).status_code == 400
    bad = _read(client, data=b"not a pdf", name="x.txt")
    assert bad.status_code == 400 and "PDF or a photo" in bad.get_json()["error"]
    no_token = client.post(READ, data={"documents_consent": "yes", "file": (io.BytesIO(PDF), "c.pdf")},
                           content_type="multipart/form-data")
    assert no_token.status_code == 400


def test_without_the_reader_or_past_the_hourly_limit_the_applicant_types_it_in(client, app, monkeypatch, claude):
    _clear(app)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    body = _read(client).get_json()
    assert body["ok"] and body["manual"]
    claude()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    from app import vendor_checks as vc
    monkeypatch.setattr(vc, "READINGS_PER_HOUR", 1)
    assert not _read(client, data=PDF + b"%1").get_json()["manual"]
    limited = _read(client, data=PDF + b"%2").get_json()
    assert limited["manual"] and "past hour" in limited["message"]


def test_the_applicant_sees_one_line_per_certificate_on_their_page(client, app, dbq, claude):
    from test_vendor_checks import apply_and_check
    apply_and_check(client, app, dbq, claude)
    page = client.get("/my/vendor-application").get_data(as_text=True)
    assert "Red Cross First Aid/CPR/AED Instructor r.25: valid until" in page
    assert "Red Cross Basic Life Support Instructor r.25: valid until" in page



def test_a_reading_from_before_certificate_ids_is_read_once_more(client, app, dbq, claude):
    _clear(app)
    old = cert()
    old.pop("certificate_number")
    fake = claude({"Instructor certificate": reading(certificates=[old])})
    assert _read(client).get_json()["certificates"][0]["certificate_number"] is None
    calls = len(fake.calls)
    fake2 = claude({"Instructor certificate": reading(certificates=[cert()])})
    assert _read(client).get_json()["certificates"][0]["certificate_number"] == "GRW7AB12"
    assert len(fake2.calls) == 1
    assert _read(client).get_json()["certificates"][0]["certificate_number"] == "GRW7AB12"
    assert len(fake2.calls) == 1                                                   # cached again after that


def test_name_and_id_edits_are_noted_for_staff():
    from app import vendor_checks as vc
    notes = vc.corrections([cert()], [{"title": "FA", "organization": "ARC", "level": "instructor",
                                       "expires": FUTURE, "name": "Morgan Hale-Smith", "number": "XYZ"}])
    assert any("name changed from Morgan Hale to Morgan Hale-Smith" in n for n in notes)
    assert any("certificate ID changed from GRW7AB12 to XYZ" in n for n in notes)
