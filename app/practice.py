"""Practice bookings on the real schedule (test site only, never the live site).

The test site's classes, locations, courses, prices and instructors come from Airtable (read only). This puts
made-up students on them, so every Ops Hub desk that used to read Enrollware has something to show: paid, phone
and invoice seats, people waiting for full classes, kits to post, finished classes with attendance, cancellations
and refunds, students in cancelled classes, moves between dates, card disputes and extra pay for instructors.

Nobody can be reached through it:
  * every student and buyer has a made-up address at @students.example.test (.test addresses can't receive mail)
    and a 555-01xx phone number (reserved for fiction);
  * rows are written straight into the database: nothing is queued for GHL or Stripe while loading;
  * acting on them later is stopped too: GHL is never sent a .test address (ghl.upsert_contact), and refunds of
    these payments (which never went through Stripe) are settled here without calling Stripe.

The same classes get the same students each time (the random choices are seeded by the class). "Remove" deletes
everything with a practice address, wherever it ended up (moved to an invented test class included).
"""

from __future__ import annotations

import json
import random
from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

from . import db
from .testdata import PREFIX, TestDataError, _audit, refused

DOMAIN = "students.example.test"
PRACTICE = "Practice:"                    # start of every note and extra-pay reason made here
DISPUTE_PREFIX = "dp_practice_"
KIT, LAMCARD = "practice-kit", "practice-lamcard"
MAX_DISPUTES = 6
PAY_MARK = "practice"                     # pay_records.qbo_reference of the pay lines made here

FIRST = ["Avery", "Jordan", "Riley", "Casey", "Morgan", "Taylor", "Jamie", "Drew", "Skyler", "Rowan", "Emerson",
         "Hayden", "Parker", "Reese", "Sage", "Quinn", "Blair", "Dakota", "Finley", "Harper", "Kendall", "Logan",
         "Marley", "Noel", "Oakley", "Peyton", "Remy", "Shay", "Tatum", "Wren", "Ari", "Bailey", "Cameron", "Devon",
         "Ellis", "Frankie", "Gray", "Indy", "Jules", "Kai", "Lane", "Milan", "Nico", "Ocean", "Phoenix", "River",
         "Sasha", "Toby", "Val", "Zion"]
LAST = ["Quinn", "Blake", "Moss", "Hart", "Lane", "Reed", "Cole", "Park", "Ford", "Shaw", "Price", "Cross", "Wade",
        "Grant", "Holt", "Ellis", "Nash", "Rhodes", "Stone", "Vale", "Brooks", "Pierce", "Dunn", "Frost", "Hale",
        "Kerr", "Lowe", "Marsh", "North", "Oliver", "Banks", "Carr", "Doyle", "Eaton", "Fox", "Gale", "Hunt", "Irwin",
        "Joyce", "Knox", "Lyle", "Mercer", "Noble", "Orton", "Pace", "Rowe", "Sloan", "Tate", "Vance", "Webb"]
STREETS = ["Maple St", "Oak Ave", "Cedar Ln", "Pine St", "Elm Dr", "Willow Way", "Birch Rd", "Spruce Ct",
           "Chestnut St", "Hickory Ln", "Magnolia Ave", "Laurel Dr", "Juniper Way", "Aspen Ct", "Poplar St"]
COMPANIES = ["Sunrise Daycare", "Lakeside Dental", "Northside Gym", "Bright Start Preschool", "Harbor Fitness",
             "Summit Home Care", "Riverbend Schools", "Greenway Pool Club"]
NOTES = ["Asked for a receipt for their employer.", "Needs the class address texted again.",
         "Running late; told them to call the instructor.", "Wants to move if a Saturday opens up.",
         "Paid by company card; send the invoice to their manager.", "Asked about the renewal date on their card."]


def _ago(days: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days)


# --- What's loaded --------------------------------------------------------------------------------------------

def summary() -> dict:
    """How much practice data is loaded (all zeros when none)."""
    return db.fetch_one("""
        SELECT (SELECT count(*) FROM registrations WHERE attendee_email LIKE :d) AS seats,
               (SELECT count(DISTINCT session_id) FROM registrations WHERE attendee_email LIKE :d) AS classes,
               (SELECT count(*) FROM orders WHERE buyer_email LIKE :d) AS bookings,
               (SELECT count(*) FROM waitlist_entries WHERE email LIKE :d) AS waiting,
               (SELECT count(*) FROM addon_shipments sh JOIN order_addons oa ON oa.id = sh.order_addon_id
                  JOIN orders o ON o.id = oa.order_id WHERE o.buyer_email LIKE :d) AS shipments,
               (SELECT count(*) FROM payment_disputes WHERE stripe_dispute_id LIKE :dp) AS disputes,
               (SELECT count(*) FROM pay_adjustments WHERE reason LIKE :pr) AS pay_lines,
               (SELECT count(*) FROM pay_records WHERE qbo_reference = :pm) AS pay_records
    """, d="%@" + DOMAIN, dp=DISPUTE_PREFIX + "%", pr=PRACTICE + "%", pm=PAY_MARK) or {}


# --- Loading --------------------------------------------------------------------------------------------------

