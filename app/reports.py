"""Manager reports (b-reports, 0025): Superadmin → Reports, permission reports.view.

One page, filtered by dates and city, with what managers otherwise rebuild from Enrollware exports:

    totals       seats sold, money taken, classes held, average fill, no-show rate, credit not yet used
    by_month     seats and money for each month of the range (drawn as bars)
    by_city, by_course, by_channel, top_locations, waiting_list, changes (refunds, moves, credits)

Seats, classes and fill count classes whose date falls in the range (cancelled classes left out). Money counts
payments received and refunds paid in the range. Test-site money (Stripe test mode) is shown on the test site
only: each site counts its own (livemode matches the site). Every table can be downloaded as a CSV.
"""

from __future__ import annotations

import csv
import io
from datetime import date, timedelta

from flask import current_app

from . import db

SOLD = ("confirmed", "awaiting_payment", "completed", "no_show")
TABLES = ("city", "course", "channel", "locations", "waiting", "changes", "months")


def _live() -> bool:
    return current_app.config.get("APP_ENV") == "production"


def default_range(today: date | None = None) -> tuple[date, date]:
    today = today or date.today()
    start = date(today.year - 1, today.month, 1) + timedelta(days=32)
    return date(start.year, start.month, 1), today


def parse_range(start: str | None, end: str | None) -> tuple[date, date]:
    d0, d1 = default_range()
    try:
        d0 = date.fromisoformat(start) if start else d0
        d1 = date.fromisoformat(end) if end else d1
    except ValueError:
        pass
    if d1 < d0:
        d0, d1 = d1, d0
    return d0, d1


def cities(user) -> list[dict]:
    return db.fetch_all("""SELECT id, name, state_code FROM metros WHERE is_active
                             AND user_has_permission(:u, 'reports.view', id) ORDER BY name""", u=user.id)


_CLASSES = """
    FROM sessions s
    JOIN metros m ON m.id = s.metro_id
    JOIN course_families cf ON cf.id = s.course_family_id
    JOIN sites si ON si.id = s.site_id
    LEFT JOIN session_availability av ON av.session_id = s.id
   WHERE s.status <> 'cancelled' AND s.local_date BETWEEN :d0 AND :d1
     AND (CAST(:city AS bigint) IS NULL OR s.metro_id = CAST(:city AS bigint))
     AND user_has_permission(:uid, 'reports.view', s.metro_id)"""


def build(user, d0: date, d1: date, city_id: int | None) -> dict:
    p = {"d0": d0, "d1": d1, "city": city_id, "uid": user.id, "live": _live(), "sold": list(SOLD)}
    classes = db.fetch_one(f"""
        SELECT count(*) AS classes, coalesce(sum(av.sold_seats), 0) AS seats, coalesce(sum(av.seat_limit), 0) AS cap,
               count(*) FILTER (WHERE s.starts_at < now()) AS held
        {_CLASSES}""", **p)
    marks = db.fetch_one("""
        SELECT count(*) FILTER (WHERE r.status = 'completed') AS completed,
               count(*) FILTER (WHERE r.status = 'no_show') AS no_show
          FROM registrations r JOIN sessions s ON s.id = r.session_id
          JOIN metros m ON m.id = s.metro_id
         WHERE s.status <> 'cancelled' AND s.local_date BETWEEN :d0 AND :d1
           AND (CAST(:city AS bigint) IS NULL OR s.metro_id = CAST(:city AS bigint))
           AND user_has_permission(:uid, 'reports.view', s.metro_id)""", **p)
    money = _money(p)
    credit = db.fetch_value("""SELECT coalesce(sum(balance_cents), 0) FROM credit_codes
                                WHERE status = 'active' AND expires_at > now() AND livemode = :live""", live=p["live"])
    marked = (marks["completed"] or 0) + (marks["no_show"] or 0)
    totals = {
        "seats": classes["seats"] or 0, "classes": classes["classes"] or 0, "held": classes["held"] or 0,
        "fill": round(100 * (classes["seats"] or 0) / classes["cap"]) if classes["cap"] else None,
        "money_in": money["in"], "refunded": money["out"], "net": money["in"] - money["out"],
        "no_show_rate": round(100 * (marks["no_show"] or 0) / marked) if marked else None,
        "credit_open": credit or 0,
    }
    return {"totals": totals, "months": by_month(p), "city": by_city(p), "course": by_course(p),
            "channel": by_channel(p), "locations": top_locations(p), "waiting": waiting_list(p),
            "changes": changes(p), "d0": d0, "d1": d1, "city_id": city_id}


