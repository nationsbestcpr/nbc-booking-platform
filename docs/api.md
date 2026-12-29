# The booking engine's API (`/api/v1`): access list

The NBC Ops Hub does the desk's work by calling the booking engine. The
booking app itself keeps only user management (the Superadmin), the
instructor portal and the student portal (with booking and checkout).

| Platform | Direction |
|---|---|
| NBC Ops Hub | Both ways. Every change goes through this API; since 12/18 reads may also come straight from Postgres with a read-only login (see below). The Ops Hub keeps no copy of booking data. |
| GHL | One way, engine → GHL, for messaging only. No instructor data. |
| Airtable | Read only, Airtable → engine (the sync). Nothing is written back for now. Instructor data (the Instructors table, Master Locations' and Class Schedule's instructor fields, Instructor Recruiting Needs) is synced in full since migration 0011. |

The same list is on **Superadmin → API keys** (read from the code, so it is
always current), and `GET /api/v1` answers without a key.

## Getting access

1. A Superadmin opens **Superadmin → API keys**, names the tool ("NBC Ops Hub"),
   ticks what it may do (the desk's permissions are ticked already) and makes
   the key. The key is shown **once**: put it in the Ops Hub's Replit Secrets
   as `BOOKING_ENGINE_API_KEY`. Never paste it in chat, email, Teams or a
   document. Only a hash is stored; **Switch off** stops it at once.
2. Each call names the person it is for: `X-Acting-User: <email>` (and
   optionally `X-Acting-Name: <name>`). A Superadmin with a booking-app
   account acts as themselves. Anyone else (customer service works only in the
   Ops Hub, 12/29) is acted for by the Ops Hub's own service account (NBC Ops
   Hub, the `customer_service` role, no sign-in): the hub checks its own
   logins and who may approve a refund, and the booking app writes the
   person's name into the action log (`after.for`). `GET /api/v1/me` shows it
   as `acting_for`.

### Reading straight from Postgres (12/18)

For heavy reads the Ops Hub may use a read-only Postgres login instead of the API:

1. Make a long password in Keeper and put it in the booking engine's Replit Secrets (the published app's
   secrets) as `OPSHUB_DB_READER_PASSWORD`. Optional: `OPSHUB_DB_READER_USER` (default `opshub_reader`).
2. Republish. On start, `flask --app wsgi db reader` creates the login or updates its password and grants it
   `SELECT` on every table, except password, key and token hashes, sign-in cookies and one-time links, OAuth tokens
   and uploaded files (W-9s, insurance, background checks). It is read-only at the database level, with a 60-second
   statement limit and at most 10 connections.