def load(user_id: int, *, days_back: int = 45, days_ahead: int = 60, per_city: int = 14, max_classes: int = 450,
         again: bool = False) -> dict:
    """Put practice students on real classes from `days_back` days ago to `days_ahead` days ahead (up to `per_city`
    classes a city, `max_classes` in all). Already loaded: nothing changes unless `again` (remove, then load)."""
    why = refused()
    if why:
        raise TestDataError(why)
    if not user_id:
        raise TestDataError("No admin account to record the practice bookings against.")
    before = summary()
    if before.get("seats") and not again:
        add_pay_records()
        return {**summary(), "skipped": True}
    removed = remove(user_id)["seats"] if before.get("seats") else 0

    with db.transaction() as conn:
        kit, lamcard = _addon(conn, KIT, user_id), _addon(conn, LAMCARD, user_id)
    classes = db.fetch_all("""
        SELECT * FROM (
          SELECT s.id, s.public_id, s.starts_at, s.ends_at, s.status, s.delivery_mode, s.course_family_id, s.metro_id,
                 m.name AS city, m.state_code, m.booking_system, av.seat_limit, av.seats_left,
                 row_number() OVER (PARTITION BY s.metro_id ORDER BY md5(CAST(s.id AS text))) AS n
            FROM sessions s
            JOIN metros m ON m.id = s.metro_id
            JOIN session_availability av ON av.session_id = s.id
           WHERE s.slug NOT LIKE :p AND s.slug NOT LIKE 'nbc-dbl-%' AND s.slug NOT LIKE 'nbc-wl-%' AND m.is_active
             AND s.starts_at >= now() - make_interval(days => :back)
             AND s.starts_at < now() + make_interval(days => :ahead)
             AND EXISTS (SELECT 1 FROM session_products sp WHERE sp.session_id = s.id AND sp.is_offered)) x
         WHERE n <= :per ORDER BY md5(CAST(id AS text)) LIMIT :max
    """, p=PREFIX + "%", back=days_back, ahead=days_ahead, per=per_city, max=max_classes)

    done = {"classes": 0, "seats": 0, "waiting": 0, "skipped_classes": 0}
    disputes = 0
    for c in classes:
        try:
            with db.transaction() as conn:
                f = _Filler(conn, c, user_id, kit, lamcard, disputes_left=MAX_DISPUTES - disputes)
                f.fill()
            disputes += f.disputes
            done["classes"] += 1 if f.seats or f.waiting else 0
            done["seats"] += f.seats
            done["waiting"] += f.waiting
        except DBAPIError as exc:       # the database refused something for this class: leave it out, carry on
            done["skipped_classes"] += 1
            done.setdefault("first_refusal", str(getattr(exc, "orig", exc)).splitlines()[0][:300])
    with db.transaction() as conn:
        _moves(conn, user_id)
        _audit(conn, "test_data.practice_load", {**done, "removed_before": removed})
    return {**summary(), "skipped": False, "removed_before": removed,
            "skipped_classes": done["skipped_classes"], "first_refusal": done.get("first_refusal")}


def _addon(conn: Connection, code: str, user_id: int) -> dict:
    """The add-on practice seats buy: one that's posted to the customer (a kit), and a LamCard. Uses the test site's
    own if it has one, else a hidden practice one (never shown on booking pages)."""
    want = "%kit%" if code == KIT else "%lam%"
    row = conn.execute(text("""
        SELECT id, name, price_cents FROM addons WHERE ships AND name ILIKE :w ORDER BY code = :c DESC, id LIMIT 1
    """), {"w": want, "c": code}).mappings().first()
    if row:
        return dict(row)
    name, price, desc = (("Training kit (KIT)", 2500, "Practice add-on for the test site: a kit posted to the student.")
                         if code == KIT else
                         ("LamCard (laminated wallet card)", 1000, "Practice add-on for the test site: a wallet card "
                                                                  "posted after the class."))
    return dict(conn.execute(text("""
        INSERT INTO addons (code, name, description, price_cents, per, show_on_booking_page, ships, created_by_user_id)
        VALUES (:c, :n, :d, :p, 'seat', false, true, :u)
        ON CONFLICT (code) DO UPDATE SET ships = true
        RETURNING id, name, price_cents
    """), {"c": code, "n": name, "d": desc, "p": price, "u": user_id}).mappings().one())


