"""Stripe: Checkout sessions (payment, and setup mode for the waiting list's saved card), charging a saved card,
expiring sessions, refunds, and webhook signatures.

Secrets: STRIPE_SECRET_KEY (sk_test_… in staging, sk_live_… in production
only) and STRIPE_WEBHOOK_SECRET (whsec_…, different for test and live).
Card details never reach the engine: customers pay on Stripe's hosted page.

Prices are sent with each Checkout session (price_data) from the class's own
price, so what the page shows is exactly what Stripe charges; no Stripe
price ids have to be kept in step with Airtable.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import time
from typing import Any

from flask import current_app

from .http import IntegrationError, NotConfigured, request
from .outbox import handler

API = "https://api.stripe.com/v1"
SIGNATURE_TOLERANCE_SECONDS = 300


def secret_key() -> str:
    return os.environ.get("STRIPE_SECRET_KEY", "").strip()


def configured() -> bool:
    return bool(secret_key())


def is_live_key(key: str | None = None) -> bool:
    return (key if key is not None else secret_key()).startswith(("sk_live_", "rk_live_"))


def check_key_for_environment() -> str | None:
    """A reason the key can't be used here, or None. Live keys only in production."""
    key = secret_key()
    if not key:
        return "STRIPE_SECRET_KEY is not set."
    if not key.startswith(("sk_test_", "sk_live_", "rk_test_", "rk_live_")):
        return "STRIPE_SECRET_KEY doesn't look like a Stripe secret key (sk_test_… or sk_live_…)."
    if is_live_key(key) and current_app.config["APP_ENV"] != "production":
        return "A live Stripe key is set outside production. Use the test key (sk_test_…) here."
    return None


def _call(method: str, path: str, data: Any = None, *, idempotency_key: str | None = None) -> dict:
    problem = check_key_for_environment()
    if problem:
        raise NotConfigured(f"Stripe: {problem}")
    headers = {"Authorization": f"Bearer {secret_key()}", "Stripe-Version": "2024-06-20"}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    return request(method, f"{API}/{path}", service="Stripe", headers=headers, data=data)


def create_checkout_session(*, order_public_id: str, hold_public_id: str | None, line_items: list[dict],
                            customer_email: str, expires_at: int, success_url: str, cancel_url: str,
                            allow_codes: bool = True, save_card: bool = False, credit_cents: int = 0,
                            credit_label: str = "", stripe_discount: dict | None = None) -> dict:
    """line_items: [{name, description, unit_amount_cents, quantity}] (seats, a friend's seat, add-ons).
    hold_public_id is None for a page that collects money without holding a seat (a transfer's price
    difference); discount codes are off there (allow_codes=False). credit_cents: an NBC credit code's amount, taken
    off as a one-time Stripe coupon (Stripe codes can't be added on top of it)."""
    data: list[tuple[str, str]] = [
        ("mode", "payment"),
        ("payment_method_types[0]", "card"),     # paid at once: no bank debits that clear after class day
    ]
    for i, item in enumerate(line_items):
        data += [
            (f"line_items[{i}][quantity]", str(item["quantity"])),
            (f"line_items[{i}][price_data][currency]", "usd"),
            (f"line_items[{i}][price_data][unit_amount]", str(item["unit_amount_cents"])),
            (f"line_items[{i}][price_data][product_data][name]", item["name"][:250]),
        ]
        if item.get("description"):
            data.append((f"line_items[{i}][price_data][product_data][description]", item["description"][:500]))
    summary = ", ".join(f"{it['name']} × {it['quantity']}" for it in line_items)
    if stripe_discount and (stripe_discount.get("promotion_code") or stripe_discount.get("coupon")):
        # A DC- promo code that lives in Stripe (0041): Stripe takes it off and shows the code's name.
        if stripe_discount.get("promotion_code"):
            data.append(("discounts[0][promotion_code]", stripe_discount["promotion_code"]))
        else:
            data.append(("discounts[0][coupon]", stripe_discount["coupon"]))
        allow_codes = False
    elif credit_cents > 0:
        coupon = _call("POST", "coupons", [("amount_off", str(credit_cents)), ("currency", "usd"),
                                           ("duration", "once"), ("max_redemptions", "1"),
                                           ("name", (credit_label or "NBC credit")[:40]),
                                           ("metadata[order]", order_public_id)],
                       idempotency_key=f"coupon-{order_public_id}")
        data.append(("discounts[0][coupon]", coupon["id"]))
        allow_codes = False
    data += [
        ("allow_promotion_codes", "true" if allow_codes else "false"),
        ("customer_email", customer_email),
        ("customer_creation", "always" if save_card else "if_required"),
        ("expires_at", str(expires_at)),
        ("success_url", success_url),
        ("cancel_url", cancel_url),
        ("client_reference_id", order_public_id),
        ("metadata[order]", order_public_id),
        ("metadata[hold]", hold_public_id or ""),
        ("payment_intent_data[metadata][order]", order_public_id),
        ("payment_intent_data[description]", summary[:1000]),
    ]
    if save_card:
        # The card is kept at Stripe for a later price difference (Checkout tells the customer); app/replacing.py.
        data.append(("payment_intent_data[setup_future_usage]", "off_session"))
    return _call("POST", "checkout/sessions", data,
                 idempotency_key=f"checkout-{hold_public_id or 'order-' + order_public_id}")


