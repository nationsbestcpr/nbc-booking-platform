"""Enrollware's registration questions, brought over to the booking app (12/30).

Read from Enrollware's admin (Settings › Site Settings › Custom Registration Questions) on 12/29. Bre at the 12/29
meeting: the booking engine asks what Enrollware asks (the answers are valuable data) and almost every field is
required; the team can edit, reorder or switch off each one on the Booking questions page.

Brought over as Enrollware has them (required where Enrollware marks them *). Not brought over, because the booking
page asks them its own way: "Are you registering on behalf of an employee?" (the Individual / Business choice),
"Are you at least 18 years old?" (the date of birth), the blended-learning agreement (a required checkbox at
checkout), the three Bring a Friend text boxes (Bring a Friend is built in) and the skills-session-only statement
(skills-only sessions aren't sold here). The two "current certification" questions come in switched off: on
Enrollware they belong to instructor-training registrations; the team can switch them on for those courses.

Superadmin › Booking setup › Booking questions › "Add Enrollware's questions" adds any that aren't here yet (matched by
the question's text); one already here is left as it is, so the team's changes are never overwritten.
"""

from __future__ import annotations

from sqlalchemy import text

from . import audit, db

OCCUPATIONS = ["Healthcare", "Teacher", "Manufacturing", "Daycare/Nanny", "Student", "Office job", "Volunteer",
               "Business Owner", "Retired", "Other"]        # "Other" added at the 12/29 test review
HEARD = ["Social Media", "Internet Search", "RedCross.org", "Word of Mouth/Referral", "Returning Customer"]

# (label, help, kind, choices, required, asked_for, active)
QUESTIONS: list[tuple] = [
    ("Occupation", None, "choice", OCCUPATIONS, True, "attendee", True),
    ("Employer or school name", None, "short_text", [], True, "attendee", True),
    ("State Professional Development ID number", "For example MOPD or PA Keys. Write N/A if it doesn't apply.",
     "short_text", [], True, "attendee", True),
    # 12/29 test review: a yes or no; only a Yes asks for that person's name and email (follow_up 'contact', 0041).
    ("Would you like someone else to receive a copy of your certification?",
     "For example your employer or school. To protect your privacy, we only release a copy to the person you name here.",
     "yes_no", [], True, "attendee", True),
    ("How did you hear about us?", None, "choice", HEARD, True, "booking", True),
    # 12/29 test review: only what the texts are for; the opt-out instructions stay in the texts themselves.
    ("Text me about my class: updates, reminders, cancellations and renewal notices", None, "yes_no", [], True,
     "booking", True),
    ("Do you have a current basic-level American Red Cross Adult First Aid/CPR/AED certification that included "
     "hands-on training?", "Please email a copy of your certificate to info@nationsbestcpr.com for our records.",
     "short_text", [], False, "attendee", False),
    ("Do you have a current basic-level American Heart Association BLS certification that included hands-on "
     "training?", "Please email a copy of your certificate to info@nationsbestcpr.com for verification.",
     "short_text", [], False, "attendee", False),
]


FOLLOW_UP = {"Would you like someone else to receive a copy of your certification?": "contact"}


def missing() -> list[tuple]:
    have = {r["label"].lower() for r in db.fetch_all("SELECT label FROM booking_questions")}
    return [q for q in QUESTIONS if q[0].lower() not in have]


def import_all(user_id: int) -> dict:
    """Add each Enrollware question that isn't here yet. Returns {'added': [labels], 'already': n}."""
    todo = missing()
    order = {q[0]: 10 + i * 10 for i, q in enumerate(QUESTIONS)}
    added = []
    with db.transaction() as conn:
        for label, help_text, kind, choices, required, asked_for, active in todo:
            qid = conn.execute(text("""
                INSERT INTO booking_questions (label, help_text, kind, choices, is_required, asked_for, is_active,
                                               sort_order, follow_up, created_by_user_id, updated_by_user_id)
                VALUES (:l, :h, :k, :c, :r, :a, :act, :s, :f, :u, :u) RETURNING id
            """), {"l": label, "h": help_text, "k": kind, "c": choices, "r": required, "a": asked_for,
                   "act": active, "s": order[label], "f": FOLLOW_UP.get(label), "u": user_id}).scalar_one()
            audit.record(conn, "booking_question.add", "booking_question", qid,
                         after={"label": label, "kind": kind, "required": required, "asked_for": asked_for,
                                "active": active, "from": "Enrollware custom registration question"})
            added.append(label)
    return {"added": added, "already": len(QUESTIONS) - len(todo)}
