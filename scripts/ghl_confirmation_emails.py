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

# What each course type says: Enrollware's R25 course confirmation emails (Settings > Course Types > Course
# Confirmation Email Body, read 12/30 for 516/514 blended, 101 BLS, 415/404 classroom, 716/714 skills, 801 instructor
# and the $50 virtual 516/514/510), without the instructor, photo ID or Enrollware's Student Portal notes.
# "sections" are (heading, [items]) lists or ("!", text) warnings, in Enrollware's order. {LINK} is the online
# learning link from the class card, {SITE} the booking site.
RCLC_STEPS = [
    ("Step 1 - Start your online course", [
        "Click the online learning link above to open the online course.",
        "On the registration page, enter your first name, last name and email address, then click \"Register\".",
        "Once registered, you'll see a confirmation page. Click \"Set Password\".",
        "Go back to your email."]),
    ("Step 2 - Receive your username", [
        "Check your inbox for an email from \"no-reply\" with the subject \"Important Information...\".",
        "Copy the username provided in this email."]),
    ("Step 3 - Access the American Red Cross Learning Center", [
        "Go to redcrosslearningcenter.org and click \"LOGIN\"."]),
    ("Step 4 - Reset your password", [
        "Enter the copied username and click \"FORGOT PASSWORD\".",
        "Enter your email address and click \"SEND\".",
        "Check your inbox for an email with the subject \"Reset your RCLC password\" and click the link to reset it."]),
    ("Step 5 - Set a new password", ["Create and verify a new password, then click \"SET PASSWORD\"."]),
    ("Step 6 - Launch your course", ["Your courses will now be displayed. Select the course and click \"LAUNCH\"."]),
    ("Step 7 - Document completion", [
        "When you finish the online course, take a screenshot or print the completion screen.",
        "Or bring a copy of your completion email to the in-person class.",
        "Look for a \"No-Reply\" email from the American Red Cross confirming completion."]),
]
CHILDREN = ("Please note", ["Children: no children are permitted in the training facility during scheduled classes, "
                            "except for nursing infants."])
CERTIFICATE = ("Certification", ["Your American Red Cross certificate is processed the same day you complete class "
                                 "and emailed to you within a few hours."])
FRIEND = ("P.S. Know someone who needs certification too? Add them to your class for $75 (normally $88 to $108) from "
          "your booking page.")

