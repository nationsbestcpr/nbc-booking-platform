"""Airtable sync, Stripe checkout and webhooks, GHL contacts and opportunities.

Every outside call goes through app.integrations.http.transport, which these
tests replace with FakePlatforms: an in-memory Airtable base, Stripe and GHL
sub-account. Nothing leaves the machine.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import random
import re
import string
import time
from datetime import date, timedelta
from urllib.parse import parse_qsl, unquote

import pytest
from sqlalchemy import text

from app import db
from app.integrations import airtable, airtable_sync, checkout, ghl, http, outbox
from tests.conftest import csrf_from
from tests.test_dashboards import text_of, unique_email

WEBHOOK_SECRET = "whsec_test_secret"


def rec_id() -> str:
    return "rec" + "".join(random.choices(string.ascii_letters + string.digits, k=14))


class Res:
    def __init__(self, status: int, body: dict | None = None):
        self.status_code, self._body, self.headers, self.text = status, body, {}, json.dumps(body or {})

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


class FakePlatforms:
    def __init__(self):
        tag = "".join(random.choices(string.ascii_lowercase, k=6))
        self.site_name = f"Harbor Hall {tag}"
        self.metro = f"Tidewater {tag.capitalize()}"           # a new city per test
        self.metro_slug = f"tidewater-{tag}-va"
        self.market = f"TIDEWATER{tag.upper()}"[:12]
        self.day = (date.today() + timedelta(days=400)).isoformat()     # after the demo classes in lists
        self.course_fa, self.course_bls, self.loc = rec_id(), rec_id(), rec_id()
        # Field names and shapes as in the real NBC Master Base (Oct 2026).
        self.schema = {
            "Course Master": ["Converted Course Name", "Course Family", "Delivery Type", "Price", "Companion Price",
                              "Max Seats", "Duration in Minutes", "Companion Duration (min)", "Status",
                              "Concurrent Group Key"],
            "Master Locations": ["Abbreviation", "Name", "Address", "Metro Area", "Time Zone", "Max Student Count",
                                 "Access Code", "Parking", "Status", "Per Class Rate", "Latitude", "Longitude"],
            "Class Schedule": ["Calendar", "Status", "Date", "Start Time", "Abbreviation", "Course Type", "Course NAME",
                               "Instructor Assigned", "ASSIGN INSTRUCTOR (Name)",
                               "Duration in Minutes (from Duration (min))", "Start Date/Time"],
        }
        self.virtual_loc = rec_id()
        self.tables = {
            "Course Master": [
                {"id": self.course_fa, "fields": {"Converted Course Name": "ARC Blended r.25", "Course Family":
                 "FA_CPR_AED", "Delivery Type": "Blended", "Price": 108, "Companion Price": 88, "Max Seats": 12,
                 "Duration in Minutes": 240, "Companion Duration (min)": 210, "Status": "Active",
                 "Concurrent Group Key": "FA_CPR_AED_BL"}},
                {"id": self.course_bls, "fields": {"Converted Course Name": "ARC BLS r.25", "Course Family": "BLS",
                 "Delivery Type": "Blended", "Price": 88, "Max Seats": 9, "Duration in Minutes": 180,
                 "Status": "Active"}},
                {"id": rec_id(), "fields": {"Converted Course Name": "AHA BLS", "Status": "Inactive"}},
            ],
            "Master Locations": [
                {"id": self.loc, "fields": {"Abbreviation": f"HH{tag}", "Name": f"Virginia - {self.metro} - {self.site_name}",
                 "Address": "100 Main St, Suite 2, Norfolk, Virginia, 23510", "Metro Area": f"Virginia - {self.metro}",
                 "Time Zone": "Eastern", "Max Student Count": "14", "Access Code": "4321#",
                 "Parking": "Lot behind the hall", "Status": ["Currently Scheduling"], "Per Class Rate": 50,
                 "Latitude": 36.8508, "Longitude": -76.2859}},
                {"id": self.virtual_loc, "fields": {"Abbreviation": "Zoom", "Name": "VIRTUAL - Zoom",
                 "Metro Area": "VIRTUAL", "Status": ["VIRTUAL"]}},
                {"id": rec_id(), "fields": {"Abbreviation": "Old", "Name": "Somewhere unused",
                 "Metro Area": "Texas - Houston", "Status": ["Inactive"]}},
            ],
            "Class Schedule": [],
        }
        self.calls: list[tuple[str, str, dict]] = []
        self.stripe_sessions: dict[str, dict] = {}
        self.stripe_expired: list[str] = []
        self.stripe_refunds: list[dict] = []
        self.ghl_contacts: dict[str, str] = {}
        self.ghl_opps: dict[str, dict] = {}
        self.ghl_fail_next = 0
        self.ghl_tags: dict[str, list[str]] = {}            # contact id -> tags it has now
        self.ghl_tag_events: list[tuple[str, str]] = []     # every tag added, in order
        self.ghl_contact_values: dict[str, dict] = {}       # contact id -> custom field id -> value
        self.ghl_contact_fields = ["nbc_invite_link", "nbc_booked_by"]
        self.ghl_extra_opportunity_fields: list[str] = []
        self.ghl_created_fields: list[dict] = []           # fields made through the API
        self.ghl_refuse_field_create = False
        self.stripe_refuse_refunds = False
        self.stripe_coupons: dict[str, dict] = {}
        self.stripe_promotion_codes: dict[str, dict] = {}
        self.stripe_invoices: dict[str, dict] = {}          # invoice id -> fields, lines, finalized, sent
        self.ghl_refuse_second_opportunity = False

    def add_class(self, *, status=("Enrollware",), start="9:00 AM", minutes=240, course=None, day=None,
                  location=None) -> str:
        rid = rec_id()
        fields = {"Calendar": "x", "Status": list(status), "Date": day or self.day, "Abbreviation": [location or self.loc],
                  "Course Type": [course or self.course_fa], "Course NAME": "typed name", "Instructor Assigned": True,
                  "ASSIGN INSTRUCTOR (Name)": "Pat Instructor",
                  # the base's formula reads date + time as UTC; the sync must not trust it
                  "Start Date/Time": f"{day or self.day}T09:00:00.000Z"}
        if start:
            fields["Start Time"] = start
        if minutes:
            fields["Duration in Minutes (from Duration (min))"] = minutes
        self.tables["Class Schedule"].append({"id": rid, "fields": fields})
        return rid

    def record(self, rid: str) -> dict:
        return next(r for rows in self.tables.values() for r in rows if r["id"] == rid)

    # transport(method, url, headers=, params=, json=, data=, timeout=)
    def __call__(self, method, url, headers=None, params=None, json=None, data=None, timeout=None):
        self.calls.append((method, url, {"params": params, "json": json, "data": data, "headers": headers}))
        if url.startswith(airtable.API):
            return self._airtable(url[len(airtable.API) + 1:], params)
        if url.startswith("https://api.stripe.com/v1/"):
            return self._stripe(method, url[len("https://api.stripe.com/v1/"):], dict(data or []))
        if url.startswith(ghl.API):
            return self._ghl(method, url[len(ghl.API):], params or {}, json or {})
        raise AssertionError(f"unexpected call {method} {url}")

    def field_ids(self, table: str) -> list[tuple[str, str]]:
        """(field id, name) for each field of a table, as Airtable's base schema gives them. Two fields may
        share a name, as in the real base."""
        return [("fld" + hashlib.md5(f"{table}|{i}".encode()).hexdigest()[:14], name)
                for i, name in enumerate(self.schema[table])]

    def field_id(self, table: str, name: str, nth: int = 0) -> str:
        return [fid for fid, n in self.field_ids(table) if n == name][nth]

    def _by_id(self, table: str, fields: dict, wanted: list[str] | None) -> dict:
        """A record's fields keyed by field id. A value stored under a field id belongs to that field only;
        one stored under a name belongs to the first field with that name."""
        out, seen = {}, set()
        for fid, name in self.field_ids(table):
            first = name not in seen
            seen.add(name)
            if wanted is not None and fid not in wanted:
                continue
            if fid in fields:
                out[fid] = fields[fid]
            elif first and name in fields:
                out[fid] = fields[name]
        return out

    def _airtable(self, path, params):
        if path.startswith("meta/bases/"):
            return Res(200, {"tables": [{"name": t, "fields": [{"id": fid, "name": f, "type": "singleLineText"}
                                                               for fid, f in self.field_ids(t)]}
                                        for t in self.schema]})
        _, table, *rest = path.split("/")
        table = unquote(table)
        if table not in self.tables:
            return Res(404, {"error": "NOT_FOUND"})
        params = list(params or [])
        by_id = ("returnFieldsByFieldId", "true") in params
        if rest:
            try:
                r = self.record(rest[0])
            except StopIteration:
                return Res(404, {"error": "NOT_FOUND"})
            return Res(200, {**r, "fields": self._by_id(table, r["fields"], None)} if by_id else r)
        wanted = [v for k, v in params if k == "fields[]"]
        known = {fid for fid, _ in self.field_ids(table)} | set(self.schema[table])
        unknown = [f for f in wanted if f not in known]
        if unknown:
            return Res(422, {"error": {"type": "UNKNOWN_FIELD_NAME", "message": f"Unknown field name: {unknown[0]}"}})
        shared = [f for f in wanted if self.schema[table].count(f) > 1]
        if shared:   # what Airtable answers when a requested name belongs to two fields
            return Res(422, {"error": {"type": "INVALID_REQUEST_UNKNOWN",
                                       "message": f'There is more than one field named "{shared[0]}".'}})
        if by_id:
            rows = [{"id": r["id"], "createdTime": "2026-10-01T00:00:00.000Z",
                     "fields": self._by_id(table, r["fields"], wanted)} for r in self.tables[table]]
        else:
            rows = [{"id": r["id"], "createdTime": "2026-10-01T00:00:00.000Z",
                     "fields": {k: v for k, v in r["fields"].items() if k in wanted}} for r in self.tables[table]]
        return Res(200, {"records": rows})

    def _stripe(self, method, path, data):
        if path == "checkout/sessions":
            cs_id = "cs_test_" + "".join(random.choices(string.ascii_letters, k=20))
            self.stripe_sessions[cs_id] = data
            return Res(200, {"id": cs_id, "url": f"https://checkout.stripe.test/{cs_id}"})
        m = re.fullmatch(r"checkout/sessions/(cs_\w+)/expire", path)
        if m:
            self.stripe_expired.append(m.group(1))
            return Res(200, {"id": m.group(1), "status": "expired"})
        if path == "customers":
            return Res(200, {"id": "cus_" + "".join(random.choices(string.ascii_letters, k=12)), **data})
        if path == "invoices":
            inv_id = "in_" + "".join(random.choices(string.ascii_letters, k=14))
            self.stripe_invoices[inv_id] = {**data, "lines": [], "finalized": False, "sent": False}
            return Res(200, {"id": inv_id, "status": "draft"})
        if path == "invoiceitems":
            self.stripe_invoices[data["invoice"]]["lines"].append(data)
            return Res(200, {"id": "ii_" + "".join(random.choices(string.ascii_letters, k=12))})
        m = re.fullmatch(r"invoices/(in_\w+)/(finalize|send)", path)
        if m:
            self.stripe_invoices[m.group(1)]["finalized" if m.group(2) == "finalize" else "sent"] = True
            return Res(200, {"id": m.group(1), "status": "open",
                             "hosted_invoice_url": f"https://invoice.stripe.test/{m.group(1)}"})
        if path == "coupons":
            c_id = "co_" + "".join(random.choices(string.ascii_letters, k=10))
            self.stripe_coupons[c_id] = data
            return Res(200, {"id": c_id, **data})
        if path == "promotion_codes":
            p_id = "promo_" + "".join(random.choices(string.ascii_letters, k=10))
            self.stripe_promotion_codes[p_id] = {**data, "active": "true"}
            return Res(200, {"id": p_id, **data})
        m = re.fullmatch(r"promotion_codes/(promo_\w+)", path)
        if m:
            self.stripe_promotion_codes[m.group(1)].update(data)
            return Res(200, {"id": m.group(1), **self.stripe_promotion_codes[m.group(1)]})
        if path == "refunds":
            if self.stripe_refuse_refunds:
                return Res(400, {"error": {"type": "invalid_request_error", "code": "charge_already_refunded",
                                           "message": "Charge has already been refunded."}})
            self.stripe_refunds.append(data)
            return Res(200, {"id": "re_" + "".join(random.choices(string.ascii_letters, k=12))})
        raise AssertionError(path)

    def _ghl(self, method, path, params, body):
        if self.ghl_fail_next:
            self.ghl_fail_next -= 1
            return Res(503, {"message": "Service unavailable"})
        if path == "/opportunities/pipelines":
            return Res(200, {"pipelines": [{"id": "pipe-1", "name": "Community Class", "stages": [
                {"id": "st-pending", "name": "Pending"}, {"id": "st-complete", "name": "Complete"},
                {"id": "st-noshow", "name": "No Show"}, {"id": "st-cancel", "name": "Cancelled"},
                {"id": "st-wait", "name": "Waitlisted"}]}]})
        if path == "/contacts/upsert":
            email = body["email"].lower()
            new = email not in self.ghl_contacts
            self.ghl_contacts.setdefault(email, "ct-" + "".join(random.choices(string.ascii_lowercase, k=10)))
            return Res(200 if not new else 201, {"new": new, "contact": {"id": self.ghl_contacts[email]}})
        if path == "/opportunities/search":
            return Res(200, {"opportunities": [{"id": k, **v} for k, v in self.ghl_opps.items()
                                               if v["contactId"] == params.get("contact_id")]})
        if re.fullmatch(r"/locations/[^/]+/customFields", path) and method == "POST":
            if self.ghl_refuse_field_create:
                return Res(403, {"message": "The token is not authorized for this scope."})
            model, name = body["model"], body["name"]
            key = f"{model}.{re.sub(r'[^a-z0-9]+', '_', name.lower()).strip('_')}"
            field = {"id": f"cf-new-{len(self.ghl_created_fields)}", "fieldKey": key, "name": name,
                     "dataType": body["dataType"], "model": model}
            self.ghl_created_fields.append(field)
            return Res(201, {"customField": field})
        if re.fullmatch(r"/locations/[^/]+/customFields", path):
            made = [f for f in self.ghl_created_fields if f["model"] == params.get("model", "opportunity")]
            if params.get("model") == "contact":
                return Res(200, {"customFields": [{"id": f"cf-contact-{k}", "fieldKey": f"contact.{k}", "name": k}
                                                  for k in self.ghl_contact_fields] + made})
            return Res(200, {"customFields": [{"id": f"cf-{k}", "fieldKey": f"opportunity.{k}", "name": k}
                                              for k in ("class_id", "course", "course_date", "course_location",
                                                        "reg_type", "order_total", "shipping", "booked_by",
                                                        "booked_by_email", "booking_type", "addons",
                                                        *self.ghl_extra_opportunity_fields)] + made})
        m = re.fullmatch(r"/contacts/(ct-\w+)/tags", path)
        if m:
            tags = self.ghl_tags.setdefault(m.group(1), [])
            for t in body["tags"]:
                if method == "POST":
                    tags.append(t)
                    self.ghl_tag_events.append((m.group(1), t))
                elif t in tags:
                    tags.remove(t)
            return Res(200, {"tags": tags})
        m = re.fullmatch(r"/contacts/(ct-\w+)", path)
        if m and method == "PUT":
            fields = self.ghl_contact_values.setdefault(m.group(1), {})
            fields.update({f["id"]: f["field_value"] for f in body.get("customFields") or []})
            return Res(200, {"contact": {"id": m.group(1)}})
        if path == "/opportunities/" and method == "POST":
            if self.ghl_refuse_second_opportunity and any(o["contactId"] == body["contactId"]
                                                          for o in self.ghl_opps.values()):
                return Res(400, {"message": "Can not create duplicate opportunity for the contact."})
            oid = "op-" + "".join(random.choices(string.ascii_lowercase, k=10))
            self.ghl_opps[oid] = dict(body)
            return Res(201, {"opportunity": {"id": oid}})
        m = re.fullmatch(r"/opportunities/(op-\w+)", path)
        if m and method == "PUT":
            self.ghl_opps[m.group(1)].update(body)
            return Res(200, {"opportunity": {"id": m.group(1)}})
        raise AssertionError(path)


@pytest.fixture()
def fake(monkeypatch):
    platforms = FakePlatforms()
    monkeypatch.setattr(http, "transport", platforms)
    monkeypatch.setattr(airtable, "MIN_SECONDS_BETWEEN_CALLS", 0)
    for k, v in {"AIRTABLE_TOKEN": "pat-test", "AIRTABLE_BASE_ID": "appTESTBASE000001",
                 "STRIPE_SECRET_KEY": "sk_test_123", "STRIPE_WEBHOOK_SECRET": WEBHOOK_SECRET,
                 "GHL_API_TOKEN": "pit-test", "GHL_LOCATION_ID": "loc-test"}.items():
        monkeypatch.setenv(k, v)
    return platforms


@pytest.fixture(autouse=True)
def leave_ledgers_as_found(app):
    """Runs, problems and queued jobs made by a test don't leak into the dashboard tests."""
    with app.app_context():
        with db.engine().connect() as conn:
            started = conn.execute(text("SELECT now()")).scalar()
    yield
    with app.app_context(), db.transaction() as conn:
        conn.execute(text("UPDATE integration_issues SET resolved_at = now() WHERE first_seen_at >= :t "
                          "AND resolved_at IS NULL"), {"t": started})
        conn.execute(text("UPDATE integration_issues SET run_id = NULL WHERE run_id IN "
                          "(SELECT id FROM integration_runs WHERE started_at >= :t)"), {"t": started})
        conn.execute(text("DELETE FROM integration_runs WHERE started_at >= :t"), {"t": started})
        conn.execute(text("UPDATE outbox_jobs SET status = 'cancelled' WHERE created_at >= :t "
                          "AND status NOT IN ('succeeded', 'cancelled')"), {"t": started})
        conn.execute(text("UPDATE sessions SET is_published = false WHERE created_at >= :t"), {"t": started})


