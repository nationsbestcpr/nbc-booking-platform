"""Build the confirmation emails GHL sends, one per course type (12/29 test review, task 14).

    python scripts/ghl_confirmation_emails.py OUT_DIR [--site https://test-nbc-booking.replit.app]
    python scripts/ghl_confirmation_emails.py --push     (in the Repl: builds and publishes the GHL workflow)

Writes classroom.html, blended.html, skills.html, virtual.html and instructor_training.html. Each is pasted (or sent
by the API) into its own email in the GHL workflow "NBC Booking | Confirmation by course type", which picks the
email from the opportunity field Confirmation Type the engine fills.

The wording follows Enrollware's confirmation emails for each course type (the Campaign emails document, 10/2025),
without the instructor's name and without photo ID, and ends with the full class terms, read from the database
(policy_versions: booking_terms, or instructor_course_terms for Instructor Training), so the email and the
booking page always say the same thing. GHL merge fields fill in the class.
"""

from __future__ import annotations

import html
import os
import re
import sys

NAVY, RED, INK, MUTED = "#2c2c60", "#b60d03", "#2f3140", "#6b6f82"
F = "font-family:Arial,Helvetica,sans-serif;"
LOGO = "https://assets.cdn.filesafe.space/gbELlwFfRFnskBZHwnoT/media/69135ad29bbd7d1167fe80bd.png"

# What each course type says. "steps" are the reminders, in Enrollware's order; "online" says how the
# online learning row reads.
TYPES = {
    "classroom": {
        "eyebrow": "Booking confirmed",
        "title": ("You're", "booked!"),
        "intro": "Thank you for registering for your American Red Cross course. Everything is done in class: there "
                 "is no online learning to complete first. Once you complete class, your certificate is processed "
                 "the same day and emailed to you within a few hours.",
        "online": False,
        "steps": [
            "Please arrive on time. Students arriving more than 15 minutes late will not be able to attend and will "
            "need to register for another class.",
            "Dress comfortably: the American Red Cross requires skills to be performed from the floor.",
            "Classes are for registered students only, so please don't bring children or guests.",
        ],
    },
    "blended": {
        "eyebrow": "Booking confirmed",
        "title": ("You're", "booked!"),
        "intro": "Thank you for registering for your American Red Cross blended learning course. This course has two "
                 "parts: online learning you complete first, then the hands-on skills session in class. Your "
                 "certificate is processed the same day you complete class and emailed to you within a few hours.",
        "online": True,
        "online_steps": [
            "Use the online learning link above to start your coursework. You'll create a NEW login on the Red "
            "Cross learning site; it is not the same as the one you used to book this class.",
            "Begin your online training no less than 48 hours before class and allow 2 to 3 hours to complete it.",
            "Bring your completion email, or a screenshot showing the last module is complete, to class. If the "
            "online course isn't complete before class, you won't be able to attend and will need to register for "
            "another class.",
            "The hands-on session must be completed within 90 days of the online training.",
        ],
        "steps": [
            "Please arrive on time. Students arriving more than 5 minutes late will not be able to attend and will "
            "need to register for another class.",
            "Dress comfortably: the American Red Cross requires skills to be performed from the floor.",
            "Classes are for registered students only, so please don't bring children or guests.",
        ],
    },
    "skills": {
        "eyebrow": "Booking confirmed",
        "title": ("Your skills session is", "booked!"),
        "intro": "Thank you for registering for your American Red Cross skills session. A skills session is the "
                 "hands-on part of a blended course: the online learning must be completed before you come to "
                 "class. Your certificate is processed the same day you complete class and emailed to you within a "
                 "few hours.",
        "online": True,
        "online_steps": [
            "If you added the online coursework to your booking, we'll send the link in a separate email that "
            "matches this session. Register at that link with the same email you booked with.",
            "Already completed your online learning elsewhere? Bring your completion certificate to class.",
            "Don't have the online coursework yet? You can buy it from your booking page or by calling us.",
            "Bring your completion email, or a screenshot showing the last module is complete, to class. If the "
            "online course isn't complete before class, you won't be able to attend and will need to register for "
            "another class.",
            "The skills session must be completed within 90 days of the online training.",
        ],
        "steps": [
            "Please arrive on time. Students arriving more than 5 minutes late will not be able to attend and will "
            "need to register for another class.",
            "Dress comfortably: the American Red Cross requires skills to be performed from the floor.",
            "Classes are for registered students only, so please don't bring children or guests.",
        ],
    },
    "virtual": {
        "eyebrow": "Booking confirmed",
        "title": ("Your virtual class is", "booked!"),
        "intro": "Thank you for registering for your virtual American Red Cross blended learning course. You'll "
                 "complete the online learning first, then join the live skills session with an instructor on "
                 "Zoom. Class times are shown in the class's own time zone.",
        "online": True,
        "zoom": True,
        "online_steps": [
            "Use the online learning link above to start your coursework. You'll create a NEW login on the Red "
            "Cross learning site; it is not the same as the one you used to book this class.",
            "Begin your online training no less than 48 hours before class. If it isn't complete before class, you "
            "won't be able to attend and will need to register for another class.",
            "This class, including its online training, is separate from any other class you're registered for.",
        ],
        "steps": [
            "Log in to the Zoom meeting room 15 minutes before class starts, using the Zoom link above.",
            "Have your virtual training equipment kit ready: you'll practice hands-on skills during class, and "
            "they are required to receive your certification.",
            "Join from a quiet place with a camera, with room to practice on the floor.",
        ],
    },
    "instructor_training": {
        "eyebrow": "Booking confirmed",
        "title": ("Your instructor training is", "booked!"),
        "intro": "Thank you for registering for the American Red Cross Instructor Training course.",
        "online": False,
        "steps": [
            "We'll email you the voucher for the pre-class online work. If you haven't received it, please call us "
            "right away at 434-386-7910.",
            "Begin your online training no less than 48 hours before class and bring your certificate of completion "
            "to class. If it isn't complete, you won't be able to attend and will need to pay the full class fee to "
            "register for another class.",
            "Please review the instructions for new First Aid/CPR/AED instructor candidates before class.",
            "Please arrive on time. Students more than 15 minutes late will not be able to attend.",
        ],
    },
}