def _money(p: dict) -> dict:
    row = db.fetch_one("""
        SELECT (SELECT coalesce(sum(pa.amount_cents), 0) FROM payments pa
                  JOIN orders o ON o.id = pa.order_id
                 WHERE pa.status = 'succeeded' AND pa.livemode = :live
                   AND timezone('America/New_York', coalesce(pa.received_at, pa.created_at))::date BETWEEN :d0 AND :d1
                   AND (CAST(:city AS bigint) IS NULL OR EXISTS (
                        SELECT 1 FROM registrations r JOIN sessions s ON s.id = r.session_id
                         WHERE r.order_id = o.id AND s.metro_id = CAST(:city AS bigint)))) AS money_in,
               (SELECT coalesce(sum(f.amount_cents), 0) FROM refunds f
                  JOIN orders o ON o.id = f.order_id
                 WHERE f.status = 'succeeded' AND o.livemode = :live
                   AND timezone('America/New_York', coalesce(f.processed_at, f.created_at))::date BETWEEN :d0 AND :d1
                   AND (CAST(:city AS bigint) IS NULL OR EXISTS (
                        SELECT 1 FROM registrations r JOIN sessions s ON s.id = r.session_id
                         WHERE r.order_id = o.id AND s.metro_id = CAST(:city AS bigint)))) AS money_out
    """, **{k: p[k] for k in ("live", "d0", "d1", "city")})
    return {"in": row["money_in"] or 0, "out": row["money_out"] or 0}


def by_month(p: dict) -> list[dict]:
    rows = db.fetch_all(f"""
        SELECT to_char(date_trunc('month', s.local_date), 'YYYY-MM') AS month,
               count(*) AS classes, coalesce(sum(av.sold_seats), 0) AS seats, coalesce(sum(av.seat_limit), 0) AS cap
        {_CLASSES}
         GROUP BY 1 ORDER BY 1""", **p)
    money = {r["month"]: r["cents"] for r in db.fetch_all("""
        SELECT to_char(date_trunc('month', timezone('America/New_York', coalesce(pa.received_at, pa.created_at))),
                       'YYYY-MM') AS month, sum(pa.amount_cents) AS cents
          FROM payments pa
         WHERE pa.status = 'succeeded' AND pa.livemode = :live
           AND timezone('America/New_York', coalesce(pa.received_at, pa.created_at))::date BETWEEN :d0 AND :d1
         GROUP BY 1""", live=p["live"], d0=p["d0"], d1=p["d1"])}
    out, seen = [], {r["month"]: r for r in rows}
    m = date(p["d0"].year, p["d0"].month, 1)
    while m <= p["d1"]:
        key = m.strftime("%Y-%m")
        r = seen.get(key, {"classes": 0, "seats": 0, "cap": 0})
        out.append({"month": key, "label": m.strftime("%b %Y"), "short": m.strftime("%b"), "classes": r["classes"],
                    "seats": r["seats"], "fill": round(100 * r["seats"] / r["cap"]) if r["cap"] else None,
                    "money": money.get(key, 0) if p["city"] is None else None})
        m = date(m.year + (m.month == 12), m.month % 12 + 1, 1)
    return out


def _grouped(p: dict, label_sql: str, order: str = "seats DESC") -> list[dict]:
    rows = db.fetch_all(f"""
        SELECT {label_sql} AS label, count(*) AS classes, coalesce(sum(av.sold_seats), 0) AS seats,
               coalesce(sum(av.seat_limit), 0) AS cap,
               coalesce(sum((SELECT count(*) FROM registrations r WHERE r.session_id = s.id AND r.status = 'no_show')), 0)
                 AS no_show
        {_CLASSES}
         GROUP BY 1 ORDER BY {order}, 1""", **p)
    for r in rows:
        r["fill"] = round(100 * r["seats"] / r["cap"]) if r["cap"] else None
    return rows


def by_city(p: dict) -> list[dict]:
    return _grouped(p, "m.name || ', ' || m.state_code")


def by_course(p: dict) -> list[dict]:
    return _grouped(p, "cf.name")


def top_locations(p: dict) -> list[dict]:
    return _grouped(p, "si.name || ' (' || m.name || ')'")[:15]


def by_channel(p: dict) -> list[dict]:
    names = {"web": "Booked online", "phone": "By phone", "invoice": "Invoice", "waitlist_offer": "From the waiting list",
             "admin": "Added by staff (or imported)", "transfer_adjustment": "Transfer price difference"}
    rows = db.fetch_all("""
        SELECT o.channel, count(r.id) AS seats, coalesce(sum(r.amount_paid_cents), 0) AS paid
          FROM registrations r JOIN orders o ON o.id = r.order_id JOIN sessions s ON s.id = r.session_id
         WHERE r.status = ANY(:sold) AND s.status <> 'cancelled' AND s.local_date BETWEEN :d0 AND :d1
           AND (CAST(:city AS bigint) IS NULL OR s.metro_id = CAST(:city AS bigint))
           AND user_has_permission(:uid, 'reports.view', s.metro_id)
         GROUP BY 1 ORDER BY 2 DESC""", **p)
    total = sum(r["seats"] for r in rows) or 1
    for r in rows:
        r["label"] = names.get(r["channel"], r["channel"])
        r["share"] = round(100 * r["seats"] / total)
    return rows