@pytest.fixture()
def q(app):
    def _q(sql: str, **params):
        with app.app_context():
            with db.engine().connect() as conn:
                return [dict(r) for r in conn.execute(text(sql), params).mappings()]
    return _q


@pytest.fixture()
def run_sync(app):
    def _run(**kw):
        with app.app_context():
            return airtable_sync.run("manual", **kw)
    return _run


def session_for(q, record_id: str) -> dict:
    rows = q("""SELECT s.* FROM sessions s JOIN session_airtable_records r ON r.session_id = s.id
                 WHERE r.airtable_record_id = :r""", r=record_id)
    return rows[0] if rows else None


def stripe_post(client, event: dict, secret: str = WEBHOOK_SECRET):
    body = json.dumps(event).encode()
    ts = int(time.time())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return client.post("/webhooks/stripe", data=body, headers={"Stripe-Signature": f"t={ts},v1={sig}",
                                                                "Content-Type": "application/json"})


def completed_event(cs_id: str, subtotal: int, discount: int = 0, *, livemode: bool = False) -> dict:
    return {"id": "evt_" + "".join(random.choices(string.ascii_letters, k=16)), "type": "checkout.session.completed",
            "livemode": livemode, "data": {"object": {
                "id": cs_id, "object": "checkout.session", "payment_status": "paid", "livemode": livemode,
                "amount_subtotal": subtotal, "amount_total": subtotal - discount,
                "total_details": {"amount_discount": discount, "amount_tax": 0},
                "payment_intent": "pi_" + "".join(random.choices(string.ascii_letters, k=16)), "customer": None}}}


# --- Airtable ---------------------------------------------------------------------------