3. Share the connection details (host and database name from the engine's `DATABASE_URL`, the user, the password)
   through Keeper only. To stop it: remove the secret and run `flask --app wsgi db reader --off`.

Changes never go this way: moves, cancels, refunds and assignments go through the API, so the engine's checks and
the action log apply.

## Every call

```
Authorization: Bearer nbc_<prefix>_<secret>
X-Acting-User: jane@nationsbestcpr.com
Content-Type: application/json            (POST)
```

- The call runs **as the staff member** in `X-Acting-User`: their roles and
  cities, limited to what the key may do. The database checks every rule
  (for example only someone with `refund.approve_large` approves a large
  refund; since 12/17 Customer service has it).
- Every change goes in the action log under that person, marked
  `via_api: "<key name>"`.
- Bodies and answers are JSON. Money is **integer cents**. Times are ISO 8601
  with their offset; show class times in the class's `time_zone`.
- Answers: `{"data": …}` (plus counts on lists); errors:
  `{"error": {"status": 400, "message": "…"}}` with the reason in plain
  English, ready to show staff.
- Status codes: `200` OK, `201` made, `400` refused (with the reason), `401`
  no or bad key, `403` the key or the person isn't allowed, `404` not there or
  in a city the person doesn't cover.
- Ids: classes and seats use their public ids (UUIDs). Refunds and
  waiting-list entries use numbers.

## Access list

"Needs" is any one of the permissions listed. Both the key and the person
must have it.

### About the key

| Method | Path | Needs | What it does |
|---|---|---|---|
| GET | `/api/v1` | (no key) | What this API is |
| GET | `/api/v1/me` | (any key) | The key and the staff member, with what they may do |

### Classes

| Method | Path | Needs | What it does |
|---|---|---|---|
| GET | `/api/v1/classes` | class.view | Classes in the person's cities with live seats, the lead instructor (matched to Airtable's Instructors), Instructor Assigned, availability status and performance tier; `instructors` (who's assigned, whether they confirmed, any open "can't teach" notice) and `signed` (roster signatures). Filters: `city`, `course`, `status`, `from`, `to` (YYYY-MM-DD; from defaults to today), `full=yes/no`, `limit`, `offset` |
| GET | `/api/v1/classes/<class>` | class.view or student.view | One class: students with attendance and roster signature, its waiting list, what may be done |
| GET | `/api/v1/classes/<class>/class-list.csv` | class.roster_export | The class list for the Red Cross (CSV) |
| POST | `/api/v1/classes/<class>/attendance` | booking.attendance | `{"seat": "<seat>", "mark": "checked_in" \| "complete" \| "no_show" \| "cleared"}` |
| POST | `/api/v1/classes/<class>/finish` | booking.attendance | Finish the class: grades final, instructor pay records made |
| POST | `/api/v1/classes/<class>/move-all` | booking.transfer_bulk | A cancelled class's students to another class: `{"to_class": "<class>", "note": "…"}` |
| POST | `/api/v1/classes/<class>/bookings` | booking.create_phone or booking.create_invoice | Book by phone (payment link by text and email) or on an invoice (below) |

### Students and bookings

| Method | Path | Needs | What it does |
|---|---|---|---|
| GET | `/api/v1/students` | student.view | Find a student: classes (soonest first) with matching seats. `q` (name, email, phone, booking number), `city`, `course`, `when` (upcoming, today, 7, 30, past30, any), `status`, `channel`, `from`, `to`, `page` |
| GET | `/api/v1/bookings/<seat>` | student.view | One seat with everything around it: order, payments and refunds (with payment.view), moves, notes, history, open payment link or invoice, and `can` (what may be done) |
| POST | `/api/v1/bookings/<seat>/notes` | student.note | `{"body": "…"}` |
| GET | `/api/v1/bookings/<seat>/move-options` | booking.transfer | Classes it can move to (same course), with prices and seats left. `q` narrows by place |
| POST | `/api/v1/bookings/<seat>/move` | booking.transfer | `{"to_class", "product_id", "reason", "fee_cents", "note", "extra_seat_reason"}`. A full class needs class.capacity_override and a reason |
| POST | `/api/v1/bookings/<seat>/cancel` | booking.cancel | `{"reason", "refund_cents", "note"}`. The seat goes back on sale (waiting list first) |
| POST | `/api/v1/bookings/<seat>/payments` | booking.create_invoice | An invoice paid outside Stripe: `{"amount_cents", "reference"}` |
| POST | `/api/v1/bookings/<seat>/payment-link` | booking.create_phone or booking.transfer | Send the open payment link again (GHL texts and emails it) |

### Refunds

| Method | Path | Needs | What it does |
|---|---|---|---|
| GET | `/api/v1/bookings/<seat>/refund-preview` | refund.issue | What can still be refunded, the reasons, the manager threshold |
| POST | `/api/v1/bookings/<seat>/refunds` | refund.issue | `{"amount_cents", "reason", "note"}`. Over the threshold, from someone without `refund.approve_large`, it waits for approval (`status: "requested"`), otherwise it goes to Stripe |
| GET | `/api/v1/refunds` | refund.issue or refund.approve_large | `status` = waiting, sending, done, problems or all; `q`. Includes `counts` for every status |
| POST | `/api/v1/refunds/<id>/approve` | refund.approve_large | Someone with the permission for that city (Customer service, Superadmin) approves; it goes to Stripe |
| POST | `/api/v1/refunds/<id>/turn-down` | refund.approve_large | `{"why": "…"}` |

### Credit codes and certificates (0024)

| Method | Path | Needs | What it does |
|---|---|---|---|
| GET | `/api/v1/bookings/<seat>/credit-preview` | booking.credit | Whether the seat can be turned into credit, and for how much (what it paid, less refunds) |
| POST | `/api/v1/bookings/<seat>/credit` | booking.credit | `{"gift_email", "note"}` (both optional). The seat is cancelled (`credit`), its place goes to the waiting list first, and a code worth what it paid goes to the buyer by GHL (and to `gift_email`). Returns `code`, `amount_cents`, `expires_at` |
| GET | `/api/v1/credits` | booking.credit | `?email=` (holder or friend) or `?code=`: codes with balance, status and where they were used |
| PUT | `/api/v1/bookings/<seat>/certificate` | certificate.record | `{"url": "https://…"}` (null clears it): the student's Red Cross certificate link, shown on their booking page |
| POST | `/api/v1/certificates` | certificate.record | `{"certificates": [{"booking_id", "url"}, …]}` (up to 2000). Unknown bookings and bad links are listed, not fatal |

Students do the same themselves on their booking page (“Change date or get credit”): move to a class of the same
course and price within 15 miles over the next 14 days (once per seat; free and unlimited after NBC cancels the class),
or turn the seat into a credit code. Never inside 24 hours of class, and never for instructor training (customer
service handles those). Without a certificate link 24 hours after class, the student's page shows a delay notice.

### Team alerts, history and approvals (0025)

| Method | Path | Needs | What it does |
|---|---|---|---|
| GET | `/api/v1/alerts` | alerts.view | Team alerts in your cities: `?status=open` (default) \| `handled` \| `all`, `?desk=vendor_relations` \| `customer_service` \| `va_manager`. Each: kind, desk, title, detail, class, seat, when raised, who handled it. `open` counts per desk |
| POST | `/api/v1/alerts/<id>/handled` | alerts.view | `{"note"}` (optional): marks it handled, with who and when |
| GET | `/api/v1/history?email=` | history.view | The student's Enrollware history, newest first: course, location, date, instructor, Enrollware status (Completed, No show, Cancelled, Booked, Waiting list) and what was paid |
| POST | `/api/v1/instructor-requests/<id>/approve` | instructor.requests | `{"note"}`: an availability change is written to the instructor's Airtable record, then closed as done (the note goes to the instructor). Refused while the Airtable write switch is off (Integrations). The request list now shows `airtable_written_at` and `airtable_problem` |

Alerts the engine raises (each once): an instructor still unconfirmed 36 hours before class (vendor relations),
an instructor who can't teach a class (vendor relations), a payment that came in after the seat was gone
(customer service), a completed seat with no certificate link 24 hours after class (customer service), and a
waiting-list place skipped by the 18-month rule (customer service). The Ops Hub decides who on a desk sees which.

### Desk actions, class changes, alert settings and company codes (0026, 0027)

| Method | Path | Needs | What it does |
|---|---|---|---|
| POST | `/api/v1/bookings/<seat>/resend-confirmation` | student.edit | The booking confirmation again (GHL emails it; 202) |
| POST | `/api/v1/bookings/<seat>/send-receipt` | student.edit | A link to the order's receipt (GHL emails it) |
| POST | `/api/v1/bookings/<seat>/review-link` | student.edit | The Google review link, once the class is completed (off while `google_review_url` is blank) |
| GET | `/api/v1/bookings/<seat>/survey-link` | student.view | The class survey link with the student's details filled in (`class_survey_url`) |
| POST | `/api/v1/students/password-reset` | student.edit | `{"email"}`: a "choose a new password" link (GHL emails it). Students ask for one themselves on the sign-in page |
| GET | `/api/v1/bookings/<seat>/addon-options` | student.view | Extras the seat can still get |
| POST | `/api/v1/bookings/<seat>/addons` | booking.create_phone or student.edit | `{"addon_ids": [..], "send_link": true}`: a small order for the extras (you're the seller) and its payment link. Extras are never refunded |
| GET | `/api/v1/payments-due` | payment.view | Phone links still open, invoices awaiting payment and price differences: amount, link and when it runs out, who sold it, last reminder. `city` |
| GET | `/api/v1/disputes/<id>/evidence` | payment.view | One dispute's evidence: order, payments, refunds, the terms agreed (when, IP, browser), each seat's class, attendance, certificate, roster signature (when, name, IP) and moves |
| GET / PUT | `/api/v1/alert-settings` | alerts.settings | Who gets each kind of team alert (`routes`: group, urgent = also Teams, email = each member emailed) and the staff groups' members (`groups`: `{"class_processing": ["ella@…"], …}`). Groups: vendor_relations, customer_service, va_manager, class_processing, refund_approvers |
| GET | `/api/v1/unconfirmed` | teaching.coverage_view | Classes in the next `days` (default 3) with an instructor who hasn't confirmed, with their phone. `format=csv` gives Phone, First Name, Last Name, Notes for DialMyCalls |
| POST | `/api/v1/classes/<class>/unassigned` | teaching.award or teaching.helper_assign | `{"instructor_id" (or Airtable record id), "at", "reason"}`: the Ops Hub's unassign time, used for the 24-hour pay rule when the Airtable sync removes them |
| POST | `/api/v1/classes/<class>/replace` | class.change | `{"to_class", "what_changed": date \| time \| location \| several, "note"}`: each student gets an Accept link; they stay in this class until they accept |
| GET | `/api/v1/classes/<class>/changes` | class.view | The class's changes with each student's answer (waiting, accepted, declined) |
| POST | `/api/v1/corporate-codes` | corporate.manage | `{"company", "poc_email", "poc_first_name", "poc_last_name", "seats", "expires_on", "courses", "note"}`: a company code; the contact gets a student account and a password link |
| GET | `/api/v1/corporate-codes`, `/corporate-codes/<code>` | corporate.manage | Codes (`q`), or one code with seats left and every seat it paid for (person, class, status, certificate) |
| POST | `/api/v1/corporate-codes/<code>/seats`, `/void` | corporate.manage | `{"add", "expires_on"}` more seats (and a later date); `{"why"}` stop it |

`GET /api/v1/classes/<class>` also gives `helper_instructor` (secured, asking, cancelled at the cutoff) and
`instructor_history` (each assignment with its release time, the Ops Hub's unassign time and the hours of notice).
Refunds: while the Refund approvers group has members, every refund from anyone else waits for one of them and only
they approve (the database refuses anyone else). The Red Cross class number routes are on everywhere now (0026).

### Waiting lists

| Method | Path | Needs | What it does |
|---|---|---|---|
| GET | `/api/v1/waitlists` | waitlist.view | Waiting lists of upcoming classes. `city`, `status`, `class`. Each place says `card_saved` (with `card_brand`, `card_last4`) and `card_problem`. Contact details only with student.view |
| POST | `/api/v1/waitlist/<id>/remove` | waitlist.manage | `{"why": "…"}` |
| POST | `/api/v1/waitlist/<id>/reoffer` | waitlist.manage | Offer a seat again after a pay link expired (places without a saved card) |

How the list works (0023, 12/21): only co-instructor locations have a waiting list. Joining needs a student
account, names everyone in the group (each with their own email; the same-course rule is checked for each) and saves
a card on Stripe's page (nothing is charged). A seat freed 24+ hours before class is charged to the saved card and
given at once; nothing is charged inside 24 hours (the list closes then). A refused card is `card_declined`: the
place is kept until a new card is saved and the seat goes to the next person. Students leave the list themselves
(`left`). Places without a card (added by staff, imported) still get the 2-hour pay link.

### Reference

| Method | Path | Needs | What it does |
|---|---|---|---|
| GET | `/api/v1/instructors` | instructor.view | Instructors from Airtable: contact, city areas, cert status, availability. Filters: `q`, `status`, `metro`, `page_type`, `cert_status` (Current, Expiring within 60 days, Expired, No r.25), `removed=yes` |
| GET | `/api/v1/instructors/<instructor>` | instructor.view | Everything Airtable holds for one instructor: availability, outreach and removal, certifications, city areas, HUB team, pre-approved and taught-at locations, classes they lead |
| GET | `/api/v1/recruiting-needs` | instructor.view or teaching.coverage_view | Instructor Recruiting Needs: locations, reasons, status, no-instructor cancellations. `status` |
| GET | `/api/v1/locations` | class.view | Cities and their locations, each with how it's staffed: assignment type, primary and HUB instructors, instructor notes; extra pay only with pay.view_all |
| GET | `/api/v1/instructor-requests` | instructor.requests | Instructors' availability changes and "can't teach" notices from the portal: the instructor, the class, the reason, the change asked for (days, times, classes per month, notice, dates away, and for each assigned class it rules out whether they'll still teach it). `status` = open (default), done, dismissed, withdrawn, all; `kind` = availability, cant_teach. Includes `open` counts |
| POST | `/api/v1/instructor-requests/<id>/close` | instructor.requests | Once handled in Airtable: `{"outcome": "done" \| "dismissed", "note": "…"}` (a note is needed to dismiss; the instructor sees it) |
| GET | `/api/v1/log` | audit.view | The action log: `since` (ISO; default 7 days), `area` (refund, booking, user …) |

### Feeds (bulk, read only)

For a tool that keeps its own copy (the NBC Ops Hub sandbox loads these instead of Enrollware's exports). Paging:
`limit` (up to 1000) and `after` = the previous page's `next` (null on the last page). Window: `from` / `to`
(YYYY-MM-DD; default 60 days back to 400 days ahead).

| Method | Path | Needs | What it does |
|---|---|---|---|
| GET | `/api/v1/feeds/classes` | class.view | Every class in the window, cancelled ones too: courses with price and seats sold, seat limit, held and Enrollware seats, waiting list, Airtable location name, lead and helper instructors |
| GET | `/api/v1/feeds/registrations` | student.view | Every seat in classes in the window (not unpaid holds): student, status, price, order total, paid, balance due, add-ons, notes. `since` (ISO time) = only seats changed since |
| GET | `/api/v1/feeds/payments` | payment.view | Payments (card, invoice, manual) and refunds (negative), with the order's class and buyer; `from` / `to` = when the money moved |
| GET | `/api/v1/feeds/bids` | teaching.coverage_view | Classes open for instructor requests, each with its class and every request (instructor, when, status, chosen, and the facts beside it: tier, reliability, HUB member, taught or pre-approved here, classes in the next 30 days, certification expiry). `status` = live (open and chosen; default), all, open, chosen, awarded, cancelled. Paged by offer |

### Instructor bids

Replaces Enrollware's instructor bidding. The booking app opens a lead offer for every published class with no
instructor, and a helper offer for a full class at a two-instructor location; in a HUB city only that HUB's
instructors see it for the first `bids_hub_first_days` (7). Instructors request in the portal (Open classes). The
database decides who may request (a current certification for the course on the class date, a city they teach in,
no other class or time off at that time) and who may choose (Operations: teaching.award for a lead,
teaching.helper_assign for a helper, in the class's city).

Airtable still decides who leads a class and the booking app never writes it: choosing a lead leaves the offer
`chosen` until someone puts the name in Airtable's ASSIGN INSTRUCTOR; the next sync assigns them and the offer becomes
`awarded`. A helper is assigned at once. Instructors are told through GHL (never by the booking app): the day's newly
open classes, and the class they got.

| Method | Path | Needs | What it does |
|---|---|---|---|
| POST | `/api/v1/class-offers/<id>/choose` | teaching.award (lead) or teaching.helper_assign (helper) | `{"request_id": n}`. Returns the offer's status and what to do next ("put <name> in ASSIGN INSTRUCTOR"). Choosing another request replaces a choice still waiting |
| POST | `/api/v1/class-offers/<id>/unchoose` | teaching.award or teaching.helper_assign | Undo a choice still waiting for Airtable; the class is open for requests again |
| POST | `/api/v1/class-offers/<id>/close` | teaching.post_offer | `{"reason": "…"}` (optional). Its requests close; it isn't opened again by itself |
| POST | `/api/v1/classes/<id>/offers` | teaching.post_offer | `{"role": "lead" \| "co"}`: open a class for requests by hand (one closed earlier, or a helper slot before it's full) |

**Double booking.** One instructor can't be on two classes at the same time, in any role: the database refuses a
second overlapping assignment (lead, helper instructor or certified helper), refuses a request or a choice for a class
at a time they already teach, and refuses choosing someone already chosen for another class at that time (still
waiting for Airtable). When Airtable names a lead who already teaches at that time, the sync leaves that class out of
their portal and lists it on the Integrations page ("double-booked"). Classes that only touch (one ends at 12:00, the
next starts at 12:00) are allowed.

### Certified helpers (Instructor Training)

The Red Cross needs certified helpers on an Instructor Training class with fewer than 3 candidates. The Ops Hub's
Certified Helpers desk records them here. In `/classes` and the feeds an instructor's `role` is `lead`, `helper`
(helper instructor) or `certified_helper`. The database decides who may be one: an Instructor Training class that
hasn't started; a certification listed in the `certified_helper_cert_types` setting (Adult CPR/AED or higher; today
any Red Cross instructor or Instructor Trainer certificate) that is current on the class date; no other class at that
time (so never the class's own Instructor Trainer); no time off; at most `certified_helper_max` (2) on the class.
The pay (`certified_helper_pay_cents`, $50) is kept on the assignment and becomes a pay record when the class is
finished. A certified helper sees the class in the portal but not its class list, attendance or export.

| Method | Path | Needs | What it does |
|---|---|---|---|
| GET | `/api/v1/classes/<id>/certified-helpers` | teaching.coverage_view | The class's certified helpers, current and removed |
| POST | `/api/v1/classes/<id>/certified-helpers` | teaching.helper_assign | `{"instructor_id": "<id>"}` or `{"airtable_record_id": "rec…"}`, optional `"note"`. 201 with the assignment, or 400 with the reason it's refused |
| POST | `/api/v1/certified-helpers/<assignment id>/remove` | teaching.helper_assign | `{"reason": "…"}` (optional). The helper is marked removed |

### Replacing Enrollware for the Ops Hub (test site only for now)

What the Ops Hub still read from or wrote to Enrollware (migration 0014, 12/2). **Switched on on the test site and
local copies only** (`app/features.py`): on the live site these answer 404 until `REPLACING_ENROLLWARE=1` is set there.

| Method | Path | Needs | What it does |
|---|---|---|---|
| PUT | `/api/v1/classes/<id>/red-cross-numbers` | class.red_cross_number | `{"numbers": ["CLS …"]}`: the class's Red Cross class number(s) (`[]` clears). The classes feed returns `red_cross_class_numbers` |
| POST | `/api/v1/red-cross-numbers` | class.red_cross_number | `{"classes": [{"class_id", "numbers"}]}` (up to 2000): the hub's nightly match against the Red Cross class list. Unknown classes are listed, not fatal |
| GET | `/api/v1/shipments` | student.view | Kits and supplies to post (paid): `status` to_ship (default) \| shipped \| all; address, item, booking, class. Paged |
| POST | `/api/v1/shipments/<id>/shipped` | shipping.manage | `{"tracking_number", "carrier", "shipped_on"}` (replaces Enrollware's Delivery / Date Shipped / Tracking #) |
| POST | `/api/v1/shipments/<id>/address` | shipping.manage | Fix the address before it goes (`ship_name`, `ship_line1`, `ship_line2`, `ship_city`, `ship_state`, `ship_zip`) |
| GET | `/api/v1/bookings/<id>/saved-card` | payment.view | The card saved at checkout (brand, last 4) and what it could pay now |
| POST | `/api/v1/bookings/<id>/charge-saved-card` | payment.charge_saved_card | Charge the saved card for what the booking owes (a class change's price difference, or its own unpaid order): `{"order": n}` optional. 402 when the bank refuses |
| GET | `/api/v1/disputes` | payment.view | Card disputes (chargebacks) from Stripe: `status` open (default) \| closed \| all, with the payment, buyer and bookings (class, attendance) for the evidence. Paged |
| GET | `/api/v1/feeds/pay` | pay.view_all | Each class's instructor pay record and every extra pay line, `from` / `to`. Paged |
| POST | `/api/v1/pay-adjustments` | pay.adjust | Extra pay (the hub's Special Pay): `{"instructor_id", "class_id" (optional), "kind" (extra_pay \| travel \| helper \| correction \| other), "amount_cents", "reason"}` |
| POST | `/api/v1/pay-adjustments/<id>/paid` or `/void` | pay.adjust | Mark an extra pay line paid (it's in a pay run) or void |

Also on the test site: an add-on marked **ships** (Admin → Add-ons) makes the booking page ask where to send it; the
registrations feed shows each add-on's `shipping`. Checkout saves the card with Stripe (`setup_future_usage`), and
Stripe's `charge.dispute.*` webhooks are kept in `payment_disputes` and flag the payment `disputed`.

Not in the API yet (fallback pages for the Superadmin): booking questions,
add-ons, business settings, integrations and test data.

## Examples

### A refund that needs a manager (Python, from the Ops Hub)

```python
import os, requests

BASE = "https://test-nbc-booking.replit.app/api/v1"
KEY = os.environ["BOOKING_ENGINE_API_KEY"]          # Replit Secrets, never in code

def call(method, path, acting_for, **json):
    res = requests.request(method, BASE + path, json=json or None, timeout=20, headers={
        "Authorization": f"Bearer {KEY}", "X-Acting-User": acting_for})
    body = res.json()
    if res.status_code >= 400:
        raise RuntimeError(body["error"]["message"])  # plain English: show it to staff
    return body["data"]

# Customer service asks for $108 back.
refund = call("POST", f"/bookings/{seat_id}/refunds", "cs.person@nationsbestcpr.com",
              amount_cents=10800, reason="customer_cancel", note="Called 11/20")
# refund["status"] == "requested" when it needs a manager

# The manager approves it from the Ops Hub's refund queue.
waiting = call("GET", "/refunds?status=waiting", "manager@nationsbestcpr.com")
done = call("POST", f"/refunds/{refund['id']}/approve", "manager@nationsbestcpr.com")
# done["status"] == "succeeded" (or "processing" while Stripe works)
```

### Find a student, then move their seat (curl)

```bash
curl -s "$BASE/students?q=dana%40example.com" \
  -H "Authorization: Bearer $BOOKING_ENGINE_API_KEY" -H "X-Acting-User: cs.person@nationsbestcpr.com"

curl -s "$BASE/bookings/$SEAT/move-options" -H "Authorization: Bearer $BOOKING_ENGINE_API_KEY" \
  -H "X-Acting-User: cs.person@nationsbestcpr.com"

curl -s -X POST "$BASE/bookings/$SEAT/move" -H "Authorization: Bearer $BOOKING_ENGINE_API_KEY" \
  -H "X-Acting-User: cs.person@nationsbestcpr.com" -H "Content-Type: application/json" \
  -d '{"to_class": "'$CLASS'", "product_id": 3, "reason": "customer_request", "fee_cents": 0}'
```

### Book by phone (JavaScript)

```js
const res = await fetch(`${BASE}/classes/${classId}/bookings`, {
  method: "POST",
  headers: { Authorization: `Bearer ${process.env.BOOKING_ENGINE_API_KEY}`,
             "X-Acting-User": staffEmail, "Content-Type": "application/json" },
  body: JSON.stringify({
    how: "phone",                           // or "invoice" with company, due_on, po_number
    product_id: 3,
    buyer: { first_name: "Pat", last_name: "Caller", email: "pat@example.com", phone: "(804) 555-0190" },
    attendees: [{ buyer: true }, { first_name: "Sam", last_name: "Lee", email: "sam@example.com" }],
  }),
});
const { data } = await res.json();          // data.payment_url goes to the buyer by text and email (GHL)
```

## Security notes

- Keys go in Replit Secrets only. One key per tool, so one can be switched
  off without touching the others.
- A key never does more than the person named on the call may do, and the
  database refuses large refunds and extra seats for anyone without those
  permissions in that city.
- The API sends no browser cookies and needs no form token. It never returns
  card details or a class's private details (access codes, on-site contacts).
