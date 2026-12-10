# Vendor instructor applications

The 1099 vendor instructor application lives in the booking app at
**`/become-a-vendor`** and is embedded on nationsbestcpr.com. It replaces the
old vendor form (built from the *Automated Vendor Onboarding – Build Spec*,
step 2: intro video page and application portal).

## The form

One page, nine steps, one step on screen at a time (every step stacked when
script is off). Each step is checked before the next opens; answers (not
files) are kept on the applicant's device, so a reload doesn't lose them.

| Step | Asks |
|---|---|
| 1 Welcome | The "Becoming an NBC Vendor" video, watched to the end (setting `vendor_intro_video_url`: YouTube, Vimeo or a direct .mp4). Without a video: a short overview. What to have ready. |
| 2 Your path | Vendor, or Vendor + Associate Partner |
| 3 About you | Name, email, mobile, how they heard about us (and who referred them) |
| 4 Location | Address (for the 2-hour drive check); will they drive up to 2 hours with no extra pay |
| 5 Certifications | Stage (not yet certified → carries on); ARC / AHA / HSI; courses; per organization, at least one instructor certificate with its expiry (no expired ones); Red Cross Learning Center login email; 2025 updates |
| 6 Equipment | Counts (4 of each needed: adult and infant manikins, AED trainers, limb trainers or pool noodles; BVMs optional), laptop with HDMI, printer, ONE photo of everything |
| 7 Documents | Resume, driver's license, background check with sex offender registry search, W-9 (required); liability insurance (optional). Help links for SentryLink and the IRS W-9 |
| 8 Goals | Long-term goal, support wanted, background |
| 9 Review | Every answer with Edit links; the attestation; upload progress |

Uploads: typed slots, PDF or photo (JPG, PNG, HEIC/HEIF, WebP) checked by
their bytes, 10 MB a file; the equipment slot takes one photo only.

## What's saved

`vendor_applications` (status `applied`) and one `vendor_application_documents`
row per file (`received`), in one transaction (`app/vendor_applications.py`).
The files are kept in the database (bytea) until file storage is chosen.
Staff with `vendor_application.view` (operations, manager, Superadmin) see
them under **Recruiting → Vendor applications**; opening a document is logged.

## Embedding

The public pages send `Content-Security-Policy: frame-ancestors 'self'` plus
`VENDOR_FORM_FRAME_ANCESTORS` (default `https://nationsbestcpr.com
https://*.nationsbestcpr.com`). Inside a cross-site frame the browser sends no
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

## Not built yet (next steps in the spec)

- The automatic checks: the 2-hour drive check against Locations (sets
  `nearest_site_id`, `drive_minutes`), and reading each document with an AI
  vision model whose extracted fields are judged by code (pass, fix and
  resubmit, or manual review). They fill `check_status`, `check_reason`,
  `checked_at` and move the application's status.
- The status emails and reminders, the manual review queue's buttons, the
  onboarding call booking, e-signature and activation.
- Sending applications to the recruiting base in Airtable (write-back is off).
