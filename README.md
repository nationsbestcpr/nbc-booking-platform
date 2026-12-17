# NBC booking platform

Nation's Best CPR's own class booking engine. Classes are planned in Airtable,
sold here (classes.nationsbestcpr.com), paid through Stripe Checkout, and
followed up in GHL. The plan and dates live in the NBC Booking Launch Hub; this
repo holds the code and the technical docs.

## What's here

```
app/                 Flask app
  __init__.py        create_app(): settings, database, blueprints, error pages
  config.py          settings from environment variables
  db.py              one SQLAlchemy engine; plain SQL helpers; transaction()
  auth.py            accounts: create, sign in (email + password), work out the role
  security.py        form protection (CSRF token on every POST form)
  areas.py           which dashboard area each account opens, and its tabs
  audit.py           writes the action log (audit_log) inside the change's transaction
  apikeys.py         API keys: make (shown once), check, switch off; the staff member a call acts for
  blueprints/
    public.py        landing page: classes on sale, greeting by role
    account.py       /sign-in, /create-account, /sign-out
    me.py            /dashboard (opens your area), /my (student area), /account/profile, /account/settings
    teach.py         /teach: instructor area (classes taught, certifications)
    admin.py         /admin: the Superadmin's user management (overview, users, add a person, roles)
    admin_keys.py    /admin/api-keys: keys for the NBC Ops Hub, and the API access list
    api.py           /api/v1: the desk's work for the NBC Ops Hub (docs/api.md)
    vendors.py       /become-a-vendor (the vendor instructor application, embeddable), /my/vendor-application
                     (the applicant's status), /vendor-applications (staff) and its status list
    console.py       /console: where staff are told their desk is; the old desk as a Superadmin fallback
    webhooks.py      /webhooks/stripe, /webhooks/ghl (stubs until phases 3 and 4)
    health.py        /healthz
  templates/, static/app.css   styled after nationsbestcpr.com
migrations/          database migrations (Alembic): run with `flask --app wsgi db upgrade`
  versions/          0001 initial schema, 0002 reference data, ...
  sql/               the frozen SQL each migration runs
db/
  schema.sql         the whole current database in one file (reference; kept equal to the migrations)
  seed.sql           course families, settings, roles and permissions
  demo.sql           invented Richmond classes and accounts (local only, never production)
  tests/             database rule checks and the last-seat race test
docs/                architecture, source of truth, data ownership
scripts/
  export_preview.py  render every page to static HTML for sharing
tests/               app tests (pytest)
wsgi.py              entry point for flask / gunicorn
```

## How sign-in works

One sign-in page for everyone; nobody picks a role. People sign in with
**email and password**, **Google** or **Microsoft** (work, school or
personal), whichever they like; the buttons show once their secrets are set
(see Integrations below). Since 12/17 there are four roles and each account
has one: **Superadmin**, **Customer service**, **Instructor** and **Student**.
Every new customer account is a **student** from the start. Choosing
"Instructor" at sign-up is recorded for the team to verify and gives no role;
the **instructor** and staff roles are only ever granted by an admin, and
giving one replaces the account's old role. An instructor or staff member who
wants to take a class books it with a separate student account (another
email): their own account can't book. Helper (co-) instructor is not an
account role: it is set per class on the class's teaching assignment, so it
lasts only for that class.

**Staff land where their role works.** Customer service opens
the **booking console** (`/console`): search by name, email, phone or booking
number, today's classes, what needs a look, and each booking's full page
(seats, payments with a link to Stripe, refunds, moves, GHL, notes). Admins
keep the admin dashboard, with a link to the console. Which dashboard a role
opens is `roles.dashboard_key` (`CONSOLE_DASHBOARDS` in `app/auth.py`), and
every list only shows the cities the person's role covers.

**Refunds.** From a booking, Refund. Since 12/17 Customer service holds
`refund.approve_large`, so any customer service rep's refund goes straight
through and they approve or turn down waiting ones (a role without that
permission would still ask and wait under Refunds → Waiting for approval).
Once Business settings → large refund threshold is set, refunds up to it never
wait. Approved refunds go to the card through Stripe (the
outbox, so an outage only delays them); a seat never gets back more than it
paid. Logic in `app/refunds.py`.