def test_sync_creates_city_site_products_and_classes(fake, run_sync, q):
    fa = fake.add_class()
    bls = fake.add_class(course=fake.course_bls, start="2:00 PM", minutes=None)
    online = fake.add_class(location=fake.virtual_loc, start="6pm")
    planning = fake.add_class(status=("Scheduled",), start="10:00 AM")
    broken = fake.add_class(start=None)

    stats = run_sync()
    assert stats["status"] == "partial"
    # 0033: the Virtual location is read now; an in-person course there is a problem to fix, not a skip
    assert stats["classes_created"] == 2 and stats["classes_skipped"] == 2 and stats["problems"] == 2

    city = q("SELECT * FROM metros WHERE slug = :s", s=fake.metro_slug)[0]
    assert city["booking_system"] == "enrollware" and city["time_zone"] == "America/New_York"
    site = q("SELECT * FROM sites WHERE name = :n", n=fake.site_name)[0]
    assert (site["address_line1"], site["address_line2"], site["city"], site["state_code"], site["postal_code"]) == \
        ("100 Main St", "Suite 2", "Norfolk", "VA", "23510")
    assert q("SELECT access_code FROM site_private_details WHERE site_id = :s", s=site["id"])[0]["access_code"] == "4321#"

    s = session_for(q, fa)
    assert s["is_published"] and s["status"] == "scheduled" and s["capacity"] == 12
    assert s["room_max_student_count"] == 14 and s["airtable_lead_instructor"] == "Pat Instructor"
    local = q("SELECT to_char(starts_at AT TIME ZONE 'America/New_York', 'HH24:MI') AS t, "
              "to_char(ends_at AT TIME ZONE 'America/New_York', 'HH24:MI') AS e FROM sessions WHERE id = :i", i=s["id"])[0]
    assert (local["t"], local["e"]) == ("09:00", "13:00")
    prices = {r["short_name"]: r["price_cents"] for r in q("""
        SELECT p.short_name, sp.price_cents FROM session_products sp JOIN products p ON p.id = sp.product_id
         WHERE sp.session_id = :s""", s=s["id"])}
    assert prices == {"A&P": 10800, "Adult": 8800}
    assert session_for(q, bls)["capacity"] == 9
    assert session_for(q, planning) is None and session_for(q, broken) is None and session_for(q, online) is None
    bls_times = q("SELECT ends_at - starts_at AS d FROM sessions WHERE id = :i", i=session_for(q, bls)["id"])[0]
    assert bls_times["d"] == timedelta(minutes=180)                 # the course's own length
    assert not q("SELECT 1 FROM sites WHERE name = 'Somewhere unused'")  # only locations classes use
    issue = q("SELECT * FROM integration_issues WHERE external_ref = :r AND resolved_at IS NULL", r=broken)[0]
    assert issue["code"] == "CLASS_NO_START" and "start time" in issue["message"]
    issue = q("SELECT * FROM integration_issues WHERE external_ref = :r AND resolved_at IS NULL", r=online)[0]
    assert issue["code"] == "CLASS_VIRTUAL_MISMATCH" and "virtual course" in issue["message"]
    # Airtable is only ever read.
    assert {c[0] for c in fake.calls if c[1].startswith(airtable.API)} == {"GET"}
    # Rental fees are never requested from Airtable.
    assert all("Per Class Rate" not in str(c[2]["params"]) for c in fake.calls)


def test_sync_brings_in_virtual_classes_as_one_session_with_three_courses(fake, run_sync, q):
    """0033 (Bre, 12/29): Airtable has each virtual class as three rows (A&P, Adult, First Aid Only) at the Virtual
    location. They become one online session selling all three from the same seats, ending with the longest."""
    ap, adult, fao = rec_id(), rec_id(), rec_id()
    for rid, name, minutes, seats in ((ap, "V-A&P r.25", 120, 6), (adult, "V-A r.25", 105, 0), (fao, "V-FAo r.25", 75, 0)):
        fake.tables["Course Master"].append({"id": rid, "fields": {
            "Converted Course Name": name, "Course Family": "FA_CPR_AED", "Delivery Type": "Blended", "Price": 50,
            "Max Seats": seats, "Duration in Minutes": minutes, "Status": "Active", "Concurrent Group Key": "FA_CPR_AED_BL"}})
    rows = [fake.add_class(location=fake.virtual_loc, course=c, start="6:00 PM", minutes=m)
            for c, m in ((ap, 120), (adult, 105), (fao, 75))]
    stats = run_sync()
    assert stats["classes_created"] == 3, stats
    sessions = {session_for(q, r)["id"] for r in rows}
    assert len(sessions) == 1
    s = session_for(q, rows[0])
    assert s["delivery_mode"] == "virtual" and s["capacity"] == 6 and s["waitlist_limit"] == 0
    site = q("SELECT * FROM sites WHERE id = :i", i=s["site_id"])[0]
    assert site["is_virtual"] and site["name"] == "Virtual (Zoom)" and site["airtable_record_id"] == fake.virtual_loc
    assert q("SELECT ends_at - starts_at AS d FROM sessions WHERE id = :i", i=s["id"])[0]["d"] == timedelta(minutes=120)
    offered = {r["short_name"]: (r["name"], r["price_cents"]) for r in q("""
        SELECT p.short_name, p.name, sp.price_cents FROM session_products sp JOIN products p ON p.id = sp.product_id
         WHERE sp.session_id = :s""", s=s["id"])}
    assert offered == {"A&P": ("Adult & Pediatric First Aid/CPR/AED – Virtual", 5000),
                       "Adult": ("Adult First Aid/CPR/AED – Virtual", 5000),
                       "First Aid": ("First Aid Only – Virtual", 5000)}
    # Two virtual classes may run at the same time (each instructor has their own Zoom).
    other = fake.add_class(location=fake.virtual_loc, course=ap, start="6:30 PM", minutes=120)
    run_sync()
    second = session_for(q, other)
    assert second and second["id"] != s["id"] and second["room_id"] == s["room_id"]


def test_sync_follows_changes_in_airtable(fake, run_sync, q):
    fa = fake.add_class()
    other = fake.add_class(start="2:00 PM")
    run_sync()
    assert run_sync()["classes_unchanged"] == 2

    fake.record(fa)["fields"]["Start Time"] = "10:00 AM"
    fake.record(other)["fields"]["Status"] = ["Approved", "Enrollware", "CANCELLED - Weather"]
    stats = run_sync()
    assert stats["classes_updated"] == 2
    moved = session_for(q, fa)
    assert moved["previous_starts_at"] is not None and moved["rescheduled_at"] is not None
    cancelled = session_for(q, other)
    assert cancelled["status"] == "cancelled" and not cancelled["is_published"]

    fake.record(fa)["fields"]["Status"] = ["Approved", "Send POC Cancellation"]   # Enrollware off: off sale, not cancelled
    run_sync()
    assert not session_for(q, fa)["is_published"] and session_for(q, fa)["status"] == "scheduled"
    fake.record(fa)["fields"]["Status"] = ["Approved", "Enrollware"]
    run_sync()
    assert session_for(q, fa)["is_published"]

    fake.tables["Class Schedule"].remove(fake.record(fa))        # row deleted in Airtable
    assert run_sync()["classes_removed"] == 1
    assert not session_for(q, fa)["is_published"]


def test_two_rows_at_one_time_share_one_class(fake, run_sync, q):
    a = fake.add_class()
    b = fake.add_class()          # the same site, course family and start
    run_sync()
    assert session_for(q, a)["id"] == session_for(q, b)["id"]


def test_a_cancelled_companion_row_only_stops_its_course(fake, run_sync, q):
    a = fake.add_class()
    b = fake.add_class()
    fake.record(b)["fields"]["Course Type"] = [fake.course_fa]
    run_sync()
    sid = session_for(q, a)["id"]
    fake.record(b)["fields"]["Status"] = ["Cancelled"]
    run_sync()
    s = session_for(q, a)
    assert s["status"] == "scheduled" and s["is_published"]
    fake.record(a)["fields"]["Status"] = ["Cancelled"]
    run_sync()
    assert session_for(q, a)["status"] == "cancelled" and session_for(q, b)["id"] == sid


def test_rows_of_one_class_that_disagree_are_flagged_not_flipped(fake, run_sync, q):
    a = fake.add_class()
    b = fake.add_class()
    run_sync()
    before = session_for(q, a)["starts_at"]
    fake.record(b)["fields"]["Start Time"] = "10:00 AM"
    stats = run_sync()
    assert stats["problems"] == 2 and session_for(q, a)["starts_at"] == before
    assert q("""SELECT count(*) AS n FROM integration_issues WHERE code = 'CLASS_ROWS_DISAGREE'
                 AND external_ref IN (:a, :b) AND resolved_at IS NULL""", a=a, b=b)[0]["n"] == 2
    fake.record(a)["fields"]["Start Time"] = "10:00 AM"
    run_sync()
    assert session_for(q, a)["starts_at"] != before


def test_missing_required_field_stops_the_sync_with_a_clear_problem(fake, run_sync, q):
    fake.schema["Class Schedule"].remove("Status")
    stats = run_sync()
    assert stats["status"] == "failed"
    issue = q("""SELECT * FROM integration_issues WHERE code = 'MISSING_FIELD' AND external_ref = 'table:Class Schedule'
                  AND resolved_at IS NULL""")[0]
    assert "Status" in issue["message"]
    fake.schema["Class Schedule"].append("Status")
    assert run_sync()["status"] in ("succeeded", "partial")
    assert not q("""SELECT 1 FROM integration_issues WHERE code = 'MISSING_FIELD'
                     AND external_ref = 'table:Class Schedule' AND resolved_at IS NULL""")


def test_value_parsers():
    assert airtable_sync.parse_clock("9:30 am").strftime("%H:%M") == "09:30"
    assert airtable_sync.parse_clock("1 PM").strftime("%H:%M") == "13:00"
    assert airtable_sync.parse_clock("13:15").strftime("%H:%M") == "13:15"
    assert airtable_sync.parse_clock(32400).strftime("%H:%M") == "09:00"
    for raw, want in (("9am", "09:00"), ("4:30p", "16:30"), ("1:00:00 PM", "13:00"), ("15:00:00", "15:00"),
                      ("8a-4p", "08:00"), ("12:30", "12:30"), ("12pm", "12:00"), ("12:15 AM", "00:15")):
        assert airtable_sync.parse_clock(raw).strftime("%H:%M") == want, raw
    for raw in ("NOT Available", "4th of July", "10", "Weeknights", "13pm"):
        assert airtable_sync.parse_clock(raw) is None, raw
    assert airtable_sync.parse_metro("Virginia - Richmond") == ("Richmond", "VA")
    assert airtable_sync.parse_metro("Texas - DFW") == ("DFW", "TX")
    assert airtable_sync.parse_metro("Richmond, VA") == ("Richmond", "VA")
    assert airtable_sync.time_zone("Central", None) == "America/Chicago"
    assert airtable_sync.time_zone("America/Denver", None) == "America/Denver"
    assert airtable_sync.time_zone(None, "TX") == "America/Chicago"
    parts = airtable_sync.parse_address("2000 Ridge Rd, Henrico, VA 23229, USA")
    assert (parts["line1"], parts["city"], parts["state"], parts["zip"]) == ("2000 Ridge Rd", "Henrico", "VA", "23229")
    parts = airtable_sync.parse_address("491 West Valley Ridge Boulevard, Lewisville, Texas, 75057")   # the base's style
    assert (parts["line1"], parts["city"], parts["state"], parts["zip"]) == \
        ("491 West Valley Ridge Boulevard", "Lewisville", "TX", "75057")


# --- Booking, Stripe and GHL --------------------------------------------------------------

@pytest.fixture()
def on_sale(fake, run_sync, q, client, sign_in, app):
    """A synced class in a city switched to booking here (through the Locations page)."""
    rid = fake.add_class()
    run_sync()
    city = q("SELECT id FROM metros WHERE slug = :s", s=fake.metro_slug)[0]
    sign_in("admin@example.test")
    token = csrf_from(client, "/admin/locations")
    res = client.post(f"/admin/locations/{city['id']}/booking", data={"booking_system": "engine", "csrf_token": token})
    assert res.status_code == 302
    with client.session_transaction() as sess:
        sess.clear()
    return session_for(q, rid)


