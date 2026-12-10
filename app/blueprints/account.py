"""Sign in (email and password, Google or Microsoft), create an account, sign out.

`next` is carried through every way in, so someone who was about to book
lands back on that class once they're signed in.
"""

from __future__ import annotations

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for

from .. import auth, oauth


def _booking_context(next_url: str) -> dict | None:
    """The class they were booking, if they came from a Book button (shown beside the form)."""
    import re
    from ..integrations import checkout
    m = re.match(r"^/book/([0-9a-fA-F-]{36})(?:\?|$)", next_url or "")
    return checkout.bookable_session(m.group(1)) if m else None


def _page_args(next_url: str) -> dict:
    return {"next": next_url, "providers": oauth.available(), "booking": _booking_context(next_url)}


bp = Blueprint("account", __name__)


@bp.route("/sign-in", methods=["GET", "POST"])
def sign_in():
    if auth.current_user() and request.method == "GET":
        return redirect(auth.safe_next(request.args.get("next")))
    error, email = None, ""
    if request.method == "POST":
        email = request.form.get("email", "")
        try:
            auth.authenticate(email, request.form.get("password", ""))
            return redirect(auth.safe_next(request.form.get("next")))
        except auth.SignInError as exc:
            error = str(exc)
    next_url = request.values.get("next", "")
    return render_template("account/sign_in.html", error=error, email=email,
                           **_page_args(next_url)), (400 if error else 200)


@bp.route("/create-account", methods=["GET", "POST"])
def create_account():
    if auth.current_user() and request.method == "GET":
        return redirect(auth.safe_next(request.args.get("next")))
    next_url = request.values.get("next", "")
    errors: dict[str, str] = {}
    form = {"first_name": "", "last_name": "", "email": request.args.get("email", "").strip()[:200],
            "intent": request.args.get("as", "student")}
    if request.method == "POST":
        form = {k: request.form.get(k, "") for k in ("first_name", "last_name", "email", "intent")}
        try:
            auth.create_account(password=request.form.get("password", ""), **form)
            if next_url:
                return redirect(auth.safe_next(next_url))
            return redirect(url_for("public.home", welcome=1))
        except auth.SignUpError as exc:
            errors[exc.field] = exc.message
    return render_template("account/create_account.html", form=form, errors=errors,
                           **_page_args(next_url)), (400 if errors else 200)


@bp.get("/sign-in/<provider>")
def oauth_start(provider: str):
    if not oauth.configured(provider):
        abort(404)
    return redirect(oauth.start(provider, request.args.get("next")))


@bp.get("/sign-in/<provider>/callback")
def oauth_callback(provider: str):
    if provider not in oauth.PROVIDERS:
        abort(404)
    next_url = (session.get(oauth.SESSION_KEY) or {}).get("next", "")
    try:
        _uid, go, note = oauth.finish(provider, request.args)
    except auth.SignInError as exc:
        return render_template("account/sign_in.html", error=str(exc), email="",
                               **_page_args(next_url)), 400
    if note:
        flash(note, "ok")
    return redirect(go)


@bp.route("/invite/<token>", methods=["GET", "POST"])
def invite(token: str):
    """Someone booked this person a seat: make (or sign in to) their own account.

    Opening the emailed link proves they read that inbox, so the account's email
    counts as confirmed and the booked class shows on their dashboard."""
    from .. import invites
    found = invites.lookup(token)
    if found is None:
        return render_template("account/invite.html", invite=None, errors={}, form={}, next="",
                               providers=oauth.available()), 404
    here = url_for("account.invite", token=token)
    user = auth.current_user()

    def claimed():
        session["verified"] = True                 # confirmed just now, in this session
        flash(f"Welcome, {found['attendee_first_name']}. Your {found['course_name']} class is below.", "ok")
        return redirect(url_for("me.home"))

    if user is not None:
        if user.email.lower() == found["attendee_email"].lower() and invites.claim(found, user.id):
            return claimed()
        return render_template("account/invite.html", invite=found, other_account=user, errors={}, form={},
                               next=here, providers=oauth.available())
    errors: dict[str, str] = {}
    form = {"first_name": found["attendee_first_name"], "last_name": found["attendee_last_name"]}
    if request.method == "POST" and not found["account_id"]:
        form = {k: request.form.get(k, "") for k in ("first_name", "last_name")}
        try:
            uid = auth.create_account(email=found["attendee_email"], intent="student",
                                      password=request.form.get("password", ""), **form)
            if invites.claim(found, uid):
                return claimed()
        except auth.SignUpError as exc:
            errors[exc.field] = exc.message
    return render_template("account/invite.html", invite=found, errors=errors, form=form, next=here,
                           providers=oauth.available()), (400 if errors else 200)


@bp.route("/welcome/<token>", methods=["GET", "POST"])
def welcome(token: str):
    """An instructor's first sign-in on the live site: choose a password from the emailed link
    (app/password_setup.py). Off on the test site."""
    from .. import password_setup
    if not password_setup.enabled():
        abort(404)
    found = password_setup.lookup(token)
    if found is None:
        return render_template("account/welcome.html", found=None, errors={}), 404
    errors: dict[str, str] = {}
    if request.method == "POST":
        try:
            password_setup.set_password(found, request.form.get("password", ""),
                                        request.form.get("confirm_password", ""))
        except password_setup.SetupError as exc:
            errors[exc.field] = exc.message
        else:
            auth._start_session(found["user_id"])
            flash("Your password is set. Next time, sign in with your email and this password.", "ok")
            return redirect(auth.landing())
    return render_template("account/welcome.html", found=found, errors=errors), (400 if errors else 200)


@bp.post("/sign-out")
def sign_out():
    auth.sign_out()
    return redirect(url_for("public.home"))
