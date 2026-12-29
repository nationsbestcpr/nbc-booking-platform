"""Enrollware's product add-ons, brought over to the booking app (12/29).

Read from Enrollware's admin (Settings › Product Add-ons, and Course Types for which courses offer each) on 12/29:
30 add-ons. 29 are listed here; "Last Minute Offer - Bring A Friend!" isn't, because the booking app has Bring a Friend
built in (Business settings).

Shown on booking pages: the five Enrollware offers on its current (r.25) courses (besides Bring a Friend): the laminated card, Bloodborne
Pathogens online, the $55 renewal, healthcare CEU access, and First Aid (virtual) with BLS. Everything else comes in
hidden, so the team decides: Online Coursework (for skills-only sessions, which this app doesn't sell separately yet),
the virtual-class kits and upgrades, the challenge-course bundle, the r.21 First Aid blended add-on, gift
certificates, supplies and kits, other renewals, reschedule insurance and the bulk-student blocks (none of these are
on an Enrollware r.25 course page).

"Ships" is Enrollware's Shippable flag (the booking page asks for an address). Enrollware's "default to yes" (on its
laminated card) has no equivalent here: customers tick it themselves. Courses: none listed = every course; a
(course, format) pair limits it to blended or in-class classes, as Enrollware's course types do. Checked against
Enrollware's r.25 course types on 12/29: blended First Aid/CPR/AED (516, 514): BBP, $55 renewal, lam card, Bring A
Friend; in class (415, 404): the same plus healthcare CEUs; BLS (101): those plus First Aid virtual; Instructor
course (801): BBP and lam card.

Superadmin › Booking setup › Add-ons › "Add Enrollware's add-ons" adds any that aren't here yet (by code); one already
here is left as it is, so the team's changes are never overwritten.
"""

from __future__ import annotations

from sqlalchemy import text

from . import audit, db

FA, BLS = "FA_CPR_AED", "BLS"
FA_IN_CLASS = (FA, "classroom")      # Enrollware's in-class course types (415, 404); blended are 516, 514