def _p(text: str, size: int = 16, color: str = INK, extra: str = "") -> str:
    return f'<p style="{F}font-size:{size}px;line-height:1.6;color:{color};margin:0 0 14px 0;{extra}">{text}</p>'


def _row(label: str, value: str, extra: str = "") -> str:
    return (f'<tr><td style="{F}font-size:13px;color:{MUTED};padding:9px 14px 9px 0;width:120px;vertical-align:top;'
            f'border-top:1px solid #e2e5ee;">{label}</td><td style="{F}font-size:15px;color:{NAVY};font-weight:bold;'
            f'padding:9px 0;border-top:1px solid #e2e5ee;{extra}">{value}</td></tr>')


def _checks(title: str, items: list[str]) -> str:
    rows = "".join(f'<tr><td style="width:22px;vertical-align:top;{F}font-size:16px;color:{RED};font-weight:bold;'
                   f'line-height:1.6;">&#10003;</td><td style="{F}font-size:15px;line-height:1.6;color:{INK};'
                   f'padding:0 0 6px 0;">{html.escape(i)}</td></tr>' for i in items)
    return (f'<tr><td style="padding:0 36px 20px 36px;"><p style="{F}font-size:17px;font-weight:bold;color:{NAVY};'
            f'margin:0 0 8px 0;">{title}</p><table role="presentation" width="100%" cellpadding="0" '
            f'cellspacing="0">{rows}</table></td></tr>')


def _button(label: str, href: str, color: str = RED) -> str:
    return (f'<td style="background-color:{color};border-radius:999px;padding:6px 6px 6px 22px;"><table '
            f'role="presentation" cellpadding="0" cellspacing="0"><tr><td style="padding:0 12px 0 0;"><a href="{href}" '
            f'target="_blank" style="{F}font-size:15px;font-weight:bold;color:#ffffff;text-decoration:none;'
            f'display:inline-block;line-height:34px;">{label}</a></td><td style="width:34px;height:34px;'
            f'background-color:#ffffff;border-radius:999px;text-align:center;"><a href="{href}" target="_blank" '
            f'style="{F}font-size:17px;font-weight:bold;color:{color};text-decoration:none;display:block;'
            f'line-height:34px;">&rarr;</a></td></tr></table></td>')


def _terms_html(markdown: str) -> str:
    out = []
    for para in [p.strip() for p in markdown.split("\n\n") if p.strip()]:
        para = html.escape(para)
        para = re.sub(r"\*\*(.+?)\*\*", rf'<strong style="color:{NAVY};">\1</strong>', para)
        out.append(f'<p style="{F}font-size:12px;line-height:1.6;color:{MUTED};margin:0 0 8px 0;">{para}</p>')
    return "".join(out)