def create_customer(*, email: str, name: str, key: str) -> dict:
    """A Stripe customer to keep a saved card on (one per waiting-list place)."""
    return _call("POST", "customers", [("email", email), ("name", name[:250]), ("metadata[reference]", key)],
                 idempotency_key=f"customer-{key}")


def create_setup_session(*, customer_id: str, reference: str, description: str, expires_at: int, success_url: str,
                         cancel_url: str) -> dict:
    """Stripe's page in setup mode: the customer saves a card and nothing is charged (the waiting list).
    checkout.session.completed comes back with mode 'setup' and metadata[waitlist_entry]."""
    import uuid
    data = [("mode", "setup"), ("payment_method_types[0]", "card"), ("customer", customer_id),
            ("expires_at", str(expires_at)), ("success_url", success_url), ("cancel_url", cancel_url),
            ("client_reference_id", reference), ("metadata[waitlist_entry]", reference),
            ("setup_intent_data[metadata][waitlist_entry]", reference),
            ("setup_intent_data[description]", description[:500])]
    return _call("POST", "checkout/sessions", data, idempotency_key=f"setup-{reference}-{uuid.uuid4().hex[:8]}")


def setup_intent(setup_intent_id: str) -> dict:
    return _call("GET", f"setup_intents/{setup_intent_id}?expand[]=payment_method")


def charge_saved_card(*, customer: str, payment_method: str, amount_cents: int, description: str,
                      reference: str) -> dict:
    """Charge a saved card with nobody present (off-session). The same reference never charges twice."""
    return _call("POST", "payment_intents", [
        ("amount", str(amount_cents)), ("currency", "usd"), ("customer", customer), ("payment_method", payment_method),
        ("off_session", "true"), ("confirm", "true"), ("description", description),
        ("metadata[waitlist_offer]", reference)], idempotency_key=f"waitlist-charge-{reference}")


def send_invoice(*, order_public_id: str, email: str, name: str, company: str | None, po_number: str | None,
                 due_date: int, lines: list[dict]) -> dict:
    """An invoice Stripe emails to the company, due on due_date (unix time). lines: [{description, amount_cents}].
    Returns the finalised, sent invoice (id, hosted_invoice_url). Safe to repeat: every call has its own key."""
    customer = _call("POST", "customers", [("email", email), ("name", (company or name)[:250]),
                                           ("description", name[:250]), ("metadata[order]", order_public_id)],
                     idempotency_key=f"invoice-customer-{order_public_id}")
    data = [("customer", customer["id"]), ("collection_method", "send_invoice"), ("due_date", str(due_date)),
            ("auto_advance", "false"), ("metadata[order]", order_public_id),
            ("description", f"Nation's Best CPR class booking{' · PO ' + po_number if po_number else ''}"[:500])]
    if po_number:
        data += [("custom_fields[0][name]", "PO number"), ("custom_fields[0][value]", po_number[:30])]
    invoice = _call("POST", "invoices", data, idempotency_key=f"invoice-{order_public_id}")
    for i, line in enumerate(lines):
        _call("POST", "invoiceitems", [("customer", customer["id"]), ("invoice", invoice["id"]), ("currency", "usd"),
                                       ("amount", str(line["amount_cents"])),
                                       ("description", line["description"][:500])],
              idempotency_key=f"invoice-{order_public_id}-line-{i}")
    _call("POST", f"invoices/{invoice['id']}/finalize", idempotency_key=f"invoice-{order_public_id}-finalize")
    return _call("POST", f"invoices/{invoice['id']}/send", idempotency_key=f"invoice-{order_public_id}-send")