# code, name, description, price (cents), per, shown, ships, course codes, Enrollware product code
ADDONS: list[tuple] = [
    ("lamcard", "Laminated Certification Card (non-refundable)", "A laminated copy of your certification card, mailed to you.",
     725, "seat", True, True, [], "LAMCARD (NON REFUNDABLE)"),
    ("bbponline", "Bloodborne Pathogens Online - OSHA approved Certification (non-refundable)", None,
     4500, "seat", True, False, [], "BBPONLINE"),
    ("renew2028", "Get your Renewal for just $55 and receive ongoing education and updates between trainings!",
     "Purchase your certification renewal now to lock in this limited time rate of only $55! (Non-refundable)",
     5500, "seat", True, False, [FA, BLS], "RENEW2028"),
    ("hcpm", "Online Healthcare CEU Access - 30 days unlimited access to 400+ accredited courses (non-refundable)",
     "Access on-demand healthcare training courses to earn CEUs for CNAs, HHAs, PCAs, and more. All work is done online "
     "and certificates are signed by an RN. Just $35 to get started; upgrade anytime for as little as $19/mo.",
     3500, "seat", True, False, [FA_IN_CLASS, BLS], "HCPM"),
    ("vfa", "ARC First Aid Certification (meets OSHA req) - online course plus virtual with live instructor (non-refundable)",
     "Take your American Red Cross First Aid course virtually: complete the online coursework, then a Zoom call with an "
     "instructor for the 1 hour 15 minute skills portion.",
     6500, "seat", True, False, [BLS], "VFA"),
    ("online-coursework", "Online Coursework (required before attending a Skills Session, non-refundable)",
     "The online coursework required to take a blended skills session. If you already have access to the online "
     "coursework, don't add this.",
     4700, "seat", False, False, [FA], "ONLINE COURSEWORK"),
    ("bbponline-lamcards", "Bloodborne Pathogens Online - OSHA approved Certification & Laminated CPR and Bloodborne "
     "Pathogens Certification Cards", None,
     5875, "seat", False, True, [FA], "BBPONLINE & LAMCARDS"),
    ("arc-first-aid-blended-add-on", "ARC First Aid Blended Add-On (extends class by 75 minutes)",
     "ARC First Aid: online coursework required before this in-person, hands-on skills session. Completion yields a "
     "2-year, OSHA approved certification.",
     5000, "seat", False, False, [BLS], "ARC FIRST AID BLENDED ADD-ON"),
    ("gift-card", "Gift Certificate (non-refundable)", None,
     8800, "booking", False, True, [], "GIFT CARD"),
    ("a-p-skills", "Adult & Pediatric First Aid/CPR/AED Skills Session",
     "Online coursework required before this in-person, hands-on skills session. Completion yields a 2-year, OSHA "
     "approved certification.",
     7500, "seat", False, False, [FA], "A&P SKILLS"),
    ("adult-first-aid-cpr-aed-skills", "Adult First Aid/CPR/AED Skills Session",
     "A 2-year certification that meets OSHA requirements. Online coursework is required before the in-person, "
     "hands-on skills session.",
     6500, "seat", False, False, [FA], "ADULT FIRST AID/CPR/AED SKILLS"),
    ("virtual-adult-pediatric-kit", "VIRTUAL Adult & Pediatric FA/CPR/AED KIT, shipping included (non-refundable)",
     "Virtual kit for the Adult and Pediatric FA/CPR/AED class: adult manikin, infant manikin, AED trainer, first aid "
     "supplies.",
     8000, "seat", False, True, [FA], "VIRTUAL ADULT & PEDIATRIC FA/CPR/AED"),
    ("virtual-adult-only-kit", "VIRTUAL ADULT ONLY FA/CPR/AED KIT, shipping included (non-refundable)",
     "Virtual kit for the Adult FA/CPR/AED class: adult manikin, AED trainer, first aid supplies.",
     6000, "seat", False, True, [FA], "VIRTUAL ADULT ONLY FA/CPR/AED KIT"),
    ("virtual-first-aid-only-kit", "VIRTUAL FIRST AID ONLY kit, shipping included (non-refundable)",
     "Virtual kit for the First Aid Only class: limb trainer, gloves, gauze pads and gauze roll.",
     1500, "seat", False, True, [FA], "VIRTUAL FIRST AID ONLY"),
    ("virshp", "Virtual Course Equipment Shipping (required)",
     "Equipment for virtual training courses is shipped with a prepaid return label.",
     2500, "seat", False, False, [FA], "VIRSHP"),
    ("va25dm1", "Take Your Hands On Portion 100% Virtually Via Zoom! Same certificate (Adult, non-refundable)",
     "Upgrade the ARC Adult FA/CPR/AED to a virtual course, including all equipment and supplies. This enrolls you in "
     "the virtual version of the class, held on Zoom.",
     2500, "seat", False, True, [FA], "VA25DM1"),
    ("va35dm2", "Take Your Hands On Portion 100% Virtually Via Zoom! Same certificate (Adult, non-refundable)",
     "Upgrade the ARC Adult FA/CPR/AED to a virtual course, including all equipment and supplies. This enrolls you in "
     "the virtual version of the class, held on Zoom.",
     3500, "seat", False, True, [FA], "VA35DM2"),
    ("vap25dm1", "Take Your Hands On Portion 100% Virtually Via Zoom! Same certificate (Adult & Pediatric, "
     "non-refundable)",
     "Upgrade the ARC Adult and Pediatric FA/CPR/AED to a virtual course, including all equipment and supplies. This "
     "enrolls you in the virtual version of the class, held on Zoom.",
     2500, "seat", False, True, [FA], "VAP25DM1"),
    ("vap35dm2", "Take Your Hands On Portion 100% Virtually Via Zoom! Same certificate (Adult & Pediatric, "
     "non-refundable)",
     "Upgrade the ARC Adult and Pediatric FA/CPR/AED to a virtual course, including all equipment and supplies. This "
     "enrolls you in the virtual version of the class, held on Zoom.",
     3500, "seat", False, True, [FA], "VAP35DM2"),
    ("dispsup", "Disposable First Aid Supplies (not needed with an initial kit purchase; allow 7 days to mail)",
     "One pair of gloves, one face shield, one gauze roller and one gauze pad.",
     500, "seat", False, True, [], "DISPSUP"),
    ("adult-infant-bvm-kit", "Adult & Infant BVM Kit", "1 adult and 1 infant BVM, 1 one-way valve.",
     4600, "seat", False, True, [], "ADULT & INFANT BVM KIT"),
    ("manikin-aed-trainer-kit", "Adult / Infant Manikin & AED Trainer Kit", "1 adult and 1 infant manikin, 1 AED trainer.",
     9000, "seat", False, True, [], "MANIKIN & AED TRAINER KIT"),
    ("nbcfs-lamcard", "NBCFS Laminated Certification Card (non-refundable)", None,
     0, "seat", False, True, [], "NBCFS LAMCARD (NON REFUNDABLE)"),
    ("renew4life", "Renewals for Life",
     "Pay for your lifetime certification renewal course now and get it for just $250! You still register and attend "
     "class to renew; certifications are not renewed automatically.",
     25000, "seat", False, False, [FA, BLS], "RENEW4LIFE"),
    ("renewnow50", "Renewal One Time", "Pay for your certification renewal course now and get it for just $50!",
     5000, "seat", False, False, [FA, BLS], "RENEWNOW50"),
    ("rsin", "Reschedule Insurance", "Covers one reschedule at any time before or after the class date.",
     1000, "seat", False, False, [], "RSIN"),
    ("additional-a-p-bulk-student", "Additional bulk students, Adult & Pediatric (10)", None,
     10000, "booking", False, False, [FA], "ADDITIONAL A&P BULK STUDENT"),
    ("second-additional-a-p-bulk-student", "Second Adult & Pediatric bulk add-on students (10)", None,
     10000, "booking", False, False, [FA], "SECOND -ADDITIONAL A&P BULK STUDENT"),
    ("3rd-additional-a-p-bulk-student", "Third additional Adult & Pediatric bulk students (10)", None,
     10000, "booking", False, False, [FA], "3RD ADDITIONAL A&P BULK STUDENT"),
]


