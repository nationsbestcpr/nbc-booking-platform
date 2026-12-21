"""Landing page: the classes that are on sale, for everyone.

Signed-in people also get a short greeting based on their role, worked out
from their account (nobody chooses a role). Book opens /book/<class> (book.py).

Only data safe for the public is selected (app/classes.py): never access
codes, on-site contacts or payment details (those live in *_private_details tables).
"""

from __future__ import annotations

from flask import Blueprint, Response, render_template, request

from .. import auth, classes, db

bp = Blueprint("public", __name__)


@bp.get("/")
def home():
    """Upcoming classes in every city, page by page (1, 2, 3 ... N), soonest first.

    The search itself (filters, classes near the visitor, pages) is
    classes.search(), shared with the customer dashboard; see app/classes.py."""
    found = classes.search(classes.filters_from(request.args))
    user = auth.current_user()
    my_classes = classes.next_booked(user.id, user.email, user.email_verified) if user else []
    return render_template("public/home.html", found=found, my_classes=my_classes,
                           welcome=request.args.get("welcome") == "1")


@bp.get("/classes/embed")
def embed():
    """The class search for another website (the NBC site, built in GHL), shown in a frame: filters by city, course
    and date and by the visitor's location, with no header or footer. Booking opens in a new tab, because a sign-in
    cookie doesn't work inside another site's frame. The frame grows to fit (it posts its height to the page).
    Integrations → "Class search on the NBC website" has the code to paste."""
    found = classes.search(classes.filters_from(request.args))
    return render_template("public/embed.html", found=found)


def embed_sites() -> list[str]:
    """The websites allowed to show the class search in a frame (Integrations; any website by default)."""
    from .vendors import parse_sites
    raw = db.fetch_value("SELECT value #>> '{}' FROM app_settings WHERE key = 'class_search_embed_sites'") or "*"
    sites, _ = parse_sites(raw)
    return sites or ["*"]


@bp.after_request
def allow_framing(resp: Response) -> Response:
    if request.endpoint == "public.embed":
        sites = embed_sites()
        resp.headers["Content-Security-Policy"] = "frame-ancestors " + ("*" if sites == ["*"] else
                                                                        " ".join(["'self'", *sites]))
    return resp