def signed_in_as(client, email: str) -> None:
    """Booking needs an account: sign up (or back in) with this email, as a customer would."""
    with client.session_transaction() as sess:
        sess.clear()
    res = client.post("/create-account", data={"csrf_token": csrf_from(client, "/create-account"),
                                               "first_name": "Dana", "last_name": "Buyer", "email": email,
                                               "password": "long-enough-1", "intent": "student"})
    if res.status_code != 302:          # already has an account from an earlier booking
        client.post("/sign-in", data={"csrf_token": csrf_from(client, "/sign-in"), "email": email,
                                      "password": "long-enough-1"})


def on_sale_product(client, s) -> str:
    page = client.get(f"/book/{s['public_id']}").get_data(as_text=True)
    return re.search(r'name="product_id" value="(\d+)" checked', page).group(1)


def book(client, s, seats=2, *, buyer_email=None, others=None, product=None):
    signed_in_as(client, buyer_email or unique_email("buyer"))
    path = f"/book/{s['public_id']}?seats={seats}" + ("&as=business" if seats > 1 else "")
    if product is None:
        page = client.get(path)
        product = re.search(r'name="product_id" value="(\d+)" checked', page.get_data(as_text=True)).group(1)
    data = {"csrf_token": csrf_from(client, path), "seats": seats, "product_id": product,
            "buyer_first_name": "Dana", "buyer_last_name": "Buyer", "buyer_phone": "(757) 555-0100", "mail_line1": "100 Main St", "mail_city": "Richmond", "mail_state": "VA", "mail_zip": "23219", "buyer_attends": "yes",
            "agree_terms": "yes", "agree_online": "yes", "a0_dob": "1990-04-02",
            # 0039: more than one seat is a business booking
            "booking_type": "business" if seats > 1 else "individual", "business_name": "Dana's Daycare",
            "business_employees": "1-10"}
    for i, email in enumerate(others or [unique_email("guest") for _ in range(seats - 1)], start=1):
        data.update({f"a{i}_first": f"Guest{i}", f"a{i}_last": "Person", f"a{i}_email": email,
                     f"a{i}_dob": "1991-05-03", f"a{i}_phone": f"(757) 555-01{i:02d}"})
    return client.post(f"/book/{s['public_id']}", data=data)


def order_of(q, cs_id: str) -> dict:
    return q("""SELECT o.* FROM orders o JOIN checkout_sessions c ON c.order_id = o.id
                 WHERE c.stripe_checkout_session_id = :c""", c=cs_id)[0]


def test_book_pay_and_sync_to_ghl(fake, on_sale, client, q, app):
    s = on_sale
    res = book(client, s, seats=2)
    assert res.status_code == 303 and res.headers["Location"].startswith("https://checkout.stripe.test/")
    cs_id = res.headers["Location"].rsplit("/", 1)[1]
    sent = fake.stripe_sessions[cs_id]
    assert sent["line_items[0][quantity]"] == "2" and sent["line_items[0][price_data][unit_amount]"] == "10800"
    assert sent["allow_promotion_codes"] == "true"
    order = order_of(q, cs_id)
    assert order["status"] == "open" and order["subtotal_cents"] == 21600 and not order["livemode"]
    assert q("SELECT held_seats FROM session_availability WHERE session_id = :s", s=s["id"])[0]["held_seats"] == 2

    assert stripe_post(client, completed_event(cs_id, 21600, discount=1000), secret="wrong").status_code == 400
    event = completed_event(cs_id, 21600, discount=1000)
    res = stripe_post(client, event)
    assert res.status_code == 200 and res.get_json()["result"] == "processed"
    assert stripe_post(client, event).get_json()["duplicate"] is True

    order = order_of(q, cs_id)
    assert order["status"] == "paid" and order["total_cents"] == 20600 and order["discount_cents"] == 1000
    regs = q("SELECT * FROM registrations WHERE order_id = :o ORDER BY id", o=order["id"])
    assert [r["status"] for r in regs] == ["confirmed", "confirmed"]
    assert [r["amount_paid_cents"] for r in regs] == [10300, 10300]
    avail = q("SELECT held_seats, sold_seats FROM session_availability WHERE session_id = :s", s=s["id"])[0]
    assert (avail["held_seats"], avail["sold_seats"]) == (0, 2)
    assert q("SELECT amount_cents FROM payments WHERE order_id = :o", o=order["id"])[0]["amount_cents"] == 20600
    assert "You're Booked" in text_of(client.get(f"/book/done?order={order['public_id']}"))

    with app.app_context():
        assert outbox.run_due(targets=["ghl"])["succeeded"] >= 2
    regs = q("SELECT * FROM registrations WHERE order_id = :o ORDER BY id", o=order["id"])
    opps = [fake.ghl_opps[r["ghl_opportunity_id"]] for r in regs]
    local_day = q("SELECT local_date FROM sessions WHERE id = :s", s=s["id"])[0]["local_date"]
    assert all(o["pipelineStageId"] == "st-pending" and o["pipelineId"] == "pipe-1" for o in opps)
    assert opps[0]["name"] == f"{local_day.isoformat()} | AP-BLENDED | {fake.market}-Norfolk"
    assert opps[0]["monetaryValue"] == 103.0
    assert {r["ghl_stage_pushed"] for r in regs} == {"Pending"} and all(r["reg_type"] == "new" for r in regs)
    assert all(q("SELECT ghl_contact_id FROM people WHERE id = :p", p=r["person_id"])[0]["ghl_contact_id"] for r in regs)

    # Running it again never makes a second opportunity.
    before = len(fake.ghl_opps)
    with app.app_context():
        ghl.sync_registration({"payload": {"registration_id": regs[0]["id"]}})
    assert len(fake.ghl_opps) == before


def test_ghl_outage_is_retried_then_succeeds(fake, on_sale, client, q, app):
    res = book(client, on_sale, seats=1)
    cs_id = res.headers["Location"].rsplit("/", 1)[1]
    stripe_post(client, completed_event(cs_id, 10800))
    fake.ghl_fail_next = 99
    with app.app_context():
        outbox.run_due(targets=["ghl"])
    job = q("""SELECT * FROM outbox_jobs WHERE target = 'ghl' AND entity_id =
                 (SELECT r.id FROM registrations r JOIN checkout_sessions c ON c.order_id = r.order_id
                   WHERE c.stripe_checkout_session_id = :c)""", c=cs_id)[0]
    assert job["status"] == "failed" and "503" in job["last_error"]
    fake.ghl_fail_next = 0
    with app.app_context(), db.transaction() as conn:
        outbox.retry(conn, job["id"]) or conn.execute(text("UPDATE outbox_jobs SET run_after = now() WHERE id = :i"),
                                                       {"i": job["id"]})
    with app.app_context():
        outbox.run_due(targets=["ghl"])
    assert q("SELECT status FROM outbox_jobs WHERE id = :i", i=job["id"])[0]["status"] == "succeeded"


def test_unpaid_hold_expires_and_late_payment_is_refunded(fake, on_sale, client, q, app):
    s = on_sale
    late = book(client, s, seats=1).headers["Location"].rsplit("/", 1)[1]
    with app.app_context(), db.transaction() as conn:
        conn.execute(text("""UPDATE seat_holds SET expires_at = now() - interval '1 minute'
                              WHERE order_id = (SELECT order_id FROM checkout_sessions
                                                 WHERE stripe_checkout_session_id = :c)"""), {"c": late})
    with app.app_context():
        assert checkout.expire_holds() >= 1
        outbox.run_due(targets=["stripe"])
    assert late in fake.stripe_expired
    assert order_of(q, late)["status"] == "expired"

    # Fill the class, then the late payment arrives: no seat, so it's refunded.
    sold = q("SELECT seats_left FROM session_availability WHERE session_id = :s", s=s["id"])[0]["seats_left"]
    with app.app_context(), db.transaction() as conn:
        conn.execute(text("UPDATE sessions SET capacity = capacity - :n WHERE id = :s"), {"n": sold, "s": s["id"]})
    assert stripe_post(client, completed_event(late, 10800)).status_code == 200
    order = order_of(q, late)
    assert q("SELECT count(*) AS n FROM registrations WHERE order_id = :o AND status = 'confirmed'",
             o=order["id"])[0]["n"] == 0
    assert q("SELECT code FROM integration_issues WHERE external_ref = :c", c=late)[0]["code"] == "PAID_AFTER_HOLD_LAPSED"
    with app.app_context():
        outbox.run_due(targets=["stripe"])
    assert fake.stripe_refunds and fake.stripe_refunds[-1]["amount"] == "10800"
    assert order_of(q, late)["status"] == "refunded"
    assert "Was Taken" in text_of(client.get(f"/book/done?order={order['public_id']}"))


def test_payment_after_class_start_is_refunded_and_a_refused_refund_is_flagged(fake, on_sale, client, q, app):
    cs = book(client, on_sale, seats=1).headers["Location"].rsplit("/", 1)[1]
    with app.app_context(), db.transaction() as conn:
        conn.execute(text("""UPDATE sessions SET starts_at = now() - interval '1 hour', ends_at = now() + interval '2 hours'
                              WHERE id = :s"""), {"s": on_sale["id"]})
    stripe_post(client, completed_event(cs, 10800))
    order = order_of(q, cs)
    assert q("SELECT count(*) AS n FROM registrations WHERE order_id = :o AND status = 'confirmed'",
             o=order["id"])[0]["n"] == 0
    fake.stripe_refuse_refunds = True
    with app.app_context():
        outbox.run_due(targets=["stripe"])
    refund = q("SELECT * FROM refunds WHERE order_id = :o", o=order["id"])[0]
    assert refund["status"] == "failed" and "already been refunded" in refund["failure_reason"]
    assert q("SELECT severity FROM integration_issues WHERE external_ref = :r AND resolved_at IS NULL",
             r=f"refund:{refund['id']}")[0]["severity"] == "error"


def test_rebooking_a_class_gets_its_own_opportunity(fake, on_sale, client, q, app):
    email = unique_email("again")
    first = book(client, on_sale, seats=1, buyer_email=email).headers["Location"].rsplit("/", 1)[1]
    stripe_post(client, completed_event(first, 10800))
    with app.app_context():
        outbox.run_due(targets=["ghl"])
    old = q("SELECT r.* FROM registrations r JOIN checkout_sessions c ON c.order_id = r.order_id "
            "WHERE c.stripe_checkout_session_id = :c", c=first)[0]
    with app.app_context(), db.transaction() as conn:
        conn.execute(text("""UPDATE registrations SET status = 'cancelled', cancelled_at = now(),
                                    cancel_reason_code = 'customer_request' WHERE id = :r"""), {"r": old["id"]})
    second = book(client, on_sale, seats=1, buyer_email=email).headers["Location"].rsplit("/", 1)[1]
    stripe_post(client, completed_event(second, 10800))
    with app.app_context():
        outbox.run_due(targets=["ghl"])
    new = q("SELECT r.* FROM registrations r JOIN checkout_sessions c ON c.order_id = r.order_id "
            "WHERE c.stripe_checkout_session_id = :c", c=second)[0]
    assert new["ghl_opportunity_id"] and new["ghl_opportunity_id"] != old["ghl_opportunity_id"]
    assert new["reg_type"] == "existing"