class _Filler:
    """One class's practice students."""

    def __init__(self, conn: Connection, c: dict, user_id: int, kit: dict, lamcard: dict, *, disputes_left: int):
        self.conn, self.c, self.uid, self.kit, self.lamcard = conn, c, user_id, kit, lamcard
        self.rng = random.Random(c["id"] * 7919 + 13)
        self.now = datetime.now(timezone.utc)
        self.past = c["starts_at"] <= self.now
        self.products = [dict(p) for p in conn.execute(text("""
            SELECT product_id, price_cents FROM session_products WHERE session_id = :s AND is_offered ORDER BY price_cents
        """), {"s": c["id"]}).mappings()]
        self.lead = conn.execute(text("""
            SELECT id, instructor_id FROM assignments WHERE session_id = :s AND status IN ('assigned', 'completed')
             ORDER BY role = 'lead' DESC LIMIT 1"""), {"s": c["id"]}).mappings().first()
        self.n = 0
        self.seats = self.waiting = self.disputes = 0
        self.disputes_left = disputes_left

    # -- the class --
    def fill(self) -> None:
        c, rng = self.c, self.rng
        if c["status"] == "cancelled":
            if not self.past:                                   # students still to move (CS - Cancellations)
                for _ in range(min(rng.randint(1, 4), c["seat_limit"])):
                    self._seat("displaced")
            return
        room = max(int(c["seats_left"] or 0), 0)
        if self.past:
            want = round(c["seat_limit"] * rng.uniform(0.4, 1.0))
        elif c["booking_system"] != "engine" or c["starts_at"] < self.now + timedelta(hours=3):
            return                                              # the database only sells seats in classes on sale
        else:
            want = c["seat_limit"] if rng.random() < 0.12 else round(c["seat_limit"] * rng.uniform(0.15, 0.85))
        want = min(want - (c["seat_limit"] - room), room)       # what's already sold counts
        while want > 0:
            roll = rng.random()
            if not self.past and roll < 0.08 and want >= 2:
                want -= self._invoice(min(want, rng.randint(2, 4)))
            elif roll < 0.13 and want >= 2:
                want -= self._group(2)
            else:
                want -= self._single("phone" if roll < 0.22 else "web")
        if not self.past and room and self.seats >= room:       # full: people waiting, up to the class's list limit
            space = self.conn.execute(text("""
                SELECT s.waitlist_limit - COALESCE((SELECT sum(party_size) FROM waitlist_entries w
                                                      WHERE w.session_id = s.id AND w.status IN ('waiting', 'offered')), 0)
                  FROM sessions s WHERE s.id = :s"""), {"s": c["id"]}).scalar() or 0
            for _ in range(min(rng.randint(1, 3), space)):
                space -= self._wait(max_party=space)
        if self.past and self.lead:
            self._pay_record()
            if rng.random() < 0.08:
                self._pay_line()

    # -- people --
    def _who(self) -> tuple[str, str, str, str]:
        self.n += 1
        first, last = self.rng.choice(FIRST), self.rng.choice(LAST)
        email = f"{first}.{last}.{self.c['id']}x{self.n}@{DOMAIN}".lower()
        return first, last, email, f"+1555555{self.rng.randint(100, 199):04d}"

    def _person(self, first: str, last: str, email: str, phone: str | None) -> int:
        pid = self.conn.execute(text("SELECT id FROM people WHERE email = :e ORDER BY id LIMIT 1"), {"e": email}).scalar()
        return pid or self.conn.execute(text("""
            INSERT INTO people (first_name, last_name, email, phone_e164) VALUES (:f, :l, :e, :p) RETURNING id
        """), {"f": first, "l": last, "e": email, "p": phone}).scalar_one()

    def _when(self) -> datetime:
        """When it was booked: before the class, never in the future."""
        start = self.c["starts_at"]
        return min(start - timedelta(days=self.rng.uniform(1, 35)), self.now - timedelta(hours=self.rng.uniform(1, 72)))

    # -- bookings --
    def _order(self, buyer, *, channel: str, total: int, paid: bool, at: datetime, company: str | None = None) -> int:
        oid = self.conn.execute(text("""
            INSERT INTO orders (channel, status, buyer_first_name, buyer_last_name, buyer_email, buyer_phone_e164,
                                buyer_company, po_number, invoice_due_on, subtotal_cents, total_cents, amount_paid_cents,
                                livemode, created_at, paid_at, created_by_user_id, saved_card_brand, saved_card_last4,
                                card_saved_at, saved_payment_method_id, stripe_customer_id)
            VALUES (:ch, CASE WHEN :paid THEN 'paid' ELSE 'awaiting_payment' END, :f, :l, :e, :ph, :co,
                    CASE WHEN CAST(:co AS text) IS NOT NULL THEN 'PO-PRACTICE-' || CAST(:n AS text) END,
                    CASE WHEN NOT :paid THEN CAST(:at AS timestamptz)::date + 30 END, :t, :t,
                    CASE WHEN :paid THEN :t ELSE 0 END, false, :at, CASE WHEN :paid THEN CAST(:at AS timestamptz) END,
                    CASE WHEN :ch <> 'web' THEN CAST(:u AS bigint) END,
                    CASE WHEN :card THEN 'visa' END, CASE WHEN :card THEN '4242' END,
                    CASE WHEN :card THEN CAST(:at AS timestamptz) END,
                    CASE WHEN :card THEN CAST(:pm AS text) END, CASE WHEN :card THEN CAST(:cus AS text) END)
            RETURNING id
        """), {"ch": channel, "paid": paid, "f": buyer[0], "l": buyer[1], "e": buyer[2], "ph": buyer[3], "co": company,
               "n": self.rng.randint(1000, 9999), "t": total, "at": at, "u": self.uid,
               "card": paid and channel == "web" and self.rng.random() < 0.3,
               "pm": f"pm_practice_{self.rng.getrandbits(48):012x}", "cus": f"cus_practice_{self.rng.getrandbits(48):012x}",
               }).scalar_one()
        pid = self._person(*buyer)
        self.conn.execute(text("UPDATE orders SET buyer_person_id = :p WHERE id = :o"), {"p": pid, "o": oid})
        self.conn.execute(text("UPDATE people SET first_order_id = COALESCE(first_order_id, :o) WHERE id = :p"),
                          {"o": oid, "p": pid})
        if paid:
            pay = self.conn.execute(text("""
                INSERT INTO payments (order_id, method, status, amount_cents, received_at, livemode, created_at)
                VALUES (:o, 'card', 'succeeded', :t, :at, false, :at)      -- online, or a phone payment link
                RETURNING id
            """), {"o": oid, "t": total, "at": at}).scalar_one()
            if channel == "web" and self.past and self.disputes_left > 0 and self.rng.random() < 0.02:
                self._dispute(oid, pay, total, at)
        return oid

    def _seat(self, status: str, order_id: int | None = None, buyer=None, *, product: dict | None = None,
              at: datetime | None = None, paid: bool = True) -> int:
        """One seat. With no order, the student books and pays for themself."""
        p = product or self.rng.choice(self.products)
        at = at or self._when()
        who = buyer or self._who()
        if order_id is None:
            order_id = self._order(who, channel="web", total=p["price_cents"], paid=True, at=at)
        pid = self._person(*who)
        cancelled = status in ("cancelled", "forfeited")
        rid = self.conn.execute(text("""
            INSERT INTO registrations (order_id, session_id, product_id, person_id, attendee_first_name,
                                       attendee_last_name, attendee_email, attendee_phone_e164, unit_price_cents,
                                       status, confirmed_at, amount_paid_cents, created_at, completed_at, checked_in_at,
                                       cancelled_at, cancel_reason_code, cancel_reason, reg_type)
            VALUES (:o, :s, :p, :pid, :f, :l, :e, :ph, :c, :st,
                    CASE WHEN :st <> 'awaiting_payment' THEN CAST(:at AS timestamptz) END,
                    CASE WHEN :paid THEN :c ELSE 0 END, :at,
                    CASE WHEN :st = 'completed' THEN CAST(:end AS timestamptz) END,
                    CASE WHEN :st = 'completed' THEN CAST(:start AS timestamptz) END,
                    CASE WHEN :cx THEN CAST(:start AS timestamptz) - interval '2 days' END,
                    CASE WHEN :st = 'cancelled' THEN 'customer_request' WHEN :st = 'forfeited' THEN 'late_notice' END,
                    CASE WHEN :cx THEN 'Practice booking' END, :rt)
            RETURNING id
        """), {"o": order_id, "s": self.c["id"], "p": p["product_id"], "pid": pid, "f": who[0], "l": who[1],
               "e": who[2], "ph": who[3], "c": p["price_cents"], "st": status, "at": at, "paid": paid,
               "end": self.c["ends_at"], "start": self.c["starts_at"], "cx": cancelled,
               "rt": "existing" if self.rng.random() < 0.25 else "new"}).scalar_one()
        if status not in ("cancelled", "forfeited", "displaced"):
            self.seats += 1
        if status in ("completed", "no_show"):
            self.conn.execute(text("""
                INSERT INTO attendance_marks (registration_id, mark, marked_by_user_id, marked_at)
                VALUES (:r, :m, :u, :at)
            """), {"r": rid, "m": "complete" if status == "completed" else "no_show", "u": self.uid,
                   "at": self.c["ends_at"]})
        if status == "cancelled" and paid:
            self._refund(order_id, rid, p["price_cents"], done=True)
        if self.rng.random() < 0.05:
            self.conn.execute(text("INSERT INTO notes (registration_id, author_user_id, body, created_at) "
                                   "VALUES (:r, :u, :b, :at)"),
                              {"r": rid, "u": self.uid, "b": f"{PRACTICE} {self.rng.choice(NOTES)}", "at": at})
        self._addons(order_id, rid, status, who)
        return rid

    def _status(self) -> str:
        if not self.past:
            return "confirmed"
        r = self.rng.random()
        return "completed" if r < 0.85 else "no_show" if r < 0.92 else "cancelled" if r < 0.97 else "forfeited"

    def _single(self, channel: str) -> int:
        p = self.rng.choice(self.products)
        at = self._when()
        who = self._who()
        order = self._order(who, channel=channel, total=p["price_cents"], paid=True, at=at)
        st = self._status()
        rid = self._seat(st, order, who, product=p, at=at)
        if not self.past and channel == "web" and self.rng.random() < 0.02:
            self._refund(order, rid, min(2000, p["price_cents"]), done=False)
        return 0 if st in ("cancelled", "forfeited") else 1

    def _group(self, n: int) -> int:
        """Someone books and pays for n people (an employer or a parent)."""
        p = self.rng.choice(self.products)
        at = self._when()
        buyer = self._who()
        order = self._order(buyer, channel="web", total=n * p["price_cents"], paid=True, at=at,
                            company=self.rng.choice(COMPANIES) if self.rng.random() < 0.5 else None)
        taken = 0
        for _ in range(n):
            st = self._status()
            self._seat(st, order, self._who(), product=p, at=at)
            taken += 0 if st in ("cancelled", "forfeited") else 1
        return taken

    def _invoice(self, n: int) -> int:
        """An employer's seats on an invoice due in 30 days, not paid yet."""
        p = self.rng.choice(self.products)
        at = self._when()
        order = self._order(self._who(), channel="invoice", total=n * p["price_cents"], paid=False, at=at,
                            company=self.rng.choice(COMPANIES))
        for _ in range(n):
            self._seat("awaiting_payment", order, self._who(), product=p, at=at, paid=False)
        return n

    def _addons(self, order_id: int, rid: int, status: str, who) -> None:
        """A kit for some blended seats, a LamCard for some others; posted ones have an address."""
        r = self._addon_roll()
        addon = self.kit if self.c["delivery_mode"] == "blended" and r < 0.35 else self.lamcard if r > 0.9 else None
        if addon is None or status in ("displaced", "cancelled", "forfeited"):
            return
        paid = status != "awaiting_payment"
        oa = self.conn.execute(text("""
            INSERT INTO order_addons (order_id, addon_id, registration_id, name, unit_price_cents, amount_paid_cents, status)
            VALUES (:o, :a, :r, :n, :p, CASE WHEN :paid THEN :p ELSE 0 END, CASE WHEN :paid THEN 'paid' ELSE 'pending' END)
            ON CONFLICT ON CONSTRAINT order_addons_one_per_seat DO NOTHING RETURNING id
        """), {"o": order_id, "a": addon["id"], "r": rid, "n": addon["name"], "p": addon["price_cents"],
               "paid": paid}).scalar()
        if not oa:
            return
        self.conn.execute(text("""
            UPDATE orders SET subtotal_cents = subtotal_cents + :p, total_cents = total_cents + :p,
                   amount_paid_cents = amount_paid_cents + CASE WHEN :paid THEN :p ELSE 0 END WHERE id = :o
        """), {"p": addon["price_cents"], "paid": paid, "o": order_id})
        self.conn.execute(text("""
            UPDATE payments SET amount_cents = amount_cents + :p WHERE id = (SELECT min(id) FROM payments WHERE order_id = :o)
        """), {"p": addon["price_cents"], "o": order_id})
        sent = self.past or self.c["starts_at"] < self.now + timedelta(days=7)
        sent = sent and self.rng.random() < 0.8
        state = self.c["state_code"] if len(self.c["state_code"] or "") == 2 else "VA"
        self.conn.execute(text("""
            INSERT INTO addon_shipments (order_addon_id, ship_to_name, address_line1, city, state_code, postal_code,
                                         status, carrier, tracking_number, shipped_on, shipped_by_user_id)
            VALUES (:oa, :name, :l1, :city, :st, :zip, :status, CASE WHEN :sent THEN 'USPS' END,
                    CASE WHEN :sent THEN 'TEST' || :trk END,
                    CASE WHEN :sent THEN CAST(:on AS date) END, CASE WHEN :sent THEN :u END)
        """), {"oa": oa, "name": f"{who[0]} {who[1]}", "l1": f"{self.rng.randint(10, 9899)} {self.rng.choice(STREETS)}",
               "city": self.c["city"], "st": state, "zip": f"{self.rng.randint(10000, 99899)}",
               "status": "shipped" if sent else "to_ship", "sent": sent, "trk": f"{self.rng.randint(10**9, 10**10 - 1)}",
               "on": (min(self.c["starts_at"], self.now) - timedelta(days=self.rng.randint(1, 5))).date(),
               "u": self.uid})

    def _addon_roll(self) -> float:
        return self.rng.random()

    def _refund(self, order_id: int, rid: int | None, cents: int, *, done: bool) -> None:
        pay = self.conn.execute(text("SELECT min(id) FROM payments WHERE order_id = :o"), {"o": order_id}).scalar()
        if not pay:
            return
        if done:
            self.conn.execute(text("""
                INSERT INTO refunds (order_id, payment_id, registration_id, amount_cents, reason, source, status,
                                     requested_by_user_id, processed_at, note)
                VALUES (:o, :p, :r, :a, 'customer_cancel', 'console', 'succeeded', :u, now(), :n)
            """), {"o": order_id, "p": pay, "r": rid, "a": cents, "u": self.uid, "n": f"{PRACTICE} refunded on cancelling"})
            if rid:
                self.conn.execute(text("UPDATE registrations SET amount_refunded_cents = :a WHERE id = :r"),
                                  {"a": cents, "r": rid})
            self.conn.execute(text("""
                UPDATE orders SET amount_refunded_cents = amount_refunded_cents + :a,
                       status = CASE WHEN amount_refunded_cents + :a >= amount_paid_cents THEN 'refunded'
                                     ELSE 'partially_refunded' END WHERE id = :o
            """), {"a": cents, "o": order_id})
        else:
            self.conn.execute(text("""
                INSERT INTO refunds (order_id, payment_id, registration_id, amount_cents, reason, source, status,
                                     requires_manager_approval, requested_by_user_id, note)
                VALUES (:o, :p, :r, :a, 'goodwill', 'console', 'requested', true, :u, :n)
            """), {"o": order_id, "p": pay, "r": rid, "a": cents, "u": self.uid, "n": f"{PRACTICE} waiting for a manager"})

    def _dispute(self, order_id: int, payment_id: int, cents: int, at: datetime) -> None:
        self.disputes_left -= 1
        self.disputes += 1
        status = self.rng.choice(["needs_response", "needs_response", "under_review", "won", "lost"])
        closed = status in ("won", "lost")
        opened = at + timedelta(days=self.rng.randint(10, 40))
        opened = min(opened, self.now - timedelta(days=1))
        self.conn.execute(text("""
            INSERT INTO payment_disputes (stripe_dispute_id, payment_id, order_id, amount_cents, reason, status,
                                          evidence_due_by, opened_at, closed_at, livemode, raw)
            VALUES (:id, :p, :o, :a, :why, :st, CAST(:op AS timestamptz) + interval '21 days', :op,
                    CASE WHEN :closed THEN CAST(:op AS timestamptz) + interval '30 days' END, false, CAST(:raw AS jsonb))
        """), {"id": f"{DISPUTE_PREFIX}{order_id}", "p": payment_id, "o": order_id, "a": cents,
               "why": self.rng.choice(["fraudulent", "product_not_received", "duplicate", "subscription_canceled"]),
               "st": status, "op": opened, "closed": closed, "raw": json.dumps({"practice": True})})
        if not closed or status == "lost":
            self.conn.execute(text("UPDATE payments SET status = 'disputed', disputed_at = :op WHERE id = :p"),
                              {"op": opened, "p": payment_id})

    def _wait(self, *, max_party: int = 2) -> int:
        if max_party < 1:
            return 0
        party = 1 if max_party == 1 or self.rng.random() < 0.8 else 2
        first, last, email, phone = self._who()
        pid = self._person(first, last, email, phone)
        mins = self.rng.randint(30, 60 * 24 * 5)
        self.conn.execute(text("""
            INSERT INTO waitlist_entries (session_id, preferred_product_id, person_id, first_name, last_name, email,
                                          phone_e164, party_size, joined_at, status_changed_at)
            VALUES (:s, :p, :pid, :f, :l, :e, :ph, :n, now() - make_interval(mins => :m), now() - make_interval(mins => :m))
        """), {"s": self.c["id"], "p": self.rng.choice(self.products)["product_id"], "pid": pid, "f": first, "l": last,
               "e": email, "ph": phone, "n": party, "m": mins})
        self.waiting += 1
        return party

    def _pay_record(self) -> None:
        """The instructor's pay for a finished class (normally made when they finish it in the portal)."""
        rate = self.conn.execute(text("""
            SELECT coalesce(a.rate_cents, rc.rate_cents) FROM assignments a JOIN sessions s ON s.id = a.session_id
              LEFT JOIN rate_card rc ON rc.course_family_id = s.course_family_id AND rc.role = a.role
                                    AND rc.effective @> s.local_date
             WHERE a.id = :a"""), {"a": self.lead["id"]}).scalar()
        status = self.rng.choice(["pending", "approved", "paid", "paid"])
        self.conn.execute(text("""
            INSERT INTO pay_records (assignment_id, instructor_id, session_id, role, amount_cents, status, qbo_reference)
            SELECT a.id, a.instructor_id, a.session_id, a.role, :amt, :st, :ref FROM assignments a WHERE a.id = :a
            ON CONFLICT (assignment_id) DO NOTHING
        """), {"a": self.lead["id"], "amt": rate if rate is not None else 7500, "st": status, "ref": PAY_MARK})

    def _pay_line(self) -> None:
        kind, why, cents = self.rng.choice([("travel", "travel over 50 miles", 4000), ("extra_pay", "large class", 2500),
                                            ("helper", "helper instructor for skills", 5000),
                                            ("correction", "last week's class paid short", 1500)])
        paid = self.rng.random() < 0.4
        self.conn.execute(text("""
            INSERT INTO pay_adjustments (instructor_id, session_id, kind, amount_cents, reason, status, paid_at,
                                         created_by_user_id, decided_by_user_id, created_at)
            VALUES (:i, :s, :k, :a, :r, :st, CASE WHEN :paid THEN now() END, :u, CASE WHEN :paid THEN :u END, :at)
        """), {"i": self.lead["instructor_id"], "s": self.c["id"], "k": kind, "a": cents, "r": f"{PRACTICE} {why}",
               "st": "paid" if paid else "to_pay", "paid": paid, "u": self.uid, "at": self.c["ends_at"]})


