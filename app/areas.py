"""Dashboard areas and their sidebar navigation, and which pages the booking app still shows.

The booking app keeps three things: user management (the Superadmin), the
instructor portal and the student portal (with booking and checkout). The
desk's work (finding students, refunds, moves, cancellations, phone and
invoice bookings, attendance at the desk, waiting lists, class lists) is done
in the NBC Ops Hub through the booking engine's API (/api/v1, docs/api.md).

Each signed-in account opens one area, worked out from its roles
(CurrentUser.area): people who manage users, roles or API keys -> admin (the
Superadmin's user management), other staff -> console (a page pointing them
to the Ops Hub), the instructor role -> instructor, everyone else -> student.
A sidebar item with permissions shows only to accounts holding at least one
of them, and a section with no visible items is left out.

The old desk and admin pages stay as a fallback until the Ops Hub's screens
are live, open only to a Superadmin (FALLBACK_OPEN_TO; the tests open them to
staff to keep testing them). The ones a Superadmin uses day to day (classes,
instructors and locations read from Airtable; integrations, settings, the
action log, test data) are in the Superadmin's sidebar (12/15); the desk's
own pages (FALLBACK) stay off every sidebar and Superadmin → Overview lists
them.

Detail pages light up their list's item: an endpoint 'admin.users_detail'
belongs to the 'admin.users' item.
"""

from __future__ import annotations

from flask import Flask, abort, current_app, request

from . import auth

Item = tuple[str, str, tuple[str, ...]]          # (endpoint, label, any of these permissions)
# Not a permission: shown to an account that has a vendor or Associate Partner application (both tabs show, so
# either track can be started from the other).
VENDOR_APPLICANT = "@vendor_applicant"
# Not a permission: the Superadmin only (the fallback pages they use day to day; never staff, whatever the config).
SUPERADMIN = "@superadmin"

# area -> (title, home endpoint, [(section label, [items])])
_MY_ACCOUNT: tuple[str, list[Item]] = ("My account", [
    ("vendors.my_application", "Vendor application", (VENDOR_APPLICANT,)),
    ("associates.my_application", "Associate Partner application", (VENDOR_APPLICANT,)),
    ("me.payments", "Receipts and payments", ()),          # 12/29: every receipt, payment and refund
    ("me.profile", "Profile", ()),
    ("me.settings", "Password", ()),
])
_RECRUITING: tuple[str, list[Item]] = ("Recruiting", [
    ("vendors.applications", "Vendor applications", ("vendor_application.view",)),
    ("associates.applications", "Associate Partner applications", ("associate_application.view",)),
    ("vendors.tracker", "Applicant tracker", ("vendor_application.view",)),
    ("vendors.ai_report", "AI check report", ("vendor_application.view",)),
    ("vendors.recruiting_settings", "Recruiting settings", ("settings.manage",)),
])
AREAS: dict[str, tuple[str, str, list[tuple[str, list[Item]]]]] = {
    "admin": ("Superadmin", "admin.home", [
        ("People", [
            ("admin.home", "Overview", ()),
            ("admin.users", "Users", ("user.manage",)),                  # "Add a person" is a button there
            ("admin.instructor_accounts_page", "Instructor accounts", ("user.manage",)),
            ("admin.roles", "Roles & permissions", ("user.manage", "role.manage")),
            ("admin.api_keys", "API keys", ("api_key.manage",)),
        ]),
        ("Oversight", [
            ("admin.alerts_page", "Team alerts", ("alerts.view",)),
            ("admin.alert_settings_page", "Alert settings", ("alerts.settings",)),
            ("admin.reports_page", "Reports", ("reports.view",)),
        ]),
        ("Payments", [
            ("admin.promo_codes_page", "Promo codes", ("promo_code.manage",)),     # 0040: SC-, BC-, DC-
        ]),
        _RECRUITING,
        ("Schedule and instructors", [                                 # read from Airtable
            ("admin.classes", "Classes", (SUPERADMIN,)),
            ("admin.instructors", "Instructors", (SUPERADMIN,)),
            ("admin.locations", "Locations", (SUPERADMIN,)),
        ]),
        ("System", [
            ("admin.integrations", "Integrations", (SUPERADMIN,)),
            ("admin.settings", "Business settings", (SUPERADMIN,)),
            ("admin.log", "Action log", (SUPERADMIN,)),
            ("admin.cutover", "Cutover and import", ("system.cutover",)),
            ("admin.history_page", "Enrollware history", ("system.cutover", "history.view")),
            ("admin.test_data", "Test data", (SUPERADMIN,)),
        ]),
        _MY_ACCOUNT,
    ]),
    "console": ("Staff", "console.home", [
        ("Your work", [
            ("console.home", "Where your desk is", ()),
            ("admin.alerts_page", "Team alerts", ("alerts.view",)),
            ("admin.history_page", "Enrollware history", ("history.view",)),
        ]),
        _RECRUITING,
        _MY_ACCOUNT,
    ]),
    "instructor": ("Instructor", "teach.home", [
        ("Teaching", [
            ("teach.home", "Dashboard", ()),
            ("teach.open_classes", "Open classes", ("own.offers_request",)),
            ("teach.availability", "Availability", ("own.availability_manage",)),
            ("teach.certifications", "Certifications", ("own.certs_view",)),
            ("teach.pay", "Pay", ("own.pay_view",)),
        ]),
        _MY_ACCOUNT,
    ]),
    # A new instructor applicant's temporary account (app/applicant_access.py): its applications and password only.
    "applicant": ("Your application", "vendors.my_application", [
        ("Your applications", [
            ("vendors.my_application", "Vendor application", ()),
            ("associates.my_application", "Associate Partner application", ()),
        ]),
        ("Account", [
            ("me.settings", "Password", ()),
        ]),
    ]),
    "student": ("My account", "me.home", [
        ("My classes", [
            ("me.home", "Dashboard", ()),
        ]),
        _MY_ACCOUNT,
    ]),
}