def test_late_payment_is_kept_when_a_seat_is_free(fake, on_sale, client, q, app):
    cs = book(client, on_sale, seats=1).headers["Location"].rsplit("/", 1)[1]
    with app.app_context(), db.transaction() as conn:
        conn.execute(text("""UPDATE seat_holds SET expires_at = now() - interval '1 minute'
                              WHERE order_id = (SELECT order_id FROM checkout_sessions
                                                 WHERE stripe_checkout_session_id = :c)"""), {"c": cs})
    with app.app_context():
        checkout.expire_holds()
    stripe_post(client, completed_event(cs, 10800))
    assert order_of(q, cs)["status"] == "paid"


def test_leaving_stripe_frees_the_seats_at_once(fake, on_sale, client, q, app):
    cs = book(client, on_sale, seats=3).headers["Location"].rsplit("/", 1)[1]
    order = order_of(q, cs)
    page = client.get(f"/book/cancelled?order={order['public_id']}")
    assert page.status_code == 200 and "Wasn't Finished" in text_of(page)
    assert order_of(q, cs)["status"] == "cancelled"
    with app.app_context():
        outbox.run_due(targets=["stripe"])
    assert cs in fake.stripe_expired


def test_booking_refuses_more_seats_than_left_and_duplicate_emails(fake, on_sale, client, q):
    same = unique_email("dup")
    res = book(client, on_sale, seats=2, buyer_email=same, others=[same])
    assert res.status_code == 400 and "own email" in text_of(res)
    page = client.get(f"/book/{on_sale['public_id']}").get_data(as_text=True)
    product = re.search(r'name="product_id" value="(\d+)" checked', page).group(1)
    with client.application.app_context(), db.transaction() as conn:
        conn.execute(text("UPDATE sessions SET capacity = 1 WHERE id = :s"), {"s": on_sale["id"]})
    assert book(client, on_sale, seats=1, product=product).status_code == 303
    # Someone else had the form open: their booking is refused, nothing is held.
    res = book(client, on_sale, seats=1, product=product)
    assert res.status_code == 400 and "filled up" in text_of(res), text_of(res)[-1500:]
    assert "Class full" in text_of(client.get(f"/book/{on_sale['public_id']}"))


def test_live_stripe_key_is_refused_outside_production(fake, on_sale, client, monkeypatch):
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_live_123")
    page = text_of(client.get(f"/book/{on_sale['public_id']}"))
    assert "Online booking opens soon" in page and "Continue to payment" not in page


def test_enrollware_cities_are_not_bookable(fake, run_sync, q, client):
    rid = fake.add_class()
    run_sync()
    assert q("SELECT booking_system FROM metros WHERE slug = :s", s=fake.metro_slug)[0]["booking_system"] == "enrollware"
    s = session_for(q, rid)
    page = text_of(client.get(f"/book/{s['public_id']}"))
    assert "Not on sale" in page and "Continue to payment" not in page


# --- Dashboard ---------------------------------------------------------------------------

def test_integrations_page_shows_status_and_actions(fake, run_sync, client, sign_in, app):
    fake.add_class()
    run_sync()
    sign_in("admin@example.test")
    page = text_of(client.get("/admin/integrations"))
    for words in ("Sync now", "Check Airtable fields", "pipeline stages", "Test", "/webhooks/stripe",
                  "Not synced yet"):
        assert words in page
    fields = text_of(client.get("/admin/integrations/airtable/fields"))
    assert "“Abbreviation”" in fields and "“Course Type”" in fields and "Ready" in fields

    token = csrf_from(client, "/admin/integrations")
    res = client.post("/admin/integrations/ghl/stages", data={"csrf_token": token})
    assert res.status_code == 302
    assert "Pending" in text_of(client.get("/admin/integrations"))
    res = client.post("/admin/integrations/airtable/sync", data={"csrf_token": token}, follow_redirects=True)
    assert "Airtable synced" in text_of(res)


def test_airtable_button_syncs_one_class(fake, run_sync, client, sign_in, q):
    rid = fake.add_class()
    run_sync()
    fake.record(rid)["fields"]["Start Time"] = "11:00 AM"
    client.get("/sign-out")
    assert client.get(f"/admin/sync?record={rid}").status_code == 302      # sign-in first
    sign_in("admin@example.test")
    res = client.get(f"/admin/sync?record={rid}")
    assert res.status_code == 302 and f"/admin/classes/{session_for(q, rid)['id']}" in res.headers["Location"]
    assert session_for(q, rid)["previous_starts_at"] is not None


def test_sync_buttons_need_their_permission(fake, client, sign_in):
    sign_in("marcus.hale@example.test")         # customer service: no Integrations page, can't run the sync
    assert client.get("/admin/integrations").status_code == 403
    assert client.get(f"/admin/sync?record={rec_id()}").status_code == 403
    sign_in("admin@example.test")
    assert client.get("/admin/integrations").status_code == 200


def test_ghl_custom_field_ids_are_edited_in_business_settings(fake, on_sale, client, sign_in, q, app):
    sign_in("admin@example.test")
    token = csrf_from(client, "/admin/settings")
    bad = client.post("/admin/settings", data={"csrf_token": token, "key": "ghl_custom_field_ids",
                                               "value": '{"colour": "x"}'}, follow_redirects=True)
    assert "Nothing was changed" in text_of(bad)
    try:
        client.post("/admin/settings", data={"csrf_token": token, "key": "ghl_custom_field_ids",
                                             "value": '{"session_id": "cf-session", "site": "cf-site"}'})
        with client.session_transaction() as sess:
            sess.clear()
        cs = book(client, on_sale, seats=1).headers["Location"].rsplit("/", 1)[1]
        stripe_post(client, completed_event(cs, 10800))
        with app.app_context():
            outbox.run_due(targets=["ghl"])
        opp = list(fake.ghl_opps.values())[-1]
        fields = {f["id"]: f["field_value"] for f in opp["customFields"]}
        assert fields == {"cf-session": str(on_sale["public_id"]), "cf-site": fake.site_name}
    finally:
        with app.app_context(), db.transaction() as conn:
            conn.execute(text("UPDATE app_settings SET value = '{}' WHERE key = 'ghl_custom_field_ids'"))


def test_hold_expiry_skips_an_order_the_webhook_is_confirming(fake, on_sale, client, q, app):
    cs = book(client, on_sale, seats=1).headers["Location"].rsplit("/", 1)[1]
    with app.app_context(), db.transaction() as conn:
        conn.execute(text("""UPDATE seat_holds SET expires_at = now() - interval '1 minute'
                              WHERE order_id = (SELECT order_id FROM checkout_sessions
                                                 WHERE stripe_checkout_session_id = :c)"""), {"c": cs})
    with app.app_context():
        with db.transaction() as webhook:            # the webhook holds the order, mid-confirmation
            assert checkout._find(webhook, cs)["order_status"] == "open"
            assert checkout.expire_holds() == 0         # skipped, not deadlocked
        assert checkout.expire_holds() == 1             # next pass, once the webhook is done


def test_worker_start_does_the_setup_by_itself(fake, app, q):
    from app.integrations import worker
    fake.add_class()
    with app.app_context(), db.transaction() as conn:
        conn.execute(text("DELETE FROM ghl_stage_map"))
        # Earlier tests' syncs are recent; a fresh publish has none (or old ones).
        conn.execute(text("UPDATE integration_runs SET started_at = started_at - interval '1 day' "
                          "WHERE kind = 'airtable_sync'"))
    with app.app_context():
        done = worker.on_start()
    try:
        assert done["ghl_stages"] == "loaded" and done["airtable"] in ("succeeded", "partial")
        assert done["ghl_fields"].startswith("loaded, none for")          # some keys aren't in this layout
        assert {r["internal_state"] for r in q("SELECT internal_state FROM ghl_stage_map")} >= {"booked", "cancelled"}
        ids = q("SELECT value FROM app_settings WHERE key = 'ghl_custom_field_ids'")[0]["value"]
        assert ids["class_id"] == "cf-class_id" and ids["course_location"] == "cf-course_location"
        assert "shipping" not in ids
    finally:
        with app.app_context(), db.transaction() as conn:
            conn.execute(text("UPDATE app_settings SET value = '{}' WHERE key = 'ghl_custom_field_ids'"))


def test_ghl_refusing_a_second_opportunity_is_explained(fake, on_sale, client, q, app):
    email = unique_email("twice")
    fake.ghl_refuse_second_opportunity = True
    first = book(client, on_sale, seats=1, buyer_email=email).headers["Location"].rsplit("/", 1)[1]
    stripe_post(client, completed_event(first, 10800))
    with app.app_context():
        outbox.run_due(targets=["ghl"])
    with app.app_context(), db.transaction() as conn:
        conn.execute(text("""UPDATE registrations SET status = 'cancelled', cancelled_at = now(),
                                    cancel_reason_code = 'customer_request'
                              WHERE order_id = (SELECT order_id FROM checkout_sessions
                                                 WHERE stripe_checkout_session_id = :c)"""), {"c": first})
    second = book(client, on_sale, seats=1, buyer_email=email).headers["Location"].rsplit("/", 1)[1]
    stripe_post(client, completed_event(second, 10800))
    with app.app_context():
        outbox.run_due(targets=["ghl"])
    job = q("""SELECT j.* FROM outbox_jobs j JOIN registrations r ON r.id = j.entity_id
                JOIN checkout_sessions c ON c.order_id = r.order_id WHERE c.stripe_checkout_session_id = :c""",
            c=second)[0]
    assert job["status"] == "dead" and "Allow Multiple Opportunities per Contact" in job["last_error"]