def _moves(conn: Connection, user_id: int) -> None:
    """A few practice students moved from another date of the same course in the same city (history only: the
    seat is where it is now)."""
    rows = conn.execute(text("""
        SELECT r.id, r.session_id, r.product_id, o.id AS other, sp.product_id AS other_product
          FROM registrations r
          JOIN sessions s ON s.id = r.session_id
          JOIN LATERAL (SELECT x.id FROM sessions x WHERE x.metro_id = s.metro_id AND x.course_family_id = s.course_family_id
                          AND x.id <> s.id AND x.starts_at BETWEEN s.starts_at - interval '30 days' AND s.starts_at
                        ORDER BY x.starts_at DESC LIMIT 1) o ON true
          JOIN LATERAL (SELECT product_id FROM session_products WHERE session_id = o.id ORDER BY price_cents LIMIT 1) sp ON true
         WHERE r.attendee_email LIKE :d AND r.status = 'completed'      -- history only (classes that happened)
           AND NOT EXISTS (SELECT 1 FROM registration_transfers t WHERE t.registration_id = r.id)
         ORDER BY md5(CAST(r.id AS text)) LIMIT 25
    """), {"d": "%@" + DOMAIN}).mappings().all()
    for r in rows:
        conn.execute(text("""
            INSERT INTO registration_transfers (registration_id, from_session_id, from_product_id, to_session_id,
                                                to_product_id, reason, via, performed_by_user_id)
            VALUES (:r, :f, :fp, :t, :tp, 'customer_request', 'console', :u)
        """), {"r": r["id"], "f": r["other"], "fp": r["other_product"], "t": r["session_id"], "tp": r["product_id"],
               "u": user_id})


