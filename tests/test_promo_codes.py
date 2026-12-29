"""Promo codes (0040, 12/29 meeting): SC-, BC- and DC- in one list; a DC- discount needs an end date, takes percent
or dollars off at checkout, can be extended or stopped, and keeps its change history."""

from __future__ import annotations

import uuid
from datetime import date, timedelta

from tests.conftest import csrf_from
from tests.test_booking_round_two import booking_form, no_stripe, order_from  # noqa: F401  (fixtures)
from tests.test_dashboards import text_of, unique_email
from tests.test_integrations import (  # noqa: F401  (fixtures)
    fake, leave_ledgers_as_found, on_sale, q, run_sync, signed_in_as)


def _make(client, sign_in, **form):
    sign_in("admin@example.test")
    page = "/admin/promo-codes?make=DC"
    assert "DC- Discount" in text_of(client.get(page))
    data = {"csrf_token": csrf_from(client, page), "kind": "DC", **form}
    return client.post("/admin/promo-codes/new", data=data)


def test_a_discount_code_needs_an_end_date_and_proof_for_a_red_cross_match(client, sign_in, q):
    name = "T" + uuid.uuid4().hex[:8].upper()
    res = _make(client, sign_in, name=name, off_kind="percent", amount="10", expires_on="", reason="Test")
    assert res.status_code == 302 and not q("SELECT 1 FROM discount_codes WHERE code = :c", c=f"DC-{name}")
    res = _make(client, sign_in, name=name, off_kind="percent", amount="10", reason="Price match",
                expires_on=(date.today() + timedelta(days=30)).isoformat(), red_cross_match="yes")
    assert "needs proof" in text_of(client.get("/admin/promo-codes?make=DC"))
    assert not q("SELECT 1 FROM discount_codes WHERE code = :c", c=f"DC-{name}")


def test_a_discount_code_takes_money_off_then_is_extended_stopped_and_listed(fake, on_sale, client, sign_in, q,
                                                                           no_stripe):
    name = "T" + uuid.uuid4().hex[:8].upper()
    res = _make(client, sign_in, name=name.lower(), off_kind="dollars", amount="20", max_uses="1",
                expires_on=(date.today() + timedelta(days=30)).isoformat(), reason="Spring promo")
    assert res.status_code == 302 and res.headers["Location"].endswith(f"/admin/promo-codes/DC-{name}")
    listed = text_of(client.get("/admin/promo-codes?kind=DC"))
    assert f"DC-{name}" in listed and "$20.00 off" in listed and "0 of 1 used" in listed

    signed_in_as(client, unique_email("promo"))
    res = booking_form(client, on_sale, extra={"credit_code": f"dc {name.lower()}"})
    assert res.status_code == 303, text_of(res)
    order = order_from(q, res.headers["Location"])
    assert order["discount_cents"] == 2000 and order["promotion_code"] == f"DC-{name}"
    # Used up: a second booking is refused in plain words.
    signed_in_as(client, unique_email("promo2"))
    res = booking_form(client, on_sale, extra={"credit_code": f"DC-{name}"})
    assert res.status_code == 400 and "used up" in text_of(res)

    sign_in("admin@example.test")
    page = f"/admin/promo-codes/DC-{name}"
    later = (date.today() + timedelta(days=90)).isoformat()
    client.post(f"{page}/end-date", data={"csrf_token": csrf_from(client, page), "expires_on": later})
    client.post(f"{page}/stop", data={"csrf_token": csrf_from(client, page), "why": "Promo over"})
    detail = text_of(client.get(page))
    assert "Stopped" in detail and f"ends {later}" in detail and "Promo over" in detail and "Made" in detail


def test_new_credit_and_business_codes_start_sc_and_bc():
    from app import selfservice
    assert selfservice.new_code().startswith("SC-") and selfservice.new_code("BC").startswith("BC-")
    assert selfservice.clean_code("sc 7k2m q9xp") == "SC-7K2M-Q9XP"
    assert selfservice.clean_code("nbc-7k2m-q9xp") == "NBC-7K2M-Q9XP"
    assert selfservice.clean_code("bc7k2mq9xp") == "BC-7K2M-Q9XP"
    assert selfservice.clean_code("dc-redcross10") == "DC-REDCROSS10"
