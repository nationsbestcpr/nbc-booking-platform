# Vendor instructor and Associate Partner applications

The instructor application lives in the booking app at **`/become-a-vendor`**
and is embedded on nationsbestcpr.com. It replaces the old vendor form (built
from the *Automated Vendor Onboarding – Build Spec*, steps 2 and 3: intro video
page and application portal, and the document checks).

Since 0018 (Recruiting meeting, 12/11) applicants start in one place and choose
one of three paths: **Vendor instructor**, **Vendor + Associate Partner**, or
**Associate Partner only**. The vendor application and the Associate Partner
application are separate tracks, run by different people (Vendor Relations;
Gaven for the Associate Partner program), at their own pace: either, both or
neither. Each has its own tab on the applicant's account. The Associate Partner
track is described under [Associate Partner applications](#associate-partner-applications).

## The form

One page, up to ten steps, one step on screen at a time (every step stacked
when script is off). The path chosen on step 2 decides the steps: Vendor has 9,
Associate Partner only 7, both all 10; the step numbers and the stepper follow
the path. Each step is checked before the next opens; answers (not files) are
kept on the applicant's device, so a reload doesn't lose them.

| Step | Asks |
|---|---|
| Step | Paths | Asks |
|---|---|---|
| 1 Welcome | all | The intro video, watched to the end, then **Ways to work with us**: the three paths explained side by side *before* anyone chooses. The video is the NBC video that ships with the app (`app/static/video/nbc-vendor-intro.mp4`: *Instructor Paths V4*, 2:53, with a poster and English captions; it explains the vendor path, the Associate Partner path and doing both, and ends on "Choose your path on the next step"), or a YouTube, Vimeo or .mp4 link set on **Recruiting → Recruiting settings** (`vendor_intro_video_url`). What to have ready, per path. |
| 2 Your path | all | Vendor instructor, Vendor + Associate Partner, or Associate Partner only |
| 3 About you | all | Name, email, mobile, password, how they heard about us (and who referred them) |
| 4 Location | all | Vendor: street address (for the 2-hour drive check) and will they drive up to 2 hours with no extra pay. Associate Partner only: city, state and ZIP |
| 5 Certifications | all | Stage (not yet certified → carries on); ARC / AHA / HSI; courses; Red Cross Learning Center login email. Vendor paths also upload at least one instructor certificate per organization with its expiry (no expired ones) and the 2025 updates; Associate Partner only uploads nothing (Gaven goes over certifications on the call) |
| 6 Equipment | vendor | Counts (4 of each needed: adult and infant manikins, AED trainers, limb trainers or pool noodles; BVMs optional), laptop with HDMI, printer, ONE photo of everything |
| 7 Documents | vendor | **Download, then fill in and sign:** the W-9, the Instructor Handbook and the Professional Responsibilities Agreement ([downloads](#documents-applicants-download)). Resume, driver's license, background check with sex offender registry search (any provider), W-9 (required); the signed Professional Responsibilities Agreement and "I've read the Instructor Handbook" (required once those are uploaded on Recruiting settings); liability insurance (optional) |
| 8 Associate Partner | Associate paths | Business name, website (optional), runs a CPR training business or starting one, students a year, when Gaven can call (mornings / afternoons / evenings), questions for the call (optional). *Our first draft of the questions, from the meeting and the explainer video: confirm with Gaven.* |
| 9 Goals | vendor | Long-term goal, support wanted, background |
| 10 Review | all | Every answer with Edit links; the attestation (Associate paths: we may share their details with the American Red Cross for the Associate agreement); upload progress |

Uploads: typed slots, PDF or photo (JPG, PNG, HEIC/HEIF, WebP) checked by
their bytes, 10 MB a file; the equipment slot takes one photo only.

## What's saved

`vendor_applications` (status `applied`) and one `vendor_application_documents`
row per file (`received`), in one transaction (`app/vendor_applications.py`),
with a check job queued for each file and a one-time follow link. The files
are kept in the database (bytea) until file storage is chosen. Staff with
`vendor_application.view` (operations, manager, Superadmin) see them under
**Recruiting → Vendor applications**; opening a document is logged.

## Automatic checks: Claude reads, code decides

`app/vendor_checks.py`, run by the worker (outbox job `internal` /
`vendor_document_check`):

1. Each document goes to Claude (`app/integrations/anthropic.py`, secret
   `ANTHROPIC_API_KEY`, model `ANTHROPIC_MODEL`, default `claude-sonnet-5-5`):
   a PDF as it is; a JPG, PNG or WebP photo up to 7 MB as it is. An iPhone
   (HEIC) photo or a bigger one goes to review for staff: Replit's package
   firewall refuses Pillow, which would convert them (the code uses it when
   it's installed). Claude fills in a
   fixed list of fields for that kind of document through a forced tool call:
   name, side, expiry, issuer, instructor or provider level, the 2025 update,
   registry search and result categories, W-9 completeness, equipment counts,
   plus how sure it is. It never returns ID, Social Security or tax numbers.
2. Code judges each document (`judge`): **passed**, **failed** (the applicant
   reads why and uploads a new one), or **for review** (staff decide). A
   reading below `vendor_checks_min_confidence` (0.8) always goes to review.
   Rules follow the build spec: names must match the application, nothing
   expired, instructor level only, background check with the national sex
   offender registry search (age limit: `vendor_background_check_max_age_days`,
   empty = none), W-9 named, numbered and signed, equipment out of its bags
   with 4 of each. Liability insurance is logged, never blocks.
3. When every current document has a result, `decide` sets the next status:
   fewer than 4 of a required item on the application → Not vendor-eligible;
   anything for review → Manual review; anything failed → Needs fix; not
   certified → Manual review; an AHA or HSI instructor certificate but no Red
   Cross one → Bridge course; otherwise → Verified. A background check read as
   disqualifying goes to Manual review, or straight to Declined only if
   `vendor_checks_auto_decline` is turned on.

The checks only move an application out of Applied, Needs fix, Bridge course
or Manual review. A status staff chose from the rest of the list, and every
custom status, stays until staff change it.

Admins change the confidence threshold, auto-decline and the background check's age limit on **Recruiting →
Recruiting settings** (permission `settings.manage`).

Without `ANTHROPIC_API_KEY` the jobs wait (no attempts used up) and staff can
decide documents by hand. A check with Claude Sonnet costs a cent or two per
document (more for long PDFs).

## Sending again

An email that already has an application can't send another one: step 3 asks
(`/become-a-vendor/email-check`, yes or no only) as soon as the email is typed and points
the applicant to sign in or contact Vendor Relations, and the server refuses a duplicate
too. A signed-in applicant who already applied sees that at the top of the form.

## Demo: "Fill with test data"

On the test site and local copies (not the live site; `VENDOR_FORM_DEMO_FILL=no` turns
them off there too), every step has a **Fill with test data** button. It fills that step
with one fictional applicant, Jordan Ellis of Richmond, VA (always
`jordan.ellis.demo@example.com`, password `TestDemo2026!`), and attaches the
matching test documents from `app/demo_files/vendor` (served at
`/become-a-vendor/demo-files/`, a 404 on the live site). Every step agrees with the
others and with the documents, so the Claude checks can pass them. Sending the test
applicant again replaces the earlier test application (deleted with its documents and
history; the account's password is reset to the one sent; logged as
`vendor_application.test_data_replaced`), so a demo can be run again and again. Only when
the form was filled with the buttons, the email is the test address, and the buttons are
on: typed by hand, or on the live site, it's an ordinary duplicate.

## Statuses

`vendor_application_statuses`: the eleven built-in statuses from the build
spec (fixed: their names, stages and order can't change and they can't be
removed; only the applicant's message and the staff note can be reworded),
plus custom statuses admins add on **Recruiting → Application statuses**
(permission `vendor_application.statuses`, admins only). Every custom status
belongs to one fixed stage, which decides what the applicant can do:

| Stage | Built-in | Applicant can upload a new copy of a failed document |
|---|---|---|
| Being checked | Applied | yes |
| Waiting on the applicant | Needs fix, Bridge course | yes (Bridge course: add a Red Cross certificate) |
| With Vendor Relations | Manual review | yes |
| Approved, onboarding | Verified, Call booked, Signed | no |
| Active | Active | no |
| Closed | Not vendor-eligible, Declined, Withdrawn | no |

A switched-off custom status can't be chosen any more (the database refuses
it); applications already in it keep it.

## Tracking applicants and the AI checks (permission `vendor_application.view`)

* **Recruiting → Applicant tracker** (`/vendor-applications/tracker`): every application on
  a board, one column per stage, longest in its status first, each card with the
  document results and "Needs a look" when it's with Vendor Relations, has a document
  for review, has waited on the applicant 7+ days, or is still being checked after a day.
* **Recruiting → AI check report** (`/vendor-applications/ai-checks`, 7 days / 30 days /
  all time): the set-up (key on or off, model, threshold, auto-decline, age limit);
  documents read, decided automatically, passed, sent back, sent to review, average
  confidence, readings below the threshold, staff decisions that agreed with Claude,
  tokens and estimated cost (published prices per million tokens in
  `vendor_checks.PRICES`), average time per check; a table by document type; the most
  common reasons; the check queue (waiting, will try again, stopped, with the last
  error and Retry now for `vendor_application.manage`); and a log of each check.
* **Each application** has an **Automatic checks report**: counts, the last automatic
  decision and why, documents decided by hand (and how many differently from Claude),
  model, tokens, time and cost, and any check waiting or failing. Each document shows
  Claude's own result (kept when staff change it), its confidence against the threshold,
  why the rules decided, and what Claude read.

Each check stores, beside the fields Claude read: `model`, `input_tokens`,
`output_tokens`, `duration_ms`, `threshold`, `result`, `result_reason`, `disqualifying`.

## Staff (permission `vendor_application.manage`: operations, managers)

On an application: change the status (choose from the list; a note saying
why is required, and an optional message for the applicant), add notes
(staff only, or shown to the applicant), decide a document by hand (pass it,
or ask for a new one with what the applicant reads; this is the manual review
queue), check a document again, and make a new follow link to send. Every
action is in the application's History and in the action log.

## Documents applicants download

**Recruiting → Recruiting settings → Documents applicants download** (permission
`settings.manage`; table `vendor_form_downloads`, served at
`/become-a-vendor/downloads/<code>`):

| Document | Default | What the applicant does |
|---|---|---|
| W-9 form | The IRS's own link (always the current revision) | Fills in, signs and uploads it (Documents step) |
| Instructor Handbook | Not added yet: "Coming soon" | Reads it and ticks "I've read the Instructor Handbook" (`handbook_read_at`) |
| Professional Responsibilities Agreement | Not added yet: "Coming soon" | Signs it and uploads the signed copy (document type `responsibilities_agreement`, checked by Claude: our agreement, signed, the applicant's name) |

Each is a PDF uploaded there (20 MB max) or a link; changes are in the action
log. Until the Handbook and the agreement are uploaded, applicants see "Coming
soon" and aren't asked for them; once they're up, new applicants must do both,
and applicants still before their onboarding call get them on their Vendor
application tab, under **Before your onboarding call**, with a "What to do next"
line until done. A failed signed agreement blocks Verified like any other
required document (needs fix); one not sent yet doesn't.

These are done *before* the onboarding call (most questions, like pay, are
answered in them), so the applicant's steps are now: application sent, document
checks, verified, onboarding call, active. The built-in status **Signed** now
reads "Your onboarding call is done. Next: the Enrollware tutorial."

## Associate Partner applications

Table `associate_applications` (with `associate_application_events`), module
`app/associate_applications.py`, pages `app/blueprints/associates.py`.

* **Where they come from:** the form with Vendor + Associate Partner (linked to
  the vendor application sent with it) or Associate Partner only; or the
  applicant's **Associate Partner application** tab, where a vendor applicant
  answers just the business questions (their details come from the vendor
  application). Vendor + Associate applications sent before 0018 got one each,
  marked "ask on the call".
* **One open application per email** (the database refuses a second). A
  vendor application blocks another vendor one; an Associate Partner one blocks
  another Associate one; the other track stays open. The email check on step 3
  answers per path.
* **Statuses** (a fixed list; the database refuses others): Application sent →
  Call booked → Completing requirements → Forwarded to the Red Cross → Red Cross
  agreement signed → Active; closed: Not moving forward, Withdrawn. Staff with
  `associate_application.manage` (operations, managers) change it on the
  application's page with a required note, and can add a message the applicant
  reads; every change is in the history and the action log.
* **The applicant's tab** shows the status and its message, what to do next,
  their four steps (application sent, call with Gaven, Red Cross agreement,
  finalized) and messages. Signing in lands there when it's the only open
  application.
* **Staff:** **Recruiting → Associate Partner applications** (permission
  `associate_application.view`): the list by status, and each application with
  the business answers, certifications, best time to call and the linked vendor
  application. The vendor application's page shows the Associate Partner one.
* Applying grants nothing, as for vendors; nothing is written to Airtable or
  GHL yet.

## The applicant's account and page

Step 3 asks for a password (twice). Sending the application sets up the applicant's NBC
account with it (sign-up intent "instructor", no roles: those still come from an admin)
and ties the application to it. If an account already uses that email, the password must
be that account's (one message otherwise; failures count towards the sign-in lockout). An
applicant who is already signed in on this site sees no password fields: the application
goes on their account.

* **Sent from our own page:** they're signed in and land on **/my/vendor-application**.
* **Sent from a frame on another website:** browsers keep no sign-in inside another site's
  frame, so the page after sending shows **Track my application**: a one-time link (2
  hours) that signs them in here and opens the same page in the whole window.

From then on, signing in lands on **/my/vendor-application** while the application is in
progress, and the sidebar (and a tab strip on both pages) shows **Vendor application** and
**Associate Partner application**, one tab per track. The vendor tab has the status and its
message, what to do next for their status, their steps to teaching with us (sent, document
checks, verified, onboarding call, active) with where they are, the documents to do before
the call,
messages from Vendor Relations, and each document as Being checked / Accepted / Please
upload a new one (with why, and an upload box) / Being reviewed. Review reasons are never
shown to the applicant. Applications sent before accounts came with them can still be tied
to an account with a follow link staff make on the application's page.

## Embedding

The public pages send `Content-Security-Policy: frame-ancestors` from the setting
`vendor_form_embed_sites` (Recruiting → Recruiting settings → Websites that can show the
form): `*`, any website, by default (0017), or a list of sites. Inside a cross-site frame the browser sends no
session cookie, so the form carries a signed, timed token instead
(`app/security.py`, `SIGNED_TOKEN_PATHS`). The snippet to paste is on the staff
page; the frame posts its height (`nbc-vendor-form-height`) and asks to be
scrolled into view between steps (`nbc-vendor-form-scroll`).

```html
<iframe id="nbc-vendor-form" src="https://<booking app>/become-a-vendor?embed=1"
        title="Vendor instructor application" style="width:100%;border:0;min-height:600px" loading="lazy"></iframe>
<script>
window.addEventListener("message", function (e) {
  var f = document.getElementById("nbc-vendor-form");
  if (!f || e.source !== f.contentWindow || !e.data) return;
  if (e.data.type === "nbc-vendor-form-height") f.style.height = e.data.height + "px";
  if (e.data.type === "nbc-vendor-form-scroll") f.scrollIntoView({ behavior: "smooth", block: "start" });
});
</script>
```

## Publishing on Replit

If Replit's publish offers "database changes" and they are approved after a
migration added tables, Replit makes bare, empty copies of those tables in the
published database first, and the migration then stops with "relation already
exists" (this happened with 0015 on 12/10). `flask db upgrade` now removes such
copies before migrating, but only when every one is empty and no other table
points at them (`app/cli.py`, `drop_premade_tables`); otherwise it leaves them
and the upgrade fails as before. Still: don't approve Replit's database changes.
Migrations that change existing tables (0016 does) can't be cleaned up that
way: there, approving them makes the published app stop at "column already
exists". The safe order for a release with a migration: in the workspace, Git
→ Pull, then publish straight away (before Run upgrades the workspace
database), so the published app runs the migration itself. Then bring the
workspace up too (`.venv/bin/python -m flask --app wsgi db upgrade` in the
Shell) before the next publish: otherwise Replit's review offers to undo the
migration on the published database to match the workspace (it did on 12/10,
listing DROP TABLE and DROP COLUMN for everything 0016 added). Whenever that
review lists changes, press Cancel.

## Not built yet (next steps in the spec)

- The 2-hour drive check against Locations (sets `nearest_site_id`,
  `drive_minutes`).
- The status emails and reminders (fix-and-resubmit, verified, declined), the
  onboarding call booking, e-signature and activation (notifications: GHL).
- The Associate Partner program's own emails, and writing Associate Partners to
  Airtable when they're finalized.
- Sending applications to the recruiting base in Airtable (write-back is off).