def add_pay_records() -> int:
    """Pay records for finished practice classes that have a lead instructor but no pay yet (a set loaded before
    pay records were added, or a lead named in Airtable since). Returns how many were added."""
    import random
    rows = db.fetch_all("""
        SELECT a.id, coalesce(a.rate_cents, rc.rate_cents, 7500) AS amt
          FROM assignments a JOIN sessions s ON s.id = a.session_id
          LEFT JOIN rate_card rc ON rc.course_family_id = s.course_family_id AND rc.role = a.role
                                AND rc.effective @> s.local_date
         WHERE a.role = 'lead' AND a.status IN ('assigned', 'completed') AND s.starts_at < now()
           AND EXISTS (SELECT 1 FROM registrations r WHERE r.session_id = s.id AND r.attendee_email LIKE :d)
           AND NOT EXISTS (SELECT 1 FROM pay_records p WHERE p.assignment_id = a.id)
    """, d="%@" + DOMAIN)
    with db.transaction() as conn:
        for r in rows:
            conn.execute(text("""
                INSERT INTO pay_records (assignment_id, instructor_id, session_id, role, amount_cents, status, qbo_reference)
                SELECT a.id, a.instructor_id, a.session_id, a.role, :amt, :st, :ref FROM assignments a WHERE a.id = :a
                ON CONFLICT (assignment_id) DO NOTHING
            """), {"a": r["id"], "amt": r["amt"], "st": random.Random(r["id"]).choice(["pending", "approved", "paid", "paid"]),
                   "ref": PAY_MARK})
    return len(rows)