def test_without_stripe_the_test_app_books_without_payment(fake, on_sale, client, q, app, monkeypatch):
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    email = unique_email("tb")
    signed_in_as(client, email)
    page = text_of(client.get(f"/book/{on_sale['public_id']}"))
    assert "Test booking." in page and "Book (test, no payment)" in page
    res = book(client, on_sale, seats=2, buyer_email=email)
    assert res.status_code == 303 and "/book/done?order=" in res.headers["Location"]
    order = q("SELECT * FROM orders WHERE public_id = CAST(:p AS uuid)",
              p=res.headers["Location"].split("order=")[1])[0]
    assert order["status"] == "paid" and not order["livemode"] and order["buyer_email"] == email
    assert order["buyer_user_id"] == q("SELECT id FROM user_accounts WHERE email = :e", e=email)[0]["id"]
    assert not q("SELECT 1 FROM payments WHERE order_id = :o", o=order["id"])
    regs = q("SELECT * FROM registrations WHERE order_id = :o", o=order["id"])
    assert [r["status"] for r in regs] == ["confirmed", "confirmed"]
    assert not fake.stripe_sessions                                    # Stripe never called
    done = text_of(client.get(res.headers["Location"]))
    assert "You're Booked" in done and "no payment taken" in done
    with app.app_context():
        outbox.run_due(targets=["ghl"])
    regs = q("SELECT * FROM registrations WHERE order_id = :o", o=order["id"])
    assert all(r["ghl_opportunity_id"] for r in regs) and len(fake.ghl_opps) == 2


def test_signed_out_customer_signs_in_first_and_comes_back(fake, on_sale, client, q, monkeypatch):
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    path = f"/book/{on_sale['public_id']}?seats=2&as=business"
    res = client.get(path)
    assert res.status_code == 302 and res.headers["Location"].startswith("/sign-in?next=")
    page = text_of(client.get(res.headers["Location"]))
    assert "Sign In to Book Your Seat" in page and "You're booking" in page and "Create an account" in page
    email = unique_email("back")
    res = client.post("/create-account", data={"csrf_token": csrf_from(client, "/create-account"),
                                               "first_name": "Ria", "last_name": "Turner", "email": email,
                                               "password": "long-enough-1", "intent": "student", "next": path})
    assert res.status_code == 302 and res.headers["Location"] == path         # straight back, same seats
    page = text_of(client.get(path))
    assert email in page and 'name="buyer_email"' not in page               # the account's email, not typed
    assert 'value="Ria"' in page and 'value="Turner"' in page and "Seat 2" in page


def test_a_typed_email_cant_replace_the_accounts(fake, on_sale, client, q, monkeypatch):
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    email = unique_email("own")
    signed_in_as(client, email)
    data = {"csrf_token": csrf_from(client, f"/book/{on_sale['public_id']}"), "seats": 1,
            "product_id": on_sale_product(client, on_sale), "buyer_first_name": "Ann", "buyer_last_name": "Own",
            "buyer_email": "someone-else@example.test", "buyer_attends": "yes", "buyer_phone": "(757) 555-0100",
            "mail_line1": "100 Main St", "mail_city": "Richmond", "mail_state": "VA", "mail_zip": "23219",
            "agree_terms": "yes", "agree_online": "yes", "a0_dob": "1990-04-02"}
    res = client.post(f"/book/{on_sale['public_id']}", data=data)
    order = q("SELECT * FROM orders WHERE public_id = CAST(:p AS uuid)", p=res.headers["Location"].split("order=")[1])[0]
    assert order["buyer_email"] == email
    assert q("SELECT attendee_email FROM registrations WHERE order_id = :o", o=order["id"])[0]["attendee_email"] == email


def test_dashboard_lists_my_bookings_and_finds_more_classes(fake, on_sale, client, q, monkeypatch):
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    email = unique_email("dash")
    res = book(client, on_sale, seats=2, buyer_email=email, others=["friend-" + email])
    done = res.headers["Location"]
    site = q("SELECT name FROM sites WHERE id = :i", i=on_sale["site_id"])[0]["name"]
    page = text_of(client.get("/my"))
    assert "Upcoming classes" in page and site in page and "You're attending" in page
    assert "For Guest1 Person" in page                                     # the seat booked for a friend
    assert "Book another class" in page and 'id="book-more"' in page and "per page" in page
    # The same search as the home page, kept on the dashboard.
    found = text_of(client.get("/my?course=IT&per=5"))
    assert 'action="/my#book-more"' in found and '<option value="IT" selected>' in found
    nearby = text_of(client.get(f"/my?city={fake.metro_slug}"))
    assert site in nearby.split('id="book-more"')[1]
    # Someone else can't open this booking's confirmation page.
    signed_in_as(client, unique_email("nosy"))
    assert client.get(done).status_code == 404


def test_console_refund_goes_to_the_card_through_stripe(fake, on_sale, client, sign_in, q, app):
    cs = book(client, on_sale, seats=1).headers["Location"].rsplit("/", 1)[1]
    stripe_post(client, completed_event(cs, 10800))
    reg = q("""SELECT r.id, r.public_id FROM registrations r JOIN checkout_sessions c ON c.order_id = r.order_id
                WHERE c.stripe_checkout_session_id = :cs""", cs=cs)[0]
    sign_in("admin@example.test")
    page = f"/console/bookings/{reg['public_id']}/refund"
    res = client.post(page, data={"csrf_token": csrf_from(client, page), "amount": "40.00",
                                  "reason": "customer_cancel", "note": ""})
    assert res.status_code == 302
    assert "is going back to the card" in text_of(client.get(res.headers["Location"]))
    refund = q("SELECT * FROM refunds WHERE registration_id = :r", r=reg["id"])[0]
    assert refund["payment_id"]                                # sent straight away, not left for the worker
    assert fake.stripe_refunds[-1]["amount"] == "4000"
    refund = q("SELECT status, stripe_refund_id FROM refunds WHERE id = :i", i=refund["id"])[0]
    assert refund["status"] == "succeeded" and refund["stripe_refund_id"]
    assert q("SELECT amount_refunded_cents FROM registrations WHERE id = :r", r=reg["id"])[0]["amount_refunded_cents"] == 4000
    assert "Open in Stripe (test)" in text_of(client.get(f"/console/bookings/{reg['public_id']}"))


def test_the_ops_hub_asks_the_superadmin_approves_and_stripe_refunds_at_once(fake, on_sale, client, sign_in, q):
    cs = book(client, on_sale, seats=1).headers["Location"].rsplit("/", 1)[1]
    stripe_post(client, completed_event(cs, 10800))
    reg = q("""SELECT r.id, r.public_id FROM registrations r JOIN checkout_sessions c ON c.order_id = r.order_id
                WHERE c.stripe_checkout_session_id = :cs""", cs=cs)[0]
    sign_in("admin@example.test")
    for path in ("/console", "/console/find", f"/console/find?q={reg['public_id']}", "/console/refunds?who=Dana",
                 f"/console/bookings/{reg['public_id']}", f"/console/bookings/{reg['public_id']}/refund"):
        assert client.get(path).status_code == 200, path                # pages for a card-paid seat
    # 0031: the Ops Hub asks (its staff have no sign-in here); it waits for approval (threshold not set)
    from app import apikeys
    from tests.test_api import make_key
    key = make_key(client, sign_in, permissions=["refund.issue"])
    res = client.post(f"/api/v1/bookings/{reg['public_id']}/refunds", json={"amount_cents": 10800, "reason": "customer_cancel"},
                      headers={"Authorization": f"Bearer {key}", "X-Acting-User": "ivy.hub@example.test"})
    assert res.status_code in (200, 201), res.get_json()
    refund = q("SELECT id, status FROM refunds WHERE registration_id = :r", r=reg["id"])[0]
    assert refund["status"] == "requested"
    before = len(fake.stripe_refunds)
    sign_in("admin@example.test")
    booking = f"/console/bookings/{reg['public_id']}"
    assert "Approve" in text_of(client.get(booking))                 # managers can decide from the booking too
    res = client.post(f"/console/refunds/{refund['id']}/approve",
                      data={"csrf_token": csrf_from(client, booking), "back": booking})
    assert res.headers["Location"] == booking
    assert "Approved. Refunded: $108.00 is going back to the card" in text_of(client.get(booking))
    assert len(fake.stripe_refunds) == before + 1 and fake.stripe_refunds[-1]["amount"] == "10800"
    assert q("SELECT status FROM refunds WHERE id = :i", i=refund["id"])[0]["status"] == "succeeded"


def test_production_never_books_without_payment(fake, on_sale, client, app, monkeypatch):
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    monkeypatch.setitem(app.config, "APP_ENV", "production")
    page = text_of(client.get(f"/book/{on_sale['public_id']}"))
    assert "Online booking opens soon" in page and "Book (test" not in page


def test_airtable_access_problems_are_explained(fake, run_sync, q, monkeypatch):
    monkeypatch.setenv("AIRTABLE_BASE_ID", "https://airtable.com/appTESTBASE000001/tblAAAAAAAAAAAAAA/viwBBB")
    assert airtable.base_id() == "appTESTBASE000001"          # the whole address pasted still works
    real = fake._airtable
    fake._airtable = lambda path, params: Res(404, {"error": "NOT_FOUND"})
    with pytest.raises(http.IntegrationError, match="can't open base appTES…01"):
        run_sync()
    issue = q("SELECT * FROM integration_issues WHERE source = 'airtable' AND code = 'SYNC_FAILED' "
              "AND resolved_at IS NULL")[0]
    assert "NBC Master Base" in issue["message"]
    fake._airtable = real
    run_sync()
    assert not q("SELECT 1 FROM integration_issues WHERE code = 'SYNC_FAILED' AND resolved_at IS NULL")


def test_on_the_test_app_synced_cities_are_open_and_shown(fake, run_sync, q, client, app, monkeypatch):
    monkeypatch.setitem(app.config, "APP_ENV", "staging")
    rid = fake.add_class()
    stats = run_sync()
    city = q("SELECT * FROM metros WHERE slug = :s", s=fake.metro_slug)[0]
    assert city["booking_system"] == "engine" and city["cutover_at"] is not None
    page = text_of(client.get(f"/?city={fake.metro_slug}"))
    assert "Test site" in page and fake.site_name in page
    assert "Book" in page and session_for(q, rid)["is_published"]
    # A city switched back to Enrollware by an admin stays switched back.
    with app.app_context(), db.transaction() as conn:
        conn.execute(text("UPDATE metros SET booking_system = 'enrollware' WHERE id = :m"), {"m": city["id"]})
    run_sync()
    assert q("SELECT booking_system FROM metros WHERE id = :m", m=city["id"])[0]["booking_system"] == "enrollware"
    with app.app_context(), db.transaction() as conn:   # leave other tests' cities on Enrollware
        conn.execute(text("UPDATE metros SET booking_system = 'enrollware', cutover_at = NULL WHERE id = :m"),
                     {"m": city["id"]})


def test_live_cities_wait_for_the_switch(fake, run_sync, q, app, monkeypatch):
    monkeypatch.setitem(app.config, "APP_ENV", "production")
    fake.add_class()
    run_sync()
    assert q("SELECT booking_system FROM metros WHERE slug = :s", s=fake.metro_slug)[0]["booking_system"] == "enrollware"