def missing() -> list[tuple]:
    have = {r["code"] for r in db.fetch_all("SELECT code FROM addons")}
    return [a for a in ADDONS if a[0] not in have]


def import_all(user_id: int) -> dict:
    """Add each Enrollware add-on that isn't here yet. Returns {'added': [names], 'already': n}."""
    families = {r["code"]: r["id"] for r in db.fetch_all("SELECT id, code FROM course_families")}
    added = []
    todo = missing()
    order = {a[0]: 10 + i for i, a in enumerate(ADDONS)}
    with db.transaction() as conn:
        for code, name, desc, cents, per, shown, ships, courses, ew_code in todo:
            aid = conn.execute(text("""
                INSERT INTO addons (code, name, description, price_cents, per, show_on_booking_page, sort_order, ships,
                                    created_by_user_id, updated_by_user_id, books_virtual_course)
                VALUES (:c, :n, :d, :p, :per, :shown, :s, :ships, :u, :u, :vc)
                ON CONFLICT (code) DO NOTHING RETURNING id
            """), {"c": code, "n": name, "d": desc, "p": cents, "per": per, "shown": shown,
                   "s": order[code], "ships": ships, "u": user_id,
                   # 0033: Virtual First Aid comes with a seat in a virtual First Aid Only class, picked at booking
                   "vc": "First Aid" if code == "vfa" else None}).scalar()
            if aid is None:
                continue
            pairs = [(c, None) if isinstance(c, str) else c for c in courses]
            ids = [families[c] for c, _ in pairs if c in families]
            for c, mode in pairs:
                if c in families:
                    conn.execute(text("INSERT INTO addon_courses (addon_id, course_family_id, delivery_mode) "
                                      "VALUES (:a, :f, :m)"), {"a": aid, "f": families[c], "m": mode})
            audit.record(conn, "addon.add", "addon", aid,
                         after={"code": code, "name": name, "price_cents": cents, "per": per,
                                "show_on_booking_page": shown, "ships": ships, "courses": ids,
                                "formats": {c: m for c, m in pairs if m},
                                "from": f"Enrollware add-on {ew_code}"})
            added.append(name)
    return {"added": added, "already": len(ADDONS) - len(todo)}
