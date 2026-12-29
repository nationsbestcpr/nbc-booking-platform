"""The online learning link for a booking (12/30, from the 12/29 meeting: the confirmation email must carry it).

The links live in Airtable's "Online Learning Links" table (one row per RCLC class, kept by the Ops Hub); the ones
students get are the rows marked Main Link and Active (A&P, Adult, BLS and Bloodborne Pathogens, r.25). The engine
reads them (read only) when it needs them, keeping them for 10 minutes; nothing is copied into the database.

A blended or virtual class gets its course's link; a classroom class needs none.
"""

from __future__ import annotations

import time

TABLE = "Online Learning Links"
NOT_NEEDED = "Not needed: everything is done in class"
_cache: dict = {"at": 0.0, "links": []}


def links() -> list[dict]:
    """[{name, url}] of the main, active links, newest first (Airtable read, cached 10 minutes)."""
    if time.monotonic() - _cache["at"] < 600:
        return _cache["links"]
    from .integrations import airtable
    try:
        rows = list(airtable.list_records(TABLE, ["Course Name", "Registration Link"],
                                          "AND({Main Link}, {Active})"))
    except Exception:                         # noqa: BLE001 - Airtable down: keep what we had, try again in a minute
        _cache["at"] = time.monotonic() - 540
        return _cache["links"]
    found = [{"name": (r.get("fields") or {}).get("Course Name") or "",
              "url": (r.get("fields") or {}).get("Registration Link") or ""} for r in rows]
    found = [f for f in found if f["url"]]
    _cache.update(at=time.monotonic(), links=found)
    return found


def _pick(course: str) -> str | None:
    """The link whose course name fits: BLS, Adult and Pediatric, or Adult only."""
    c = course.lower()
    if "bls" in c or "basic life" in c:
        want = ("basic life support",)
    elif "pediatric" in c or "a&p" in c or "child" in c:
        want = ("adult and pediatric", "adult & pediatric")
    elif "adult" in c:
        want = ("adult first aid",)
    elif "bloodborne" in c or "bbp" in c:
        want = ("bloodborne",)
    else:
        return None
    for link in links():
        n = link["name"].lower()
        if any(w in n for w in want) and ("pediatric" not in n or "pediatric" in want[0]):
            return link["url"]
    return None


def for_booking(product_name: str, short_name: str | None, delivery_mode: str) -> str | None:
    """The link to send for this seat, NOT_NEEDED for a classroom class, None when none is found."""
    if delivery_mode not in ("blended", "virtual"):
        return NOT_NEEDED
    return _pick(f"{short_name or ''} {product_name or ''}")
