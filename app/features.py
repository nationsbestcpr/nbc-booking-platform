"""Switches for work that isn't on the live site yet.

replacing_enrollware(): what the Ops Hub needs so it can stop reading from and writing to Enrollware (12/2):
Red Cross class numbers, kits that ship, the saved card and charging it, card disputes from Stripe, and extra pay
for instructors (migration 0014). On the test site and local copies only, until NBC switches it on for the live
site (REPLACING_ENROLLWARE=1 in the live site's Secrets). The tables exist everywhere; with the switch off, the
API answers 404 for these, checkout asks no shipping address and saves no card, and dispute events are ignored.
"""

from __future__ import annotations

import os

from flask import current_app

OFF_MESSAGE = "This isn't switched on for this site yet (it's on the test site only)."


def replacing_enrollware() -> bool:
    if "REPLACING_ENROLLWARE" in current_app.config:
        return bool(current_app.config["REPLACING_ENROLLWARE"])
    env = os.environ.get("REPLACING_ENROLLWARE", "").strip().lower()
    if env in ("1", "yes", "true", "on"):
        return True
    if env in ("0", "no", "false", "off"):
        return False
    return current_app.config["APP_ENV"] != "production"