def build(kind: str, terms_title: str, terms_md: str, site: str) -> str:
    t = TYPES[kind]
    virtual = kind == "virtual"
    rows = [_row("Class", "{{opportunity.course}}"),
            _row("Date", "{{opportunity.course_date}}"),
            _row("Time", "{{opportunity.class_time}}")]
    if virtual:
        rows.append(_row("Where", "Virtual, on Zoom"))
        rows.append(_row("Zoom link", "{{opportunity.zoom_link}}", "word-break:break-all;"))
    else:
        rows.append(_row("Where", '{{opportunity.location_name}}<br><a href="{{opportunity.directions_link}}" '
                                  f'target="_blank" style="color:{RED};font-weight:normal;">'
                                  '{{opportunity.location_address}}</a>'))
    if t.get("online"):
        rows.append(_row("Online learning", "{{opportunity.online_learning}}", "word-break:break-all;"))
    rows.append(_row("Add-ons", "{{opportunity.addons}}"))
    buttons = [_button("View my class", f"{site}/my")]
    if not virtual:
        buttons.append('<td style="width:10px;"></td>' + _button("Directions", "{{opportunity.directions_link}}", NAVY))
    a, b = t["title"]
    parts = [
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background-color:#eef1f6;">'
        f'<tr><td align="center" style="padding:28px 12px;"><table role="presentation" width="100%" cellpadding="0" '
        f'cellspacing="0" style="max-width:600px;background-color:#ffffff;border-radius:14px;">',
        f'<tr><td align="center" style="padding:24px 36px 18px 36px;"><img src="{LOGO}" width="160" '
        f'alt="Nation\'s Best CPR" style="display:block;width:160px;height:auto;border:0;margin:0 auto;"></td></tr>',
        f'<tr><td style="height:4px;line-height:4px;font-size:0;background-color:{RED};">&nbsp;</td></tr>',
        f'<tr><td style="padding:30px 36px 18px 36px;"><p style="{F}font-size:12px;font-weight:bold;letter-spacing:2px;'
        f'text-transform:uppercase;color:{RED};margin:0 0 10px 0;">|&nbsp; {t["eyebrow"]} &nbsp;|</p><h1 '
        f'style="{F}font-size:28px;line-height:1.2;color:{NAVY};margin:0;font-weight:bold;">{a} '
        f'<span style="color:{RED};">{b}</span></h1></td></tr>',
        f'<tr><td style="padding:0 36px 8px 36px;">{_p("Hi {{contact.first_name}},")}{_p(html.escape(t["intro"]))}'
        f'</td></tr>',
        f'<tr><td style="padding:0 36px 22px 36px;"><table role="presentation" width="100%" cellpadding="0" '
        f'cellspacing="0" style="background-color:#f4f6fb;border-left:4px solid {NAVY};border-radius:10px;"><tr><td '
        f'style="padding:16px 22px 10px 22px;"><p style="{F}font-size:12px;font-weight:bold;letter-spacing:1.5px;'
        f'text-transform:uppercase;color:{RED};margin:0 0 6px 0;">Your class</p><table role="presentation" '
        f'width="100%" cellpadding="0" cellspacing="0">{"".join(rows)}</table></td></tr></table></td></tr>',
    ]
    if t.get("online_steps"):
        parts.append(_checks("Your online learning", t["online_steps"]))
    parts.append(_checks("Before class", t["steps"]))
    parts.append(f'<tr><td style="padding:6px 36px 26px 36px;"><table role="presentation" cellpadding="0" '
                 f'cellspacing="0" style="margin:0 auto;"><tr>{"".join(buttons)}</tr></table></td></tr>')
    parts.append(f'<tr><td style="padding:0 36px 22px 36px;"><table role="presentation" width="100%" cellpadding="0" '
                 f'cellspacing="0" style="background-color:#fbf3f2;border-radius:10px;"><tr><td style="padding:16px '
                 f'22px;"><p style="{F}font-size:16px;font-weight:bold;color:{NAVY};margin:0 0 4px 0;">Need a different '
                 f'date?</p><p style="{F}font-size:15px;line-height:1.6;color:{INK};margin:0;">Open your booking and '
                 f'choose “Change date”, or call us at 434-386-7910. The terms below explain when changes are free.'
                 f'</p></td></tr></table></td></tr>')
    parts.append(f'<tr><td style="padding:6px 36px 24px 36px;">{_p("Thank you for allowing us to serve your training needs.", 15, INK, "margin:0 0 2px 0;")}'
                 f'<p style="{F}font-size:16px;font-weight:bold;color:{NAVY};margin:0;">The Nation\'s Best CPR team</p>'
                 f'</td></tr>')
    parts.append(f'<tr><td style="padding:0 36px 26px 36px;border-top:1px solid #e2e5ee;"><p style="{F}font-size:13px;'
                 f'font-weight:bold;letter-spacing:1.5px;text-transform:uppercase;color:{NAVY};margin:18px 0 8px 0;">'
                 f'{html.escape(terms_title)}</p>{_terms_html(terms_md)}<p style="{F}font-size:12px;color:{MUTED};'
                 f'margin:8px 0 0 0;">Also online: <a href="{site}/book/terms/class" style="color:{RED};">'
                 f'{site.split("//")[-1]}/book/terms/class</a></p></td></tr>')
    parts.append(f'<tr><td style="background-color:{NAVY};padding:22px 36px;border-radius:0 0 14px 14px;" '
                 f'align="center"><p style="{F}font-size:15px;font-weight:bold;color:#ffffff;margin:0 0 6px 0;">'
                 f'Nation\'s Best CPR</p><p style="{F}font-size:13px;line-height:1.7;color:#ffffff;margin:0;">'
                 f'<a href="{site}/" style="color:#ffffff;">Find a class</a> &nbsp;·&nbsp; <a href="{site}/my" '
                 f'style="color:#ffffff;">My account</a> &nbsp;·&nbsp; <a href="tel:+14343867910" style="color:#ffffff;">'
                 f'Call 434-386-7910</a><br>info@nationsbestcpr.com · American Red Cross &amp; AHA Certified</p>'
                 f'</td></tr></table></td></tr></table>')
    return "".join(parts)


