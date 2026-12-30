"""The background worker: `flask --app wsgi worker run`.

The published app starts it beside the web server (scripts/replit-start.sh).
Every few seconds it:
  * releases checkout holds that ran out (and expires their Stripe pages);
  * delivers due outbox jobs (GHL contacts/opportunities, Stripe expiry and refunds);
  * runs the Airtable sync when the last one is older than AIRTABLE_SYNC_MINUTES (default 5);
  * opens and closes instructor bids and queues instructors' GHL notices (app/bidding.py).
When it starts (every publish), it also loads the GHL pipeline's stage ids and
runs a first Airtable sync straight away, so nothing has to be pressed on the
Integrations page after publishing.

Only one worker works at a time, whatever the number of machines: it holds a
Postgres advisory lock for as long as it runs. A second one waits.
"""

from __future__ import annotations

import os
import time
import traceback
from datetime import datetime, timezone

from sqlalchemy import text

from .. import db

LOCK_KEY = 7_202_610_001          # any fixed number; shared by every worker on this database


def _log(msg: str) -> None:
    print(f"[worker] {datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S}Z {msg}", flush=True)


def sync_minutes() -> int:
    try:
        return max(1, int(os.environ.get("AIRTABLE_SYNC_MINUTES", "5")))
    except ValueError:
        return 5


def airtable_due() -> bool:
    from . import airtable, runs
    if not airtable.configured():
        return False
    runs.reap_stale("airtable_sync")          # one cut off by a restart no longer blocks the next
    last = runs.last_finished("airtable_sync")
    if last is None:
        return True
    if last["status"] == "running":
        return False                          # still going (it shows its progress)
    age = (datetime.now(timezone.utc) - last["started_at"]).total_seconds()
    if last["status"] == "failed":
        return age >= max(sync_minutes(), 5) * 60     # don't hammer a broken setup
    return age >= sync_minutes() * 60


def tick() -> dict:
    """One pass. Each step is independent: one failing doesn't stop the others."""
    from . import airtable_sync, checkout, outbox
    done: dict = {}
    from .. import alerts, bidding, class_changes, confirm_reminders, selfservice, waitlist
    for name, step in (("holds_released", checkout.expire_holds),
                       ("waitlist", waitlist.tick),
                       ("credit_reminders", selfservice.remind_credits),
                       ("confirm_reminders", confirm_reminders.tick),
                       ("alerts", alerts.scan),
                       ("cancelled_classes", class_changes.notify_cancelled),
                       ("helper_cutoff", class_changes.co_cutoff),
                       ("class_change_low_moves", class_changes.low_moves),
                       ("jobs", lambda: {k: v for k, v in outbox.run_due().items() if v}),
                       ("airtable", lambda: airtable_sync.run("schedule") if airtable_due() else None),
                       ("bids", bidding.tick)):
        try:
            result = step()
            if result:
                done[name] = result
        except Exception as exc:  # keep the worker alive; the run row / job row has the details
            done[name] = f"error: {exc}"
            _log(f"{name} failed: {exc}")
            if os.environ.get("APP_ENV", "local") == "local":
                traceback.print_exc()
    return done


def pass_once() -> dict:
    """One pass, then end the read transaction: between passes the worker holds no locks, so a publish's
    migration never waits on it."""
    try:
        return tick()
    finally:
        db.end_read()


def on_start() -> dict:
    """First things after a publish: on the test site, clear leftover test applications; GHL stage and custom
    field ids; then a full Airtable sync."""
    from . import airtable, airtable_sync, ghl, runs
    from .http import IntegrationError
    from .. import vendor_applications
    done: dict = {}
    try:
        gone = vendor_applications.remove_test_leftovers()
        if gone:
            done["test_applications_removed"] = ", ".join(gone)
    except Exception as exc:  # never stops the worker
        done["test_applications_removed"] = f"error: {exc}"
    if ghl.configured():
        for name, step, code, severity, ref, prefix in (
                ("ghl_stages", ghl.load_stages, "GHL_PIPELINE", "error", "pipeline",
                 "Couldn't read the GHL pipeline"),
                ("ghl_fields", ghl.load_custom_fields, "GHL_CUSTOM_FIELDS", "warning", "custom-fields",
                 "Opportunities are created without their custom fields")):
            try:
                result = step()
                done[name] = "loaded" + (f", none for {', '.join(result['missing'])}" if result["missing"] else "")
                with db.transaction() as conn:
                    runs.resolve(conn, source="ghl", external_ref=ref)
            except IntegrationError as exc:
                done[name] = f"error: {exc}"
                with db.transaction() as conn:
                    runs.issue(conn, source="ghl", code=code, severity=severity, external_ref=ref,
                               message=f"{prefix}: {exc}")
    if airtable.configured() and airtable_due():      # a quick restart doesn't sync again
        try:
            stats = airtable_sync.run("schedule")
            done["airtable"] = stats.get("status")
        except Exception as exc:  # recorded on the run row; the loop tries again later
            done["airtable"] = f"error: {exc}"
    return done


def run_forever(poll_seconds: int = 15) -> None:
    lock_conn = None
    _log(f"starting (Airtable every {sync_minutes()} min)")
    while True:
        try:
            if lock_conn is None:
                lock_conn = db.engine().connect()
                got = lock_conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_KEY}).scalar()
                lock_conn.commit()
                if not got:
                    lock_conn.close()
                    lock_conn = None
                    _log("another worker is running; waiting")
                    time.sleep(60)
                    continue
                _log("working")
                try:
                    started = on_start()
                finally:
                    db.end_read()
                if started:
                    _log("on start: " + ", ".join(f"{k}: {v}" for k, v in started.items()))
            else:
                lock_conn.execute(text("SELECT 1"))
                lock_conn.commit()
        except Exception as exc:
            _log(f"database not reachable ({exc.__class__.__name__}); retrying")
            try:
                if lock_conn is not None:
                    lock_conn.close()
            except Exception:
                pass
            lock_conn = None
            time.sleep(poll_seconds)
            continue
        done = pass_once()
        if done:
            _log(", ".join(f"{k}: {v}" for k, v in done.items()))
        time.sleep(poll_seconds)