TYPES = {
    "blended": {
        "title": ("You're", "booked!"),
        "intro": "Thank you for registering! Your class has two parts: the online coursework you complete first, and the "
                 "hands-on skills session in class. Here's how to begin your online coursework.",
        "online": True,
        "sections": [("Instructions to begin your online coursework", [])] + RCLC_STEPS + [CHILDREN],
        "ps": FRIEND,
    },
    "classroom": {
        "title": ("You're", "booked!"),
        "intro": "Thank you for registering! Everything is done in class.",
        "online": False,
        "sections": [
            ("Important: please review the following before your class", [
                "All coursework is completed in class: no online pre-work is required.",
                "Please plan to arrive on time. Timely arrival allows us to process your certification the same day.",
                "Students arriving more than 15 minutes late will not be permitted to attend and will need to register "
                "and pay for another session.",
                "Email: each student must provide a unique email address for course-related information. Students who "
                "share an email will not receive their certification until it is resolved.",
                "Please dress comfortably: skills are performed on the floor, as required by the American Red Cross."]),
            CERTIFICATE, CHILDREN],
        "ps": FRIEND,
    },
    "skills": {
        "title": ("Your skills session is", "booked!"),
        "intro": "Thank you for registering for your in-person skills session.",
        "online": True,
        "sections": [
            ("Important: please review the following before your class", [
                "This is the IN-PERSON SKILLS SESSION only. You must have already purchased and completed (or be "
                "actively working on) the required online coursework.",
                "If you have not purchased the online coursework yet, add it from your booking page or call us at "
                "434-386-7910.",
                "The hands-on skills session must be completed within 90 days of completing the required online training.",
                "Email: each student must provide a unique email address for course-related information. Students who "
                "share an email will not receive their certification until it is resolved."]),
            ("Online coursework", [
                "You must bring proof of online course completion (completion email or screenshot) to your instructor. "
                "Without it, you will not be permitted to attend.",
                "Begin your online training at least 48 hours before your scheduled class. Allow 2 to 3 hours to complete it."]),
            ("!", "If you do not complete the online course before your in-person class, you will not be allowed to "
                  "attend and will be required to register and pay for another class."),
            ("In-person class", [
                "Please plan to arrive on time. Timely arrival allows us to process your certification the same day.",
                "Students arriving more than 5 minutes late will not be permitted to attend and will need to register for "
                "another session.",
                "Please dress comfortably: skills are performed on the floor, as required by the American Red Cross."]),
            CERTIFICATE, CHILDREN],
    },
    "virtual": {
        "title": ("Your virtual class is", "booked!"),
        "intro": "Thank you for registering! Virtual blended learning gives you the best of both worlds: complete a 2.5 to "
                 "3 hour online training at your own pace, then join a live instructor on Zoom for the same hands-on "
                 "skills session as our in-person classes.",
        "online": True,
        "zoom": True,
        "sections": [
            ("!", "Please note: all virtual classes are presented in Eastern Time (ET)."),
            ("Before your class", [
                "This is a BLENDED LEARNING course. It includes both online coursework AND a virtual skills session.",
                "This class and its online training are completely separate from any other class you are registered for.",
                "It has two required parts: online training AND a live Zoom skills session. Both must be completed.",
                "The hands-on skills session must be completed within 90 days of completing the online training."]),
            ("Online training", [
                "Complete your online training using the online learning link above.",
                "You will need to create a NEW login on the Red Cross learning site: it is not the same login you used to "
                "register for this class.",
                "Allow 2.5 to 3 hours to complete it. Start at least 48 hours before your scheduled Zoom session.",
                "You must show proof of completion (your completion email or a screenshot showing the last module "
                "completed) to your instructor at the start of your Zoom session. Without it, you will not be permitted "
                "to participate."]),
            ("!", "If you do not complete the online training before your Zoom session, you will not be allowed to attend "
                  "and will be required to register and pay for another class."),
            ("Troubleshooting your online course", [
                "For tech support during business hours: 434-386-7910.",
                "For Red Cross tech support outside business hours: 800-733-2767."]),
            ("Equipment", [
                "Required equipment: adult CPR manikin, infant CPR manikin, AED trainer and first aid supplies (gloves, "
                "gauze pad, roller bandage).",
                "Equipment is the responsibility of the student. Kits must be ordered at least 7 days before class to "
                "allow time for shipping.",
                "Students without the required equipment at the time of class will not be permitted to attend."]),
            ("!", "If you do not have the required equipment for your Zoom session, you will not be allowed to attend and "
                  "will be required to register and pay for another class."),
            ("Your Zoom session", [
                "Log in to Zoom at least 15 minutes before class starts to get set up and test your connection, using "
                "the Zoom link above."]),
            ("!", "If you are more than 5 minutes late to the Zoom session, you will not be allowed to attend and will be "
                  "required to register and pay for another class."),
            CERTIFICATE],
    },
    "instructor_training": {
        "title": ("Your Instructor Course is", "booked!"),
        "note": "You will receive a separate email from American Red Cross/Salesforce. You may disregard that email: it is "
                "not related to your training with Nation's Best CPR.",
        "intro": "Thank you for registering for the American Red Cross First Aid/CPR/AED Instructor Course r.25! We are "
                 "excited to be part of your journey to becoming a certified CPR instructor.",
        "online": False,
        "sections": [
            ("Next steps", [
                "Review the first-time instructor candidate requirements and make sure you have completed all the "
                "preparation steps before class: a valid base-level certificate, the assigned online learning completed "
                "before class, and the current course materials (Instructor Manual).",
                "Please email a copy of your current base-level certification to info@nationsbestcpr.com. This is an "
                "American Red Cross requirement and is needed to attend class.",
                "A separate email with instructions and links for your online coursework will be sent to you shortly. "
                "Please use it as your guide for course preparation."]),
            ("!", "If you do not have a valid base-level certification or have not completed the online coursework before "
                  "class, you will not be permitted to attend and will need to register and pay for another session."),
            ("About your instructor certification", []),
            ("¶", "Becoming a certified CPR instructor will not only let you earn an excellent income on a flexible "
                  "schedule: it changes the world around you in ways you may never fully realize. From the hundreds of "
                  "students you'll teach each year, some will go on to help save lives, and in turn will help hundreds "
                  "more. The impact of CPR is truly immeasurable!"),
            ("Please note", ["Children are not permitted in the training facility during scheduled classes."])],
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
        f'text-transform:uppercase;color:{RED};margin:0 0 10px 0;">|&nbsp; Booking confirmed &nbsp;|</p><h1 '
        f'style="{F}font-size:28px;line-height:1.2;color:{NAVY};margin:0;font-weight:bold;">{a} '
        f'<span style="color:{RED};">{b}</span></h1></td></tr>',
        f'<tr><td style="padding:0 36px 8px 36px;">'
        + (_p(html.escape(t["note"]), 14, "#c2410c", "font-style:italic;") if t.get("note") else "")
        + f'{_p("Hi {{contact.first_name}},")}{_p(html.escape(t["intro"]))}'
        f'</td></tr>',
        f'<tr><td style="padding:0 36px 22px 36px;"><table role="presentation" width="100%" cellpadding="0" '
        f'cellspacing="0" style="background-color:#f4f6fb;border-left:4px solid {NAVY};border-radius:10px;"><tr><td '
        f'style="padding:16px 22px 10px 22px;"><p style="{F}font-size:12px;font-weight:bold;letter-spacing:1.5px;'
        f'text-transform:uppercase;color:{RED};margin:0 0 6px 0;">Your class</p><table role="presentation" '
        f'width="100%" cellpadding="0" cellspacing="0">{"".join(rows)}</table></td></tr></table></td></tr>',
    ]
    for head, body in t["sections"]:
        if head == "!":
            parts.append(f'<tr><td style="padding:0 36px 16px 36px;"><table width="100%" cellpadding="0" cellspacing="0" '
                         f'style="background-color:#fbf3f2;border-left:4px solid {RED};border-radius:8px;"><tr><td style='
                         f'"padding:12px 16px;{F}font-size:15px;line-height:1.55;color:{INK};">&#9888; {html.escape(body)}'
                         f'</td></tr></table></td></tr>')
        elif head == "¶":
            parts.append(f'<tr><td style="padding:0 36px 16px 36px;">{_p(html.escape(body), 15)}</td></tr>')
        else:
            parts.append(_checks(html.escape(head), body))
    if t.get("ps"):
        parts.append(f'<tr><td style="padding:0 36px 14px 36px;">{_p(html.escape(t["ps"]), 15)}</td></tr>')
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