# --- Removing -------------------------------------------------------------------------------------------------

_REMOVE = """
CREATE TEMP TABLE pr_o ON COMMIT DROP AS
  SELECT id FROM orders WHERE buyer_email LIKE '%@{d}'
  UNION SELECT order_id FROM registrations WHERE attendee_email LIKE '%@{d}';
INSERT INTO pr_o SELECT id FROM orders WHERE parent_order_id IN (SELECT id FROM pr_o) EXCEPT SELECT id FROM pr_o;
CREATE TEMP TABLE pr_r ON COMMIT DROP AS SELECT id FROM registrations WHERE order_id IN (SELECT id FROM pr_o);
CREATE TEMP TABLE pr_w ON COMMIT DROP AS SELECT id FROM waitlist_entries WHERE email LIKE '%@{d}';
CREATE TEMP TABLE pr_wo ON COMMIT DROP AS SELECT id FROM waitlist_offers WHERE waitlist_entry_id IN (SELECT id FROM pr_w);
CREATE TEMP TABLE pr_h ON COMMIT DROP AS
  SELECT id FROM seat_holds WHERE order_id IN (SELECT id FROM pr_o)
  UNION SELECT seat_hold_id FROM waitlist_offers WHERE id IN (SELECT id FROM pr_wo) AND seat_hold_id IS NOT NULL;
INSERT INTO pr_o SELECT order_id FROM waitlist_offers WHERE id IN (SELECT id FROM pr_wo) AND order_id IS NOT NULL
  EXCEPT SELECT id FROM pr_o;
CREATE TEMP TABLE pr_rf ON COMMIT DROP AS
  SELECT id FROM refunds WHERE order_id IN (SELECT id FROM pr_o) OR registration_id IN (SELECT id FROM pr_r);
CREATE TEMP TABLE pr_p ON COMMIT DROP AS
  SELECT id FROM people WHERE email LIKE '%@{d}'
     AND NOT EXISTS (SELECT 1 FROM user_accounts a WHERE a.person_id = people.id);

UPDATE outbox_jobs SET status = 'cancelled', last_error = 'Practice booking removed.'
 WHERE status NOT IN ('succeeded', 'cancelled')
   AND ((entity_type = 'registration' AND entity_id IN (SELECT id FROM pr_r))
     OR (entity_type = 'order' AND entity_id IN (SELECT id FROM pr_o))
     OR (entity_type = 'waitlist_entry' AND entity_id IN (SELECT id FROM pr_w))
     OR (entity_type = 'refund' AND entity_id IN (SELECT id FROM pr_rf)));
DELETE FROM action_tokens WHERE registration_id IN (SELECT id FROM pr_r) OR order_id IN (SELECT id FROM pr_o)
                             OR waitlist_offer_id IN (SELECT id FROM pr_wo);
DELETE FROM class_change_seats WHERE registration_id IN (SELECT id FROM pr_r);
DELETE FROM credit_redemptions WHERE order_id IN (SELECT id FROM pr_o) OR credit_code_id IN
  (SELECT id FROM credit_codes WHERE issued_to_email LIKE '%@{d}' OR source_registration_id IN (SELECT id FROM pr_r));
DELETE FROM credit_codes WHERE issued_to_email LIKE '%@{d}' OR source_registration_id IN (SELECT id FROM pr_r);
DELETE FROM corporate_code_uses WHERE registration_id IN (SELECT id FROM pr_r) OR order_id IN (SELECT id FROM pr_o);
DELETE FROM roster_signatures WHERE registration_id IN (SELECT id FROM pr_r);
DELETE FROM attendance_marks WHERE registration_id IN (SELECT id FROM pr_r);
DELETE FROM booking_answers WHERE registration_id IN (SELECT id FROM pr_r) OR order_id IN (SELECT id FROM pr_o);
DELETE FROM notes WHERE registration_id IN (SELECT id FROM pr_r) OR order_id IN (SELECT id FROM pr_o)
                     OR person_id IN (SELECT id FROM pr_p);
DELETE FROM addon_shipments WHERE order_addon_id IN (SELECT id FROM order_addons WHERE order_id IN (SELECT id FROM pr_o));
DELETE FROM order_addons WHERE registration_id IN (SELECT id FROM pr_r) OR order_id IN (SELECT id FROM pr_o);
UPDATE registration_transfers SET settlement_refund_id = NULL WHERE settlement_refund_id IN (SELECT id FROM pr_rf);
DELETE FROM refunds WHERE id IN (SELECT id FROM pr_rf);
DELETE FROM registration_transfers WHERE registration_id IN (SELECT id FROM pr_r)
                                      OR settlement_order_id IN (SELECT id FROM pr_o);
DELETE FROM payment_disputes WHERE order_id IN (SELECT id FROM pr_o) OR stripe_dispute_id LIKE '{dp}%'
                                OR payment_id IN (SELECT id FROM payments WHERE order_id IN (SELECT id FROM pr_o));
DELETE FROM payments WHERE order_id IN (SELECT id FROM pr_o);
UPDATE waitlist_entries SET sms_consent_id = NULL WHERE id IN (SELECT id FROM pr_w);
DELETE FROM consent_records WHERE order_id IN (SELECT id FROM pr_o) OR waitlist_entry_id IN (SELECT id FROM pr_w)
                               OR person_id IN (SELECT id FROM pr_p);
UPDATE registrations SET rebooked_from_registration_id = NULL WHERE rebooked_from_registration_id IN (SELECT id FROM pr_r);
DELETE FROM registrations WHERE id IN (SELECT id FROM pr_r);
DELETE FROM checkout_sessions WHERE order_id IN (SELECT id FROM pr_o) OR seat_hold_id IN (SELECT id FROM pr_h);
DELETE FROM waitlist_offers WHERE id IN (SELECT id FROM pr_wo);
DELETE FROM seat_holds WHERE id IN (SELECT id FROM pr_h);
DELETE FROM waitlist_entries WHERE id IN (SELECT id FROM pr_w);
UPDATE people SET first_order_id = NULL WHERE first_order_id IN (SELECT id FROM pr_o);
DELETE FROM order_attribution WHERE order_id IN (SELECT id FROM pr_o);
DELETE FROM orders WHERE id IN (SELECT id FROM pr_o);
DELETE FROM pay_adjustments WHERE reason LIKE '{pr}%';
DELETE FROM pay_records WHERE qbo_reference = '{pm}';
DELETE FROM people WHERE id IN (SELECT id FROM pr_p)
   AND NOT EXISTS (SELECT 1 FROM registrations r WHERE r.person_id = people.id)
   AND NOT EXISTS (SELECT 1 FROM orders o WHERE o.buyer_person_id = people.id)
   AND NOT EXISTS (SELECT 1 FROM waitlist_entries w WHERE w.person_id = people.id)
   AND NOT EXISTS (SELECT 1 FROM people x WHERE x.merged_into_person_id = people.id);
DELETE FROM addons a WHERE a.code IN ('{kit}', '{lam}')
   AND NOT EXISTS (SELECT 1 FROM order_addons oa WHERE oa.addon_id = a.id);
"""


def remove(user_id: int) -> dict:
    """Delete every practice student, booking, payment, refund, dispute, shipment, waiting-list entry and extra pay
    line (and the hidden practice add-ons). The classes stay: they're Airtable's."""
    why = refused()
    if why:
        raise TestDataError(why)
    before = summary()
    if not any(before.values()):
        return {**before, "removed": False}
    with db.transaction() as conn:
        with conn.connection.dbapi_connection.cursor() as cur:
            cur.execute(_REMOVE.format(d=DOMAIN, dp=DISPUTE_PREFIX, pr=PRACTICE, pm=PAY_MARK, kit=KIT, lam=LAMCARD))
        _audit(conn, "test_data.practice_remove", dict(before))
    return {**before, "removed": True}