# Pages of the admin and console sections every account allowed by its
# permissions keeps: user management and the staff page.
KEPT = {
    "admin.home", "admin.users", "admin.users_detail", "admin.users_grant", "admin.users_revoke",
    "admin.users_status", "admin.users_new", "admin.view_as", "admin.view_as_stop", "admin.roles",
    "admin.roles_detail", "admin.api_keys", "admin.api_keys_revoke", "console.home",
    "admin.instructor_accounts_page", "admin.instructor_accounts_grant",
    "admin.cutover", "admin.cutover_retire", "admin.cutover_import", "admin.cutover_import_detail",
    # 0025: team alerts and the Enrollware history lookup are for customer service too; reports for Superadmins.
    "admin.alerts_page", "admin.alerts_page_handled", "admin.reports_page", "admin.history_page", "admin.history_map",
    "admin.history_import",
}

# The desk's fallback pages (until the Ops Hub's screens are live), as the Superadmin's overview lists them. The
# fallback pages a Superadmin uses day to day are in their sidebar instead (AREAS["admin"]).
FALLBACK = [
    ("Desk", [("console.desk_today", "Today at the desk"), ("console.find", "Find a student"),
              ("console.new_booking", "Book by phone or invoice"), ("console.refunds_list", "Refunds"),
              ("console.approvals", "Refund approvals")]),
    ("Seats", [("admin.bookings", "Bookings"), ("admin.waitlists", "Waiting lists")]),
    ("Checkout set-up", [("admin.questions", "Booking questions"), ("admin.addons", "Add-ons")]),
]
# Pages reached from another page light up that page's item.
ALSO_UNDER = {"vendors.status_list": "vendors.applications", "vendors.status_edit": "vendors.applications"}


def fallback_open(user: auth.CurrentUser) -> bool:
    """May this person open the fallback pages? A Superadmin always; staff only where the config says."""
    return user.is_admin or (current_app.config.get("FALLBACK_OPEN_TO") == "staff" and user.is_staff)


TEST_SITE_ONLY = {"admin.test_data"}          # never in the live site's sidebar


def area_of(user: auth.CurrentUser) -> str:
    """The account's area; an applicant's temporary account has its own small one until it's validated."""
    from . import applicant_access
    return "applicant" if applicant_access.limited(user) else user.area


def home_endpoint(user: auth.CurrentUser) -> str:
    if area_of(user) == "applicant":
        from . import applicant_access
        return applicant_access.state(user)["endpoint"]
    return AREAS[user.area][1]


def _is_current(endpoint: str, current: str) -> bool:
    current = ALSO_UNDER.get(current, current)
    return current == endpoint or current.startswith(endpoint + "_")


def nav_for(user: auth.CurrentUser) -> list[dict]:
    """[{label, items: [{endpoint, label, current}]}] for this account's area."""
    current = request.endpoint or ""
    live = current_app.config["APP_ENV"] == "production"
    sections = []
    for label, items in AREAS[area_of(user)][2]:
        visible = [{"endpoint": e, "label": l, "current": _is_current(e, current)}
                   for e, l, perms in items if (not perms or any(_holds(user, p) for p in perms))
                   and not (live and e in TEST_SITE_ONLY)]
        if visible:
            sections.append({"label": label, "items": visible})
    return sections


def _holds(user: auth.CurrentUser, perm: str) -> bool:
    if perm == SUPERADMIN:
        return user.is_admin and not auth.viewing_as()
    if perm == VENDOR_APPLICANT:
        from . import associate_applications, vendor_applications
        return vendor_applications.application_stage(user) is not None or associate_applications.has_application(user)
    return perm in user.permissions


def tabs_for(user: auth.CurrentUser) -> list[dict]:
    """Every visible item, flat (used for the dashboard's quick links)."""
    return [item for section in nav_for(user) for item in section["items"]]


def init_app(app: Flask) -> None:
    app.config.setdefault("FALLBACK_OPEN_TO", "superadmin")

    @app.before_request
    def fallback_pages_only_for_superadmin():
        """The desk and admin pages the Ops Hub replaces answer only a Superadmin (others: not found)."""
        if request.blueprint not in ("admin", "console") or request.endpoint in KEPT:
            return None
        user = auth.current_user()
        if user is None or not user.is_staff or auth.viewing_as():
            return None                      # sign-in, permissions and View as answer as before
        if not fallback_open(user):
            abort(404)
        return None

    @app.context_processor
    def inject_area():
        user = auth.current_user()
        if not user:
            return {}
        return {"area_title": AREAS[area_of(user)][0], "area_home": home_endpoint(user), "nav": nav_for(user)}
