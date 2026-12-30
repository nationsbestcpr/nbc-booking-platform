"""Test site only: move one of an instructor's classes to today, under way now, so class-day screens can be tried
(attendance, verify roster, class over, finish). 12/31, for the team's testing instructor Jessica Saylor Bell.

    python scripts/class_today.py "Jessica Saylor Bell"            # look only: her classes, nothing changes
    python scripts/class_today.py "Jessica Saylor Bell" --apply    # move her next class with students to today
    python scripts/class_today.py "Jessica Saylor Bell" --apply --session 1234

The class keeps its students, room and length; it starts at the top of the current hour in its own time zone and the
instructor's assignment is marked confirmed. Writes an action-log line. Refuses outside the test site
(PUBLIC_BASE_URL must contain "test"). If the class's Airtable row changes later, the next sync puts its real time back.
Output also goes to class_today.txt.
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

OUT = []


def say(*parts) -> None:
    line = " ".join(str(p) for p in parts)
    OUT.append(line)
    print(line)


def main(argv: list[str]) -> None:
    from sqlalchemy import text

    from app import audit, create_app, db
    name = argv[1]
    apply = "--apply" in argv
    pick = int(argv[argv.index("--session") + 1]) if "--session" in argv else None
    from flask import g

    from app import auth
    app = create_app()
    with app.test_request_context():
        # The action log names who did it: GHL Support (Christopher), who asked for this.
        uid = db.fetch_value("SELECT id FROM user_accounts WHERE email = 'ghlsupport@nationsbestcpr.com'") or \
            db.fetch_value("""SELECT ur.user_account_id FROM user_roles ur WHERE ur.role_code = 'admin'
                               AND ur.revoked_at IS NULL ORDER BY ur.user_account_id LIMIT 1""")
        g.current_user = auth.load_user(uid) if uid else None
        site = os.environ.get("PUBLIC_BASE_URL", "")
        say("site:", site or "(PUBLIC_BASE_URL not set)")
        say("latest outbox job:", db.fetch_value("SELECT max(created_at) FROM outbox_jobs"),
            "| latest action log:", db.fetch_value("SELECT max(occurred_at) FROM audit_log"))
        who = db.fetch_one("""SELECT i.id, a.email, a.display_name FROM instructors i
                                JOIN user_accounts a ON a.id = i.user_account_id
                               WHERE a.display_name ILIKE :n ORDER BY i.id LIMIT 1""", n=name)
        if not who:
            sys.exit(f"No instructor called {name!r}.")
        say("instructor:", who["id"], who["display_name"], who["email"])
        rows = db.fetch_all("""
            SELECT x.id AS asg, x.role, x.status, x.confirmed_at IS NOT NULL AS confirmed, s.id, s.public_id,
                   to_char(s.starts_at AT TIME ZONE s.time_zone, 'YYYY-MM-DD HH24:MI') AS starts,
                   to_char(s.ends_at AT TIME ZONE s.time_zone, 'HH24:MI') AS ends, s.time_zone, s.status AS class_status,
                   s.delivery_mode, si.name AS site,
                   (SELECT count(*) FROM registrations r WHERE r.session_id = s.id
                       AND r.status IN ('confirmed', 'attended', 'completed', 'no_show')) AS students
              FROM assignments x JOIN sessions s ON s.id = x.session_id JOIN sites si ON si.id = s.site_id
             WHERE x.instructor_id = :i AND x.status IN ('assigned', 'completed')
               AND s.starts_at > now() - interval '3 days'
             ORDER BY s.starts_at LIMIT 25""", i=who["id"])
        for r in rows:
            say(f"  session {r['id']} | {r['starts']}-{r['ends']} {r['time_zone']} | {r['site']} | {r['delivery_mode']} |"
                f" {r['role']} {r['status']}{' confirmed' if r['confirmed'] else ''} | class {r['class_status']} |"
                f" {r['students']} students | /teach/classes/{r['public_id']}")
        if apply:
            if "test" not in site:
                sys.exit("Refusing: this only runs on the test site.")
            choices = [r for r in rows if (pick and r["id"] == pick) or
                       (not pick and r["class_status"] == "scheduled" and r["role"] == "lead" and r["students"] > 0)]
            if not choices:
                sys.exit("No class to move (need a scheduled class she leads, with students).")
            moved = None
            for r in choices:
                try:
                    with db.transaction() as conn:
                        row = conn.execute(text("""
                            UPDATE sessions s
                               SET starts_at = date_trunc('hour', now() AT TIME ZONE s.time_zone) AT TIME ZONE s.time_zone,
                                   ends_at = (date_trunc('hour', now() AT TIME ZONE s.time_zone) AT TIME ZONE s.time_zone)
                                             + (s.ends_at - s.starts_at)
                             WHERE s.id = :s
                         RETURNING to_char(s.starts_at AT TIME ZONE s.time_zone, 'YYYY-MM-DD HH24:MI') AS starts,
                                   to_char(s.ends_at AT TIME ZONE s.time_zone, 'HH24:MI') AS ends"""),
                                           {"s": r["id"]}).mappings().first()
                        conn.execute(text("""UPDATE assignments SET confirmed_at = COALESCE(confirmed_at, now())
                                              WHERE id = :a"""), {"a": r["asg"]})
                        audit.record(conn, "test_data.class_today", "session", r["id"],
                                     before={"starts": r["starts"], "ends": r["ends"]},
                                     after={"starts": row["starts"], "ends": row["ends"]},
                                     reason=f"Test site: {who['display_name']}'s class moved to today for class-day testing")
                    moved = (r, row)
                    break
                except Exception as exc:  # noqa: BLE001 - e.g. the room is in use today: try her next class
                    say(f"  session {r['id']} can't move: {str(exc).splitlines()[0][:160]}")
            if not moved:
                sys.exit("None of her classes could move to today.")
            r, row = moved
            say(f"MOVED session {r['id']} ({r['site']}, {r['students']} students): {r['starts']} -> {row['starts']}-{row['ends']}"
                f" {r['time_zone']} | {site.rstrip('/')}/teach/classes/{r['public_id']}")
    with open("class_today.txt", "w") as fh:
        fh.write("\n".join(OUT) + "\n")


if __name__ == "__main__":
    try:
        main(sys.argv)
    except SystemExit as exc:
        OUT.append(str(exc))
        with open("class_today.txt", "w") as fh:
            fh.write("\n".join(OUT) + "\n")
        raise