def waiting_list(p: dict) -> list[dict]:
    rows = db.fetch_all("""
        SELECT w.status, count(*) AS n
          FROM waitlist_entries w JOIN sessions s ON s.id = w.session_id
         WHERE s.local_date BETWEEN :d0 AND :d1
           AND (CAST(:city AS bigint) IS NULL OR s.metro_id = CAST(:city AS bigint))
           AND user_has_permission(:uid, 'reports.view', s.metro_id)
         GROUP BY 1""", **p)
    n = {r["status"]: r["n"] for r in rows}
    joined = sum(n.values())
    got = n.get("converted", 0)
    return [
        {"label": "Joined a waiting list", "value": joined},
        {"label": "Got a seat", "value": got, "note": f"{round(100 * got / joined)}% of those who joined" if joined else ""},
        {"label": "Still waiting", "value": n.get("waiting", 0) + n.get("offered", 0) + n.get("card_pending", 0)},
        {"label": "No seat opened", "value": n.get("closed_no_seat", 0)},
        {"label": "Left the list themselves", "value": n.get("left", 0)},
        {"label": "Card refused", "value": n.get("card_declined", 0)},
    ]


def changes(p: dict) -> list[dict]:
    row = db.fetch_one("""
        SELECT (SELECT count(*) FROM registration_transfers t JOIN sessions s ON s.id = t.from_session_id
                 WHERE timezone('America/New_York', t.created_at)::date BETWEEN :d0 AND :d1
                   AND (CAST(:city AS bigint) IS NULL OR s.metro_id = CAST(:city AS bigint))) AS moves,
               (SELECT count(*) FROM registration_transfers t JOIN sessions s ON s.id = t.from_session_id
                 WHERE t.via = 'customer_link' AND timezone('America/New_York', t.created_at)::date BETWEEN :d0 AND :d1
                   AND (CAST(:city AS bigint) IS NULL OR s.metro_id = CAST(:city AS bigint))) AS self_moves,
               (SELECT count(*) FROM refunds f JOIN orders o ON o.id = f.order_id
                 WHERE f.status = 'succeeded' AND o.livemode = :live
                   AND timezone('America/New_York', coalesce(f.processed_at, f.created_at))::date BETWEEN :d0 AND :d1)
                 AS refunds,
               (SELECT coalesce(sum(amount_cents), 0) FROM credit_codes
                 WHERE livemode = :live AND timezone('America/New_York', created_at)::date BETWEEN :d0 AND :d1) AS credit_made,
               (SELECT coalesce(sum(d.amount_cents), 0) FROM credit_redemptions d JOIN credit_codes c ON c.id = d.credit_code_id
                 WHERE c.livemode = :live AND d.reversed_at IS NULL
                   AND timezone('America/New_York', d.created_at)::date BETWEEN :d0 AND :d1) AS credit_used
    """, **{k: p[k] for k in ("d0", "d1", "city", "live")})
    return [
        {"label": "Seats moved to another class", "value": row["moves"],
         "note": f"{row['self_moves']} by the students themselves"},
        {"label": "Refunds paid", "value": row["refunds"], "note": "all cities"},
        {"label": "Credit codes issued", "value": row["credit_made"], "money": True, "note": "all cities"},
        {"label": "Credit used at checkout", "value": row["credit_used"], "money": True, "note": "all cities"},
    ]


def csv_for(report: dict, table: str) -> str:
    out = io.StringIO()
    w = csv.writer(out)
    if table == "months":
        w.writerow(["Month", "Classes", "Seats sold", "Fill %", "Money taken ($)"])
        for r in report["months"]:
            w.writerow([r["label"], r["classes"], r["seats"], r["fill"] if r["fill"] is not None else "",
                        f"{r['money'] / 100:.2f}" if r["money"] is not None else ""])
    elif table in ("city", "course", "locations"):
        w.writerow([{"city": "City", "course": "Course", "locations": "Location"}[table], "Classes", "Seats sold",
                    "Fill %", "No-shows"])
        for r in report[table]:
            w.writerow([r["label"], r["classes"], r["seats"], r["fill"] if r["fill"] is not None else "", r["no_show"]])
    elif table == "channel":
        w.writerow(["How it was booked", "Seats", "Share %", "Paid ($)"])
        for r in report["channel"]:
            w.writerow([r["label"], r["seats"], r["share"], f"{r['paid'] / 100:.2f}"])
    else:
        w.writerow(["What", "Value", "Note"])
        for r in report[table]:
            v = f"{r['value'] / 100:.2f}" if r.get("money") else r["value"]
            w.writerow([r["label"], v, r.get("note", "")])
    return out.getvalue()