def test_a_bad_location_is_one_problem_not_one_per_class(fake, run_sync, q):
    fake.record(fake.loc)["fields"]["Address"] = "somewhere near the park"
    classes = [fake.add_class(), fake.add_class(start="2:00 PM"), fake.add_class(start="6:00 PM")]
    stats = run_sync()
    assert stats["classes_skipped"] == 3 and stats["problems"] == 1
    open_ = q("SELECT code, external_ref FROM integration_issues WHERE resolved_at IS NULL AND external_ref = ANY(:r)",
              r=classes + [fake.loc])
    assert [i["code"] for i in open_] == ["LOCATION_ADDRESS"]


def test_only_classes_on_sale_or_cancelled_are_fetched(fake, run_sync):
    fake.add_class()
    run_sync()
    formula = next(dict(c[2]["params"])["filterByFormula"] for c in fake.calls
                   if "Class%20Schedule" in c[1] or "Class Schedule" in c[1])
    assert "FIND('Enrollware'" in formula and "FIND('CANCELLED'" in formula


def test_progress_is_shown_and_unchanged_classes_are_not_rewritten(fake, run_sync, q, client, sign_in, app):
    from app.integrations import runs
    for t in ("9:00 AM", "1:00 PM", "6:00 PM"):
        fake.add_class(start=t)
    seen_steps = []
    real = runs.progress
    def spy(run_id, step, done=None, total=None, *, force=False):
        seen_steps.append(step)
        return real(run_id, step, done, total, force=True)
    runs.progress = spy
    try:
        first = run_sync()
        second = run_sync()
    finally:
        runs.progress = real
    assert first["classes_created"] == 3 and second["classes_unchanged"] == 3 and second["classes_updated"] == 0
    for step in ("Checking the base's tables and fields", "Reading the class schedule from Airtable",
                 "Saving locations", "Saving classes"):
        assert step in seen_steps
    sign_in("admin@example.test")
    page = text_of(client.get("/admin/integrations"))
    assert "on sale" in page and "see all classes" in page
    assert client.get("/admin/integrations/progress").get_json() == {"running": []}
    classes = text_of(client.get(f"/admin/classes?city={fake.metro_slug}"))
    assert "In Airtable" in classes and "Enrollware" in classes


def test_a_cut_off_sync_stops_showing_running_and_two_never_overlap(fake, run_sync, q, app):
    from app.integrations import runs
    with app.app_context():
        rid = runs.start("airtable_sync", "schedule")
        with db.transaction() as conn:
            conn.execute(text("UPDATE integration_runs SET started_at = now() - interval '1 hour' WHERE id = :i"),
                         {"i": rid})
        assert runs.reap_stale("airtable_sync") == 1
    assert q("SELECT status FROM integration_runs WHERE id = :i", i=rid)[0]["status"] == "failed"
    with app.app_context(), db.transaction() as conn:            # not left as the "last run" for other tests
        conn.execute(text("DELETE FROM integration_runs WHERE id = :i"), {"i": rid})
    # While one sync holds the lock, a second is refused with what the first is doing.
    with app.app_context():
        lock = db.engine().connect()
        lock.execute(text("SELECT pg_advisory_lock(:k)"), {"k": airtable_sync.LOCK_KEY})
        try:
            with pytest.raises(http.IntegrationError, match="already running"):
                airtable_sync.run("button")
        finally:
            lock.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": airtable_sync.LOCK_KEY})
            lock.close()


def test_the_home_page_lists_every_city_and_puts_nearby_classes_first(fake, run_sync, q, client, app, monkeypatch):
    monkeypatch.setitem(app.config, "APP_ENV", "staging")
    fake.add_class(day=(date.today() + timedelta(days=2)).isoformat())       # Norfolk, sooner than the demo classes
    run_sync()
    try:
        html = client.get("/").get_data(as_text=True)
        assert fake.site_name in html and "Henrico" in html                  # mixed cities, no city picker
        assert "Pick yours" not in html
        near = client.get("/?lat=36.85&lng=-76.29").get_data(as_text=True)  # in Norfolk
        assert "within 75 miles of you" in near and fake.site_name in near and "Henrico" not in near
        assert " mi<" in near and "Show all cities" in near
        far = client.get("/?lat=47.61&lng=-122.33").get_data(as_text=True)  # Seattle: nothing near
        assert "No classes within 75 miles of you yet" in far and "Henrico" in far
    finally:
        with app.app_context(), db.transaction() as conn:
            conn.execute(text("UPDATE metros SET booking_system = 'enrollware', cutover_at = NULL WHERE slug = :s"),
                         {"s": fake.metro_slug})


# --- The desk: phone, invoice and class-change payments (hub 9b) --------------------------

def desk_booking(client, s, q, how: str, **extra):
    pid = q("SELECT product_id FROM session_products WHERE session_id = :s AND is_offered ORDER BY price_cents DESC "
            "LIMIT 1", s=s["id"])[0]["product_id"]
    page = f"/console/new/{s['public_id']}"
    data = {"csrf_token": csrf_from(client, page), "how": how, "seats": "1", "product_id": pid,
            "buyer_first": "Pat", "buyer_last": "Caller", "buyer_email": unique_email("caller"),
            "buyer_phone": "(757) 555-0142", "mail_line1": "100 Main St", "mail_city": "Richmond", "mail_state": "VA", "mail_zip": "23219", "buyer_attends": "yes", **extra}
    return client.post(page, data=data)


def test_phone_booking_sends_a_stripe_link_through_ghl(fake, on_sale, client, sign_in, q, app):
    fake.ghl_contact_fields += ["nbc_payment_link", "nbc_payment_amount"]
    sign_in("admin@example.test")
    res = desk_booking(client, on_sale, q, "phone")
    assert res.status_code == 302 and res.headers["Location"].endswith("#money")
    cs_id, sent = list(fake.stripe_sessions.items())[-1]
    assert sent["line_items[0][price_data][unit_amount]"] == "10800"
    order = order_of(q, cs_id)
    assert (order["channel"], order["status"]) == ("phone", "open") and order["created_by_user_id"]
    hold = q("SELECT kind, expires_at - now() AS left FROM seat_holds WHERE order_id = :o", o=order["id"])[0]
    assert hold["kind"] == "phone_link" and timedelta(minutes=100) < hold["left"] <= timedelta(minutes=120)
    page = text_of(client.get(res.headers["Location"]))
    assert f"https://checkout.stripe.test/{cs_id}" in page                     # to copy, or send again
    with app.app_context():
        ghl.load_custom_fields()
        outbox.run_due(targets=["ghl"])
    contact = fake.ghl_contacts[order["buyer_email"]]
    assert (contact, "nbc-send-payment-link") in fake.ghl_tag_events
    assert fake.ghl_contact_values[contact]["cf-contact-nbc_payment_link"] == f"https://checkout.stripe.test/{cs_id}"
    assert fake.ghl_contact_values[contact]["cf-contact-nbc_payment_amount"] == "108.00"
    stripe_post(client, completed_event(cs_id, 10800))
    assert order_of(q, cs_id)["status"] == "paid"
    assert q("SELECT status FROM registrations WHERE order_id = :o", o=order["id"])[0]["status"] == "confirmed"


def test_invoice_booking_is_emailed_by_stripe_and_paid_by_webhook(fake, on_sale, client, sign_in, q, app):
    sign_in("admin@example.test")
    res = desk_booking(client, on_sale, q, "invoice", company="Harbor Shipyard", po_number="PO-55",
                       due_on=(date.today() + timedelta(days=30)).isoformat())
    assert res.status_code == 302
    order = q("SELECT o.* FROM orders o JOIN registrations r ON r.order_id = o.id "
              "WHERE r.session_id = :s AND o.channel = 'invoice'", s=on_sale["id"])[0]
    assert order["status"] == "awaiting_payment" and order["buyer_company"] == "Harbor Shipyard"
    with app.app_context():
        outbox.run_due(targets=["stripe"])
    inv_id, inv = list(fake.stripe_invoices.items())[-1]
    assert inv["finalized"] and inv["sent"] and inv["collection_method"] == "send_invoice"
    assert inv["custom_fields[0][value]"] == "PO-55" and [x["amount"] for x in inv["lines"]] == ["10800"]
    order = q("SELECT * FROM orders WHERE id = :o", o=order["id"])[0]
    assert order["stripe_invoice_id"] == inv_id
    event = {"id": "evt_" + "".join(random.choices(string.ascii_letters, k=16)), "type": "invoice.paid",
             "livemode": False, "data": {"object": {"id": inv_id, "object": "invoice", "amount_paid": 10800,
                                                    "payment_intent": "pi_" + "".join(random.choices(string.ascii_letters, k=16)),
                                                    "metadata": {"order": str(order["public_id"])}}}}
    assert stripe_post(client, event).get_json()["result"] == "processed"
    assert q("SELECT status, amount_paid_cents FROM orders WHERE id = :o", o=order["id"])[0] == \
        {"status": "paid", "amount_paid_cents": 10800}
    assert q("SELECT status, amount_paid_cents FROM registrations WHERE order_id = :o", o=order["id"])[0] == \
        {"status": "confirmed", "amount_paid_cents": 10800}
    assert q("SELECT method, stripe_invoice_id FROM payments WHERE order_id = :o", o=order["id"])[0] == \
        {"method": "invoice", "stripe_invoice_id": inv_id}


def test_a_class_change_with_a_fee_is_paid_through_stripe(fake, on_sale, run_sync, client, sign_in, q, app):
    rid = fake.add_class(day=(date.today() + timedelta(days=402)).isoformat())
    run_sync()
    later = session_for(q, rid)
    cs = book(client, on_sale, seats=1).headers["Location"].rsplit("/", 1)[1]
    stripe_post(client, completed_event(cs, 10800))
    reg = q("""SELECT r.id, r.public_id, r.product_id FROM registrations r JOIN checkout_sessions c
                 ON c.order_id = r.order_id WHERE c.stripe_checkout_session_id = :cs""", cs=cs)[0]
    sign_in("admin@example.test")
    page = f"/console/bookings/{reg['public_id']}/transfer"
    res = client.post(page, data={"csrf_token": csrf_from(client, page), "target": f"{later['id']}:{reg['product_id']}",
                                  "reason": "customer_request", "fee": "20", "note": ""})
    assert res.status_code == 302
    assert "a payment link is on its way" in text_of(client.get(res.headers["Location"]))
    diff_cs, sent = list(fake.stripe_sessions.items())[-1]
    assert sent["line_items[0][price_data][unit_amount]"] == "2000" and sent["metadata[hold]"] == ""
    assert q("SELECT session_id FROM registrations WHERE id = :r", r=reg["id"])[0]["session_id"] == later["id"]
    assert q("SELECT 1 FROM outbox_jobs WHERE operation = 'send_payment_link' AND payload->>'url' LIKE :u",
             u=f"%{diff_cs}")
    stripe_post(client, completed_event(diff_cs, 2000))
    t = q("SELECT settlement_order_id FROM registration_transfers WHERE registration_id = :r", r=reg["id"])[0]
    assert q("SELECT status FROM orders WHERE id = :o", o=t["settlement_order_id"])[0]["status"] == "paid"
    assert q("SELECT amount_paid_cents FROM registrations WHERE id = :r", r=reg["id"])[0]["amount_paid_cents"] == 12800