def expire_checkout_session(checkout_session_id: str) -> None:
    try:
        _call("POST", f"checkout/sessions/{checkout_session_id}/expire")
    except IntegrationError as exc:
        # Already expired or already paid: nothing left to do here (a payment
        # is handled by the webhook, which refunds if the seat is gone).
        if exc.status == 400:
            return
        raise


def refund(payment_intent_id: str, amount_cents: int, *, key: str, reason: str = "requested_by_customer") -> dict:
    return _call("POST", "refunds", [("payment_intent", payment_intent_id), ("amount", str(amount_cents)),
                                     ("reason", reason), ("metadata[engine_refund]", key)],
                 idempotency_key=f"refund-{key}")


def verify_signature(payload: bytes, header: str, secret: str, now: float | None = None) -> bool:
    """Stripe-Signature: t=<unix>,v1=<hex hmac-sha256 of 't.payload'> (any v1 may match)."""
    if not header or not secret:
        return False
    parts: dict[str, list[str]] = {}
    for item in header.split(","):
        k, _, v = item.strip().partition("=")
        parts.setdefault(k, []).append(v)
    try:
        ts = int(parts.get("t", [""])[0])
    except ValueError:
        return False
    if abs((now or time.time()) - ts) > SIGNATURE_TOLERANCE_SECONDS:
        return False
    expected = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, sig) for sig in parts.get("v1", []))


# --- outbox handlers -----------------------------------------------------------------

@handler("stripe", "expire_checkout")
def _expire_job(job: dict) -> None:
    expire_checkout_session(job["payload"]["checkout_session_id"])


@handler("stripe", "promo_sync")
def _promo_sync_job(job: dict) -> None:
    """Make Stripe match a DC- promo code (0041; the 12/29 meeting: the code is made once and lives in Stripe too).
    An active code gets its own coupon (percent or dollars off, redeemable until the end date) and, when it isn't
    limited to some courses, a promotion code with the same name; a changed end date makes a new pair; a stopped
    or ended code's promotion code is switched off. The booking engine still checks every rule first."""
    from sqlalchemy import text as sql

    from .. import db
    from datetime import datetime, timezone
    c = db.fetch_one("SELECT * FROM discount_codes WHERE id = :i", i=job["payload"]["discount_code_id"])
    if c is None:
        return
    live = c["status"] == "active" and c["expires_at"] > datetime.now(timezone.utc)
    old_promo = c.get("stripe_promotion_code_id")
    if not live:
        if old_promo:
            _call("POST", f"promotion_codes/{old_promo}", [("active", "false")],
                  idempotency_key=f"promo-off-{old_promo}")
        return
    stamp = int(c["expires_at"].timestamp())
    tag = f"{c['code']}-{stamp}-{c['max_uses'] or 0}"
    fields = [("duration", "once"), ("redeem_by", str(stamp)), ("name", c["code"][:40]),
              ("metadata[nbc_code]", c["code"])]
    fields += [("percent_off", str(c["percent_off"]))] if c["percent_off"] else \
        [("amount_off", str(c["amount_off_cents"])), ("currency", "usd")]
    coupon = _call("POST", "coupons", fields, idempotency_key=f"dc-coupon-{tag}")
    promo_id = None
    if not c["course_family_ids"]:
        if old_promo:
            _call("POST", f"promotion_codes/{old_promo}", [("active", "false")],
                  idempotency_key=f"promo-off-{old_promo}")
        pf = [("coupon", coupon["id"]), ("code", c["code"]), ("expires_at", str(stamp)),
              ("metadata[nbc_code]", c["code"])]
        if c["max_uses"]:
            pf.append(("max_redemptions", str(c["max_uses"])))
        promo_id = _call("POST", "promotion_codes", pf, idempotency_key=f"dc-promo-{tag}")["id"]
    with db.transaction() as conn:
        conn.execute(sql("""UPDATE discount_codes SET stripe_coupon_id = :c, stripe_promotion_code_id = :p,
                                   updated_at = now() WHERE id = :i"""),
                     {"c": coupon["id"], "p": promo_id, "i": c["id"]})