def subject(kind: str) -> str:
    return {"skills": "Skills session booked: {{opportunity.course}} on {{opportunity.course_date}}",
            "virtual": "Virtual class booked: {{opportunity.course}} on {{opportunity.course_date}}",
            "instructor_training": "Instructor Training booked: {{opportunity.course_date}}"}.get(
        kind, "You're booked: {{opportunity.course}} on {{opportunity.course_date}}")


def terms(kind: str) -> tuple[str, str]:
    from sqlalchemy import create_engine, text
    url = os.environ.get("DATABASE_URL") or "postgresql:///nbc_test"
    eng = create_engine(re.sub(r"^postgres(ql)?://", "postgresql+psycopg://", url))
    pkind = "instructor_course_terms" if kind == "instructor_training" else "booking_terms"
    with eng.connect() as conn:
        row = conn.execute(text("SELECT title, body_markdown FROM policy_versions WHERE kind = :k "
                                "ORDER BY effective_from DESC, id DESC LIMIT 1"), {"k": pkind}).first()
    return (row[0], row[1]) if row else ("Class terms", "")


WORKFLOW = "NBC Booking | Confirmation by course type"
REGISTRATION = "NBC Booking | Registration: attendee, booker and admin"
NAMES = {"classroom": "Classroom", "blended": "Blended", "skills": "Skills session", "virtual": "Virtual",
         "instructor_training": "Instructor Training"}


def _definition(regdef: dict, field_id: str, site: str) -> dict:
    """The workflow: same trigger as the registration workflow (a new booking in the pipeline), then one
    if/else on Confirmation Type, one email per course type (anything else gets the classroom email)."""
    import uuid
    if_id = str(uuid.uuid4())
    branches, actions, edges = [], [], []
    for kind in ("blended", "skills", "virtual", "instructor_training"):
        bid = str(uuid.uuid4())
        branches.append({"id": bid, "name": NAMES[kind], "operator": "and", "showErrors": False,
                         "branchNameError": "Branch name cannot be empty!",
                         "segments": [{"__segmentId": str(uuid.uuid4()), "operator": "and", "conditions": [{
                             "__conditionId": str(uuid.uuid4()), "__customFieldType__": "standard",
                             "conditionOperator": "==", "conditionSubType": field_id,
                             "conditionType": "opportunities", "conditionValue": kind, "ifElseNodeId": "",
                             "isWait": False}]}]})
        edges.append((bid, kind))
    edges.append(("default", "classroom"))
    actions.append({"id": if_id, "type": "if_else", "name": "Which course type?",
                    "attributes": {"branches": branches, "conditionName": "Which course type?", "if": True,
                                   "noneBranchName": "Classroom", "operator": "and", "version": 2}})
    out_edges = []
    for branch, kind in edges:
        aid = str(uuid.uuid4())
        title, md = terms(kind)
        actions.append({"id": aid, "type": "email", "name": f"Attendee confirmation: {NAMES[kind]}",
                        "attributes": {"subject": subject(kind), "html": build(kind, title, md, site),
                                       "preHeader": "Your seat is confirmed. Here's everything you need for class day.",
                                       "attachments": [], "conditions": [],
                                       "trackingOptions": {"hasTags": False, "hasTrackingLinks": False,
                                                           "hasUtmTracking": False}}})
        out_edges.append({"from": if_id, "to": aid, "branch": branch})
    return {"name": WORKFLOW, "source": {"system": "nbc-booking-engine", "workflowId": "confirmation-by-course-type"},
            "triggers": [{k: t[k] for k in ("type", "name", "conditions") if k in t} for t in regdef["triggers"]],
            "actions": actions, "edges": out_edges, "settings": regdef.get("settings") or {},
            "folderPath": regdef.get("folderPath") or ["NBC Notifications"]}