**Integrations is admin-only.** Sync status, the unsynced list and data
problems (`system.health_view`, `system.issue_resolve`) belong to the admin
role only (migration 0006); an admin can tick them for another role on
Roles & permissions if that's ever needed.

**View as and roles.** On Admin → Users, each row has **View as** and
**Roles**; a user's page has both too. An admin can give or remove roles and
press **View as** to use the app as that account, with its access (for
example, check what an instructor's portal shows). Everything done meanwhile is logged as the admin "while viewing
as" that person; their password, profile and sign-in can't be changed. It
ends by itself after an hour, can't be used on another admin, and its start
and end are in the action log. Admins also have every booking console page
in their own sidebar. It needs the `user.impersonate` permission (migration 0005),
which only the admin role has. Student is given by the system and can't be
given by hand.

**Booking needs an account.** Pressing Book while signed out opens the
sign-in page with the class shown beside it; signing in, or creating an
account, comes straight back to the same class and number of seats. The
order is saved to the account (`orders.buyer_user_id`) and the confirmation
goes to the account's email. **My classes** (`/my`) lists upcoming and past
bookings, and has the same class search as the home page to book another
(`app/classes.py` and the macros in `templates/_classes.html`).

Seats booked for an email by someone else (a friend, an employer, or an older
guest booking) show on that email's account once Google or Microsoft confirm
the email belongs to them; a typed email at sign-up is never trusted for
that. If someone signs in with Google or Microsoft to an account whose email
was never confirmed, that account's password is switched off and its other
sign-ins end, so whoever created it with their email can't keep a way in.

## Run it locally

You need Python 3.12+ and PostgreSQL 16.

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements/app.txt

createdb nbc
cp .env.example .env              # set DATABASE_URL=postgresql:///nbc
flask --app wsgi db upgrade       # creates every table and loads roles, settings, course types
flask --app wsgi db load-demo     # optional: invented Richmond classes and accounts (local only)
flask --app wsgi run --debug      # http://localhost:5000
```

Demo accounts all use the password `demo-password` (local only), for example
`riley.brooks@example.test` (user), `alder1@example.test` (student),
`marcus.hale@example.test` (instructor) and `admin@example.test` (admin).
Or create your own at `/create-account`.

## Tests

```bash
createdb nbc_test
psql nbc_test -v ON_ERROR_STOP=1 -f db/schema.sql -f db/seed.sql -f db/demo.sql
TEST_DATABASE_URL=postgresql:///nbc_test pytest                    # app tests
DATABASE_URL=postgresql:///postgres db/tests/migrations_match.sh   # migrations = db/schema.sql + seed.sql
psql nbc_test -v ON_ERROR_STOP=1 -f db/tests/schema_checks.sql     # database rules
DATABASE_URL=postgresql:///postgres db/tests/last_seat_race.sh 40 12
```

## Shareable preview

```bash
DATABASE_URL=postgresql:///nbc python scripts/export_preview.py   # writes build/preview/
```

Renders the pages with the demo data into static HTML, including the landing
page as each kind of account sees it (links rewritten, stylesheet inlined,
forms switched off). `build/preview/index.html`
lists them all. `build/` is not committed.

## Database migrations

The database is built and changed only through migrations in `migrations/`.

| Command (from the repo root) | What it does |
|---|---|
| `flask --app wsgi db upgrade` | Creates or updates the database to the latest version. Safe to run again: it only runs what's missing. |
| `flask --app wsgi db current` | Shows which version the database is on (`0003 (head)` = up to date). |
| `flask --app wsgi db history` | Lists every migration. |
| `flask --app wsgi db downgrade -1` | Undoes the last migration (asks first; `base` undoes all). |
| `flask --app wsgi db new "what changes"` | Starts the next numbered migration file. |
| `flask --app wsgi db load-demo` | Loads demo data into an empty database. Refused unless `APP_ENV=local`. |

Each migration runs in one transaction: if any statement fails, nothing from
that migration is kept. `alembic upgrade head` works too.

## Set up the database on Replit

In the Replit workspace shell, after the code is in the Repl:

1. Add a PostgreSQL database from Replit's Database tool. Replit then sets
   `DATABASE_URL` for you; don't paste it anywhere else.
2. In Secrets, set `APP_ENV` (`staging` or `production`) and `SECRET_KEY`
   (32+ random characters, e.g. from `python -c "import secrets; print(secrets.token_urlsafe(48))"`).
3. Run:
   ```bash
   sh scripts/replit-setup.sh         # installs the packages into .venv
   . .venv/bin/activate               # once per new Shell tab
   flask --app wsgi db upgrade
   flask --app wsgi db current        # expect: 0003 (head)
   ```
   Don't use a plain `pip install` on Replit: its Python is read-only and set
   up for `--user` installs, so it fails with "Permission denied" or "Can not
   perform a '--user' install". The Run button and the deployment build run
   the same setup script. The package list is `requirements/app.txt`; there is
   deliberately no `requirements.txt` at the root, because Replit's publish
   step would run its own failing `pip install` on it.
4. Preset admin login: in Secrets (workspace) and in the published app's
   secrets (Publishing → Adjust settings → Secrets), set
   `SUPERADMIN_EMAIL` (e.g. your NBC email) and `SUPERADMIN_PASSWORD`
   (12+ characters, e.g. from `python -c "import secrets; print(secrets.token_urlsafe(18))"`).
   Every start runs `flask --app wsgi users ensure-superadmin`: it creates that
   account with that password the first time and makes sure it is an admin.
   Change the password afterwards in the app (Password page); restarts keep it.
   The start log (Logs tab) says what happened: `[start] checking the preset
   admin account` then `Preset admin account …: created …`. If that email had
   already signed up, its own password is kept: add the secret
   `SUPERADMIN_RESET_PASSWORD=yes`, republish, sign in, then delete that secret.
   The same secret also clears a lockout after too many wrong tries.
   Without these secrets, make the first admin by hand: create an account at
   `/create-account`, then `flask --app wsgi users make-admin you@nationsbestcpr.com`.
5. Start the app (Run) and open `/healthz`: `"status": "ok"` and
   `"database_env_matches": true` mean the database is ready and belongs to
   this environment.

Notes:
- The upgrade records `APP_ENV` in the database (`app_settings.environment`),
  so a staging app pointed at the production database shows up as a mismatch
  on `/healthz`.
- Replit's published app uses its own production database, separate from the
  workspace one. The published app runs `flask db upgrade` on that database
  every time it starts (`scripts/replit-start.sh`), so publishing applies new
  migrations by itself.
- If a start-up step fails (no database, missing secret, migration error,
  a step stuck for minutes), a non-production app serves its start-up log at
  the published address instead of failing at **Promote**: open the address
  to see the `[start]` lines and the error. In production a failed start
  stops, so Replit keeps the previous version running; read the deployment's
  **Logs** tab instead.
- **When publishing, never approve Replit's "database changes" prompt.**
  It makes the published database match the workspace's with its own SQL:
  it can fail (`type "citext" does not exist`), or worse, *succeed* and drop
  columns our migrations added while the migration record still says they're
  there (it removed `orders.buyer_user_id` from the test site once; migration
  0007 put it back). Cancel or skip it; the app's own migrations do that job.
  Workspace Run now applies the migrations too, so there's no difference for
  Replit to offer. Every start runs `flask --app wsgi db verify`, which lists
  anything db/schema.sql has that the database lacks, in the `[start]` log and
  as a problem on Integrations.
- The schema needs the PostgreSQL extensions `citext`, `pg_trgm` and
  `btree_gist`; the first migration installs them. If the upgrade stops with
  "permission denied to create extension", the database user can't install
  extensions and the hosting settings need changing first.
- Never run `db load-demo` there (it refuses anyway).

## Test data on the test site

Superadmin → Overview → **Test data** (a fallback page; test site only, the live site refuses it) loads seven invented classes at a
real location from the schedule: full classes with people waiting, a full class with nobody
waiting, an open class with card, group and invoice bookings and a refund waiting for approval, a
later class to move to, a class running today (attendance) and a cancelled class to move. Attendees
have `@example.test` addresses. "Load a fresh set" replaces them; "Remove" deletes them and every
booking in them. From the Shell: `.venv/bin/python -m flask --app wsgi testdata load` (or `remove`).

Since 12/17 nothing is loaded when the test site starts. The start script runs
`testdata clear --once` instead: the first time, it removes every test set
(demo sign-ins, practice bookings, double-booking practice, test classes, sample
bids and test instructor accounts; `app/test_cleanup.py`), and after that it does
nothing, so a set loaded by hand stays until someone removes it.

## Updating a Replit project from GitHub

Every publish adds a "Published your App" commit of Replit's own, so
`git pull` stops with "Diverging branches". The Repl never holds changes of
its own (all code comes from GitHub), so update it with:

```bash
git fetch origin
git reset --hard origin/main
```

Your `.venv`, secrets and databases aren't touched.

## Dashboards

The booking app keeps three things: **user management** (the Superadmin),
the **instructor portal** and the **student portal** (with booking and
checkout). Everything the desk does is in the NBC Ops Hub, which calls the
booking engine's API (`/api/v1`, [docs/api.md](docs/api.md)).

`/dashboard` opens the area for the signed-in account, worked out from its
roles (`app/areas.py`): people who manage users, roles or API keys →
**Superadmin**, other staff → **Staff** (a page pointing to the Ops Hub), the
instructor role → **Instructor**, everyone else → **My account**.

| Area | Sidebar | Permission |
|---|---|---|
| Superadmin | Overview (people by role, latest changes to people and keys, fallback pages) | `user.manage`, `role.manage` or `api_key.manage` |
| | Users (find, give/remove roles, suspend, View as) | `user.manage` |
| | Add a person (account and role in one step; they sign in with Microsoft or Google) | `user.manage` |
| | Roles & permissions | view `user.manage` or `role.manage`; change `role.manage` |
| | API keys (make, switch off, the API access list) | `api_key.manage` |
| Staff | Where your desk is (the NBC Ops Hub) | any other staff role |
| Instructor | Dashboard, Certifications, Pay | `own.classes_view`, `own.certs_view`, `own.pay_view` |
| My account | Dashboard (upcoming, waiting, past classes) | any account |
| Every area | Profile, Password | any account |

**Fallback pages.** The old desk and admin pages (Find a student, refunds and
approvals, phone and invoice bookings, classes, bookings, waiting lists,
locations, instructors, booking questions, add-ons, integrations, business
settings, action log, test data) are off every sidebar and answer only a
Superadmin (others get "not found") until the Ops Hub's screens are live.
Superadmin → Overview lists them. `FALLBACK_OPEN_TO` is `superadmin`; the
tests set it to `staff` so the desk's rules keep being tested on those pages.

The database refuses role grants by people who aren't allowed to make them,
never lets the last active Superadmin be removed or suspended, and only lets
someone with `api_key.manage` make or switch off an API key.

## The API for the NBC Ops Hub

See [docs/api.md](docs/api.md) for the access list and examples. In short: a
Superadmin makes a key on **Superadmin → API keys** (shown once; it goes in
the Ops Hub's Replit Secrets as `BOOKING_ENGINE_API_KEY`). Each call sends
`Authorization: Bearer nbc_…` and `X-Acting-User: <staff email>`, and runs as
that staff member, limited to the key's permissions. GHL is one-way (the
engine sends, for messaging only, and no instructor data); Airtable is read
only.

## Integrations: Airtable, Stripe, GHL, Google and Microsoft sign-in

The code is in `app/integrations/` (one file per platform, plus the outbox
queue and the worker). The published app runs a background worker next to
the web server (its log lines start with `[worker]`); every few seconds it
releases unpaid seat holds and sends queued GHL and Stripe work, and every
`AIRTABLE_SYNC_MINUTES` (default 5) it pulls from Airtable. The
**Integrations** page shows each one's state, what hasn't synced, and data
problems to fix, with Sync now / Retry / Mark fixed buttons.

Put each secret in the workspace's Secrets **and** the published app's
secrets (Publishing → Adjust settings → Secrets), then republish.

**Claude** (reads vendor applicants' documents; docs/vendor-applications.md)
1. console.anthropic.com → API keys → Create key. Copy it → `ANTHROPIC_API_KEY`.
2. Optional `ANTHROPIC_MODEL` (default `claude-sonnet-5-5`; `claude-haiku-5-5` costs less,
   `claude-opus-5-5` reads hard documents best).
Without the key, documents wait as "Waiting for the check" and staff decide them by hand;
once it's set, the worker checks them on its next pass.

**Airtable** (classes, locations, courses → engine; read only: the app only
ever sends GET requests to Airtable, and the token has read scopes only)
1. airtable.com/create/tokens → Create token. Scopes `data.records:read` and
   `schema.bases:read`; access: NBC Master Base only. Copy it into
   `AIRTABLE_TOKEN`.
2. Open the base; its address starts `airtable.com/app…/`. That `app…` part
   goes in `AIRTABLE_BASE_ID`.
3. Republish. The first sync runs as the app starts (then every few
   minutes). Integrations → **Check Airtable fields** shows which field the
   sync uses for each item; the names it looks for are in `FIELDS` in
   `app/integrations/airtable.py` (matched to the base as of Oct 2026:
   Class Schedule's Date, Start Time, Abbreviation → location, Course Type →
   course; Master Locations' Name, Address, Metro Area, Time Zone, Max
   Student Count; Course Master's Converted Course Name, Course Family,
   Delivery Type, Price, Companion Price, Max Seats, Duration in Minutes).
4. New cities arrive "Still on Enrollware": nothing sells until an admin
   presses **Start booking here** for that city on Locations. Virtual
   (online) classes and locations are not synced.
5. Optional "Sync now" button in Airtable: on Class Schedule add a Button
   field, action Open URL, formula
   `"https://<your app address>/admin/sync?record=" & RECORD_ID()`.
   It asks staff to sign in; no key is in the link.

A class is on sale when its Status includes **Enrollware**; a Status with
"Cancelled" cancels it; a row that disappears comes off sale (and is listed
as a problem if seats were sold). Rental fees, POC payments and trackers are
never read.

**Stripe** (checkout, payments, refunds)
1. Dashboard (test mode) → Developers → API keys → the secret key `sk_test_…`
   → `STRIPE_SECRET_KEY`. Live keys (`sk_live_…`) only in production; the app
   refuses them elsewhere.
2. Workbench → Webhooks → Create an event destination → events
   `checkout.session.completed`, `checkout.session.async_payment_succeeded`,
   `checkout.session.expired` → endpoint URL as shown on the Integrations page
   (`https://<your app address>/webhooks/stripe`) → copy the signing secret
   `whsec_…` → `STRIPE_WEBHOOK_SECRET`.
3. Coupons: create promotion codes in Stripe; customers enter them on the
   Stripe page.
Test cards: 4242 4242 4242 4242, any future date, any CVC.

**GHL** (one contact + one opportunity per seat)
1. In the sub-account (Sandbox 2 for testing): Settings → Private
   Integrations → Create. Scopes: View/Edit Contacts, View/Edit
   Opportunities and View Custom Fields (`contacts.readonly`,
   `contacts.write`, `opportunities.readonly`, `opportunities.write`,
   `locations/customFields.readonly`). Copy the token → `GHL_API_TOKEN`.
2. The sub-account id → `GHL_LOCATION_ID` (Sandbox 2: `T1Zy5hM7KwMwF1hBGNd1`).
3. In the sub-account: Settings → Objects → Opportunities → turn on **Allow
   Multiple Opportunities per Contact** (a returning student gets one
   opportunity per class), and leave **Allow Duplicate Contact** off (one
   contact per email).
4. Republish. On start the app finds the "Community Class" pipeline (or
   `GHL_PIPELINE_NAME`) and its Pending, Complete, No Show, Cancelled and
   Waitlisted stages by name, and the opportunity custom fields by key
   (Class ID, Course, Course Date, Course Location, Hours, Instructor, Reg
   Type, Class Price, Order Total, Delivery, Reg. Date). Nothing to press;
   anything missing is listed under Open problems. The app never creates or
   changes pipelines, stages, fields or workflows.
Opportunities are named `YYYY-MM-DD | COURSE-DELIVERY | MARKET-City` and
start at Pending. GHL → engine webhooks (contact edits, messages, dragged
stages) need the Marketplace app (launch plan 15.5); not built yet.

**Google sign-in**
1. console.cloud.google.com → a project for NBC → APIs & Services → OAuth
   consent screen: External, app name "Nation's Best CPR", support email,
   scopes `openid`, `email`, `profile` (no sensitive scopes, so no review).
   Publish it ("In production"), or only listed test users can sign in.
2. Credentials → Create credentials → OAuth client ID → Web application.
   Authorized redirect URIs: the **Redirect URI** shown on the Google card of
   the Integrations page, one per site (test site and live site each:
   `https://<site>/sign-in/google/callback`).
3. Client ID → `GOOGLE_CLIENT_ID`, client secret → `GOOGLE_CLIENT_SECRET`.

**Microsoft sign-in** (staff and customers; any Microsoft account)
1. entra.microsoft.com → App registrations → New registration. Supported
   account types: **Accounts in any organizational directory and personal
   Microsoft accounts**. Redirect URI: Web, the **Redirect URI** on the
   Microsoft card (`https://<site>/sign-in/microsoft/callback`); add one per site.
2. Certificates & secrets → New client secret → its *Value* →
   `ENTRA_CLIENT_SECRET`. Overview → Application (client) ID → `ENTRA_CLIENT_ID`.
3. Optional: NBC's own Directory (tenant) ID → `ENTRA_TENANT_ID`, so NBC
   staff emails are trusted as they are. Emails from other work or school
   tenants are trusted only with the `xms_edov` claim: Token configuration →
   Add optional claim → ID → `xms_edov` (and `email`). Without it those people
   are asked to use Google or email and password instead. Personal Microsoft
   accounts work as they are.
The app asks only for `openid email profile`; it never reads mail, files or
calendars. Client secrets expire (set a reminder to renew).

**Stripe test mode with sign-in**: with `STRIPE_SECRET_KEY` set to an
`sk_test_…` key, "Book (test, no payment)" switches off by itself and Book
goes to Stripe's test checkout, pre-filled with the account's email. Pay
with 4242 4242 4242 4242; the webhook confirms the seat and it shows under
My classes. Remove the key to go back to test bookings with no payment.

From a shell: `flask --app wsgi sync airtable`, `sync check-airtable`,
`sync ghl-stages`, `worker once`.

## Deploy (Replit Reserved VM)

`.replit` builds with `scripts/replit-setup.sh` and runs gunicorn from `.venv` on port 5000. Secrets: `APP_ENV`, `SECRET_KEY`,
`PUBLIC_BASE_URL` (Replit provides `DATABASE_URL`). Run the database steps
above before the first publish.

## Build phases

| Phase | Status |
|---|---|
| Database schema, roles and permissions | Done (PR #1) |
| App skeleton: sign-in, create account, landing page of classes | Done |
| Dashboards: admin (classes, bookings, waiting lists, locations, users, instructors, roles, integrations, action log, business settings), instructor, student; preset admin login | Done |
| 1. Airtable sync (pull) | Done |
| 3. Seat holds and Stripe Checkout | Done |
| 4. GHL contacts and opportunities (engine → GHL) | Done |
| Accounts for booking: sign in before booking, Google and Microsoft sign-in, My classes dashboard | Done |
| Booking console skeleton: desk for customer service and managers (find a student, booking page, notes; transfer, cancel, refund, phone and invoice booking pages laid out) | Done |
| Console refunds: customer service asks, a manager approves (all refunds until the large-refund amount is set), money back through Stripe; Find a student lists the next classes' students with filters | Done |
| Booking console actions: move a seat (price difference charged or credited, a manager adds a seat over the limit), cancel (refund or forfeit), move a cancelled class together, phone bookings (Stripe link through GHL) and invoice / PO bookings (Stripe invoice or a recorded cheque) | Done |
| Attendance: either instructor (or the office) marks Complete / No show, finishing the class makes pay records, Red Cross class list (CSV) | Done |
| Customer waiting list: join a full class, seats offered for 2 hours (8 AM – 6 PM class time), "Offer expired", cut-offs, groups only when they fit, staff remove / offer again | Done |
| 2. Search pages and SEO | Done |
| 4. GHL webhooks (GHL → engine) · 4a tracking · 4c instructor portal · Airtable write-back | To do |
