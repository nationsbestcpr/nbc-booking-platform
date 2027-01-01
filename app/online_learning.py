"""The online learning link for a booking (12/30, from the 12/29 meetings: the confirmation email must carry it).

The links live in Airtable's "Online Learning Links" table (one row per RCLC class, kept by the Ops Hub). Bre's rules
(her 12/15 email and the 12/29 test review):
  - only rows whose ARC Curriculum Version is r.25, Active is ticked, End Date is after 12/31/2026 and Seats
    Available is above 0 (a link at 0 seats or past its end date is never sent);
  - read live (kept here 10 minutes), so a link changed in Airtable goes into every new confirmation by itself;
  - blended and virtual classes include the online part, so the confirmation carries the link;
  - a skills session doesn't: the link goes out only with the online coursework add-on, and so does Bloodborne
    Pathogens (its own add-on);
  - when no usable link is found, the confirmation says the link follows by email, and customer service is told.
Nothing is copied into the database; the engine never writes to Airtable.
"""

from __future__ import annotations

import time
from datetime import date

TABLE = "Online Learning Links"
NOT_NEEDED = "Not needed: everything is done in class"
COMING = "We'll email you the link to your online learning shortly."
NOT_INCLUDED = "Not included with a skills session. Add the online coursework from your booking page, or call us."
LAST_DAY = "2026-12-31"           # after this date only r.25 links are used (Bre, 12/15)
_cache: dict = {"at": 0.0, "links": []}

FIELDS = ["Course Name", "Registration Link", "End Date", "Seats Available", "ARC Curriculum Version", "Active"]


def _usable(f: dict) -> bool:
    try:
        seats = float(f.get("Seats Available"))
    except (TypeError, ValueError):
        seats = 0
    end = str(f.get("End Date") or "")[:10]
    version = f.get("ARC Curriculum Version")
    version = version.get("name") if isinstance(version, dict) else version
    return bool(f.get("Active")) and version == "r.25" and end > max(LAST_DAY, date.today().isoformat()) \
        and seats > 0 and bool(f.get("Registration Link"))


def links() -> list[dict]:
    """[{name, url}] of the links students may be sent (Airtable read, kept 10 minutes)."""
    # at == 0.0 means never read: on a machine up less than 10 minutes the clock itself is under 600, so an unread
    # cache looked fresh and every confirmation said the link would follow (found 1/2/2027).
    if _cache["at"] and time.monotonic() - _cache["at"] < 600:
        return _cache["links"]
    from .integrations import airtable
    try:
        rows = list(airtable.list_records(TABLE, FIELDS, "AND({Active}, {ARC Curriculum Version} = 'r.25')"))
    except Exception:                         # noqa: BLE001 - Airtable down: keep what we had, try again in a minute
        _cache["at"] = time.monotonic() - 540
        return _cache["links"]
    found = [{"name": f.get("Course Name") or "", "url": f.get("Registration Link") or "",
              "end": str(f.get("End Date") or "")[:10]}
             for f in ((r.get("fields") or {}) for r in rows) if _usable(f)]
    found.sort(key=lambda x: x["end"], reverse=True)          # the link that lasts longest first
    _cache.update(at=time.monotonic(), links=found)
    return found


def _wanted(course: str) -> tuple[str, ...] | None:
    c = course.lower()
    if "bloodborne" in c or "bbp" in c:
        return ("bloodborne",)
    if "bls" in c or "basic life" in c:
        return ("basic life support",)
    if "pediatric" in c or "a&p" in c or "child" in c:
        return ("adult and pediatric", "adult & pediatric")
    if "adult" in c:
        return ("adult first aid",)
    if "first aid" in c:
        return ("blended learning first aid online",)
    return None


def _pick(course: str) -> str | None:
    want = _wanted(course)
    if not want:
        return None
    for link in links():
        n = link["name"].lower()
        if any(w in n for w in want) and ("pediatric" not in n or "pediatric" in want[0]):
            return link["url"]
    return None


def is_skills_session(product_name: str) -> bool:
    return "skills" in (product_name or "").lower()


def for_booking(product_name: str, short_name: str | None, delivery_mode: str,
                addon_codes: list[str] | None = None) -> str | None:
    """What the confirmation's Online learning row says for this seat: the link, NOT_NEEDED (classroom),
    NOT_INCLUDED (a skills session without the coursework add-on) or COMING (no usable link right now)."""
    codes = set(addon_codes or [])
    if is_skills_session(product_name):
        if not codes & {"online-coursework"}:
            return NOT_INCLUDED
    elif delivery_mode not in ("blended", "virtual"):
        return NOT_NEEDED
    return _pick(f"{short_name or ''} {product_name or ''}") or COMING


def bloodborne_link(addon_codes: list[str] | None) -> str | None:
    """The Bloodborne Pathogens link, only when the Bloodborne add-on was bought."""
    if not set(addon_codes or []) & {"bbponline", "bbponline-lamcards"}:
        return None
    return _pick("Bloodborne") or COMING


def confirmation_type(product_name: str, delivery_mode: str, course_code: str | None) -> str:
    """Which confirmation email a seat gets (one GHL template each): instructor_training, skills, virtual, blended
    or classroom."""
    if (course_code or "").upper() == "IT" or "instructor" in (product_name or "").lower():
        return "instructor_training"
    if is_skills_session(product_name):
        return "skills"
    if delivery_mode == "virtual":
        return "virtual"
    if delivery_mode == "blended":
        return "blended"
    return "classroom"