def push(site: str) -> None:
    """Create or replace the GHL workflow, and take the old single attendee email out of the registration
    workflow so nobody gets two confirmations. Uses the engine's own GHL connection (Sandbox 2 on the test site)."""
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from app import create_app
    from app.integrations import ghl
    import requests

    def _call(method: str, path: str, *, params=None, json_body=None) -> dict:
        """Like ghl._call, but prints GHL's own message when it refuses (a 422 says what's wrong)."""
        if path.startswith("/workflows"):            # the workflows API wants locationId on every call
            params = {"locationId": ghl.location_id(), **(params or {})}
        res = requests.request(method, f"{ghl.API}{path}", params=params, json=json_body, timeout=60,
                               headers={"Authorization": f"Bearer {ghl.token()}", "Version": ghl.API_VERSION,
                                        "Accept": "application/json"})
        if res.status_code >= 400:
            sys.exit(f"GHL {method} {path}: {res.status_code} {res.text[:3000]}")
        return res.json() if res.content else {}

    with create_app().app_context():
        ghl._call = _call            # this script only
        loc = ghl.location_id()
        flows = ghl._call("GET", "/workflows/", params={"locationId": loc}).get("workflows") or []
        by_name = {f.get("name"): f for f in flows}
        reg = by_name.get(REGISTRATION)
        if not reg:
            sys.exit(f"No workflow called {REGISTRATION!r} in this GHL sub-account.")

        def get_def(wid: str) -> dict:
            body = ghl._call("GET", f"/workflows/{wid}/definition")
            body = body.get("data") or body
            return body.get("definition") or body

        regdef = get_def(reg["id"])
        fields = ghl._call("GET", f"/locations/{loc}/customFields", params={"model": "opportunity"})
        field_id = next((f["id"] for f in fields.get("customFields") or []
                         if f.get("fieldKey") == "opportunity.confirmation_type"), None)
        if not field_id:
            sys.exit("GHL has no opportunity field Confirmation Type yet: press “Create missing fields in GHL”.")
        new = _definition(regdef, field_id, site)
        old = by_name.get(WORKFLOW)
        if old:
            ghl._call("PUT", f"/workflows/{old['id']}/status", json_body={"status": "draft"})
            new["version"] = get_def(old["id"]).get("version")
            ghl._call("PUT", f"/workflows/{old['id']}/definition", json_body=new)
            wid = old["id"]
        else:
            made = ghl._call("POST", "/workflows/", json_body=new)
            made = made.get("data") or made
            wid = made.get("workflowId") or made.get("id")
        ghl._call("PUT", f"/workflows/{wid}/status", json_body={"status": "published"})
        print("published", WORKFLOW, wid)

        gone = {a["id"] for a in regdef["actions"] if a["type"] == "email" and a["name"].startswith("Attendee:")}
        if gone:
            ghl._call("PUT", f"/workflows/{reg['id']}/status", json_body={"status": "draft"})
            regdef = get_def(reg["id"])
            regdef["actions"] = [a for a in regdef["actions"] if a["id"] not in gone]
            regdef["edges"] = [e for e in regdef["edges"] if e["to"] not in gone and e["from"] not in gone]
            regdef.pop("triggerRelation", None)
            ghl._call("PUT", f"/workflows/{reg['id']}/definition", json_body=regdef)
            ghl._call("PUT", f"/workflows/{reg['id']}/status", json_body={"status": "published"})
            print("removed the old attendee email from", REGISTRATION)


def main(argv: list[str]) -> None:
    site = argv[argv.index("--site") + 1] if "--site" in argv else os.environ.get(
        "PUBLIC_BASE_URL", "https://test-nbc-booking.replit.app")
    if "--push" in argv:
        push(site.rstrip("/"))
        return
    out = argv[1]
    os.makedirs(out, exist_ok=True)
    for kind in TYPES:
        title, md = terms(kind)
        with open(os.path.join(out, f"{kind}.html"), "w") as fh:
            fh.write(build(kind, title, md, site))
        print(kind, subject(kind))


if __name__ == "__main__":
    main(sys.argv)