def test_waiting_list_people_get_a_waitlisted_opportunity_and_their_offer_tag(fake, on_sale, q, app):
    fake.ghl_contact_fields += ["nbc_offer_link", "nbc_offer_expires"]
    email = unique_email("waiting")
    with app.app_context(), db.transaction() as conn:
        entry = conn.execute(text("""
            INSERT INTO waitlist_entries (session_id, preferred_product_id, first_name, last_name, email, phone_e164,
                                          party_size)
            SELECT :s, product_id, 'Wren', 'Waiting', :e, '+17575550188', 1 FROM session_products
             WHERE session_id = :s AND is_offered ORDER BY price_cents DESC LIMIT 1
            RETURNING id
        """), {"s": on_sale["id"], "e": email}).scalar_one()
        outbox.enqueue(conn, "ghl", "sync_waitlist_entry", key=f"t-wl-{entry}", entity_type="waitlist_entry",
                       entity_id=entry, payload={"entry_id": entry})
        outbox.enqueue(conn, "ghl", "waitlist_notice", key=f"t-wl-offer-{entry}", entity_type="waitlist_entry",
                       entity_id=entry, payload={"entry_id": entry, "kind": "offer", "url": "https://x.test/offer/1",
                                                 "expires": "2:15 PM on Sat, Jan 16"}, delay_seconds=0)
    with app.app_context():
        ghl.load_custom_fields()
        outbox.run_due(targets=["ghl"])
        outbox.run_due(targets=["ghl"])
    opp_id = q("SELECT ghl_opportunity_id FROM waitlist_entries WHERE id = :e", e=entry)[0]["ghl_opportunity_id"]
    assert fake.ghl_opps[opp_id]["pipelineStageId"] == "st-wait" and fake.ghl_opps[opp_id]["monetaryValue"] == 0
    contact = fake.ghl_contacts[email]
    assert (contact, "nbc-waitlist") in fake.ghl_tag_events and (contact, "nbc-waitlist-offer") in fake.ghl_tag_events
    assert fake.ghl_contact_values[contact]["cf-contact-nbc_offer_link"] == "https://x.test/offer/1"
    assert fake.ghl_contact_values[contact]["cf-contact-nbc_offer_expires"] == "2:15 PM on Sat, Jan 16"
    with app.app_context(), db.transaction() as conn:
        conn.execute(text("UPDATE waitlist_entries SET status = 'removed' WHERE id = :e"), {"e": entry})


def test_a_class_moved_in_airtable_tells_its_students_and_instructors(fake, on_sale, run_sync, client, q, app):
    """12/29: the same Airtable row gets a new start time: each booked student is queued GHL's "Class changed" email,
    the assigned instructor "Class rescheduled" (with what it was) and asked to confirm again, once per change."""
    s = on_sale
    res = book(client, s, seats=2)
    cs_id = res.headers["Location"].rsplit("/", 1)[1]
    assert stripe_post(client, completed_event(cs_id, 21600)).status_code == 200
    regs = [r["id"] for r in q("SELECT id FROM registrations WHERE session_id = :s AND status = 'confirmed'", s=s["id"])]
    assert len(regs) == 2
    with app.app_context(), db.transaction() as conn:
        aid = conn.execute(text("""
            WITH i AS (INSERT INTO instructors (first_name, last_name, full_name, email)
                       VALUES ('Moved', 'Class', 'Moved Class', :e) RETURNING id)
            INSERT INTO assignments (session_id, instructor_id, role, source, rate_cents, confirmed_at)
            SELECT :s, i.id, 'lead', 'airtable', 9000, now() FROM i
            RETURNING id"""), {"s": s["id"], "e": unique_email("instructor")}).scalar_one()
    rid = q("SELECT airtable_record_id FROM session_airtable_records WHERE session_id = :s", s=s["id"])[0][
        "airtable_record_id"]
    jobs = (f"SELECT operation, idempotency_key, payload FROM outbox_jobs WHERE idempotency_key LIKE "
            f"'ghl-airtable-moved-{s['id']}-%' OR idempotency_key LIKE 'ghl-airtable-instr-moved-{aid}-%'")
    assert q(jobs) == []

    fake.record(rid)["fields"]["Start Time"] = "11:30 AM"
    run_sync()
    queued = q(jobs)
    moved = [j for j in queued if j["operation"] == "move_registration"]
    assert sorted(j["payload"]["registration_id"] for j in moved) == sorted(regs)
    assert q("""SELECT 1 FROM integration_issues WHERE code = 'CLASS_MOVED_WITH_STUDENTS' AND entity_id = :s
                   AND resolved_at IS NULL""", s=s["id"])
    told = [j for j in queued if j["operation"] == "instructor_class_notice"]
    assert len(told) == 1 and told[0]["payload"]["kind"] == "changed" and " at " in told[0]["payload"]["was"]
    assert q("SELECT confirmed_at FROM assignments WHERE id = :a", a=aid)[0]["confirmed_at"] is None

    run_sync()                               # nothing changed since: nothing new is queued
    assert len(q(jobs)) == len(queued)


def test_pretend_airtable_changes_on_the_test_site_never_touch_the_base(fake, on_sale, run_sync, client, sign_in, q,
                                                                         app, monkeypatch):
    """12/29: Test data › Try an Airtable change: the class moves or is cancelled as if edited in Airtable, every sync
    keeps the change, the fake base is never written, and Undo puts the real values back."""
    monkeypatch.setitem(app.config, "APP_ENV", "staging")
    s = on_sale
    rid = q("SELECT airtable_record_id FROM session_airtable_records WHERE session_id = :s", s=s["id"])[0][
        "airtable_record_id"]
    real = json.dumps(fake.record(rid)["fields"], sort_keys=True)
    before = q("SELECT starts_at FROM sessions WHERE id = :s", s=s["id"])[0]["starts_at"]
    sign_in("admin@example.test")
    assert "Try an Airtable change" in text_of(client.get("/admin/test-data"))

    def post(**data):
        return client.post("/admin/test-data", data={"csrf_token": csrf_from(client, "/admin/test-data"), **data})

    other = fake.add_class(start="2:00 PM")           # the same room that afternoon: a move there is refused
    run_sync()
    post(do="airtable_change", kind="time", time="14:00", **{"class": str(s["public_id"])})
    page = text_of(client.get("/admin/test-data"))
    assert "refused that change" in page and "another class is already in that room" in page
    assert not q("SELECT 1 FROM airtable_practice_changes WHERE session_id = :s", s=s["id"])
    assert q("SELECT starts_at FROM sessions WHERE id = :s", s=s["id"])[0]["starts_at"] == before
    assert not q("""SELECT 1 FROM integration_issues WHERE external_ref = :r AND resolved_at IS NULL""", r=rid)
    fake.record(other)["fields"]["Status"] = ["Approved", "Enrollware", "CANCELLED - Weather"]   # the room is free
    run_sync()

    res = post(do="airtable_change", kind="time", time="11:30", **{"class": str(s["public_id"])})
    assert res.status_code == 302
    moved = q("SELECT starts_at, previous_starts_at FROM sessions WHERE id = :s", s=s["id"])[0]
    assert moved["starts_at"] != before and moved["previous_starts_at"] == before
    assert json.dumps(fake.record(rid)["fields"], sort_keys=True) == real          # the base itself is untouched
    assert q("SELECT 1 FROM airtable_practice_changes WHERE airtable_record_id = :r", r=rid)
    run_sync()                                                                      # every sync keeps the change
    assert q("SELECT starts_at FROM sessions WHERE id = :s", s=s["id"])[0]["starts_at"] == moved["starts_at"]
    assert "moved to 11:30 AM" in text_of(client.get("/admin/test-data"))

    res = book(client, s, seats=1)                     # a paid seat, to see the cancellation and the reset
    assert stripe_post(client, completed_event(res.headers["Location"].rsplit("/", 1)[1], 10800)).status_code == 200
    seat = q("SELECT id FROM registrations WHERE session_id = :s AND status = 'confirmed'", s=s["id"])[0]["id"]
    sign_in("admin@example.test")
    told = "SELECT count(*) AS n FROM outbox_jobs WHERE idempotency_key = :k"
    for attempt in (1, 2):                             # cancel, undo, and the same test again
        post(do="airtable_change", kind="cancel", **{"class": str(s["public_id"])})
        assert q("SELECT status FROM sessions WHERE id = :s", s=s["id"])[0]["status"] == "cancelled"
        with app.app_context():
            from app import class_changes
            class_changes.notify_cancelled()
        assert q("SELECT status FROM registrations WHERE id = :r", r=seat)[0]["status"] == "displaced"
        assert q(told, k=f"ghl-cancelled-{s['id']}-{seat}")[0]["n"] == 1
        with app.app_context(), db.transaction() as conn:   # as if the worker sent it
            conn.execute(text("UPDATE outbox_jobs SET status = 'succeeded' WHERE idempotency_key = :k"),
                         {"k": f"ghl-cancelled-{s['id']}-{seat}"})
        if attempt == 1:
            post(do="airtable_undo", session=str(s["id"]))
        else:
            post(do="airtable_reset")
        back = q("SELECT status, starts_at FROM sessions WHERE id = :s", s=s["id"])[0]
        assert back["status"] == "scheduled" and back["starts_at"] == before
        assert q("SELECT status FROM registrations WHERE id = :r", r=seat)[0]["status"] == "confirmed"
        assert q(told, k=f"ghl-cancelled-{s['id']}-{seat}")[0]["n"] == 0      # renamed: a repeat emails again
    assert not q("SELECT 1 FROM airtable_practice_changes WHERE session_id = :s", s=s["id"])

    # On the live site nothing is laid over the base, even if a row were left behind.
    with app.app_context(), db.transaction() as conn:
        conn.execute(text("""INSERT INTO airtable_practice_changes (airtable_record_id, session_id, fields)
                             VALUES (:r, :s, '{"start_time": "3:00 PM"}')"""), {"r": rid, "s": s["id"]})
    monkeypatch.setitem(app.config, "APP_ENV", "production")
    run_sync()
    assert q("SELECT starts_at FROM sessions WHERE id = :s", s=s["id"])[0]["starts_at"] == before
    with app.app_context(), db.transaction() as conn:
        conn.execute(text("DELETE FROM airtable_practice_changes WHERE session_id = :s"), {"s": s["id"]})
