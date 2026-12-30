"""Sign in (email and password, Google or Microsoft), create an account, sign out.

`next` is carried through every way in, so someone who was about to book
lands back on that class once they're signed in.
"""

from __future__ import annotations

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for

from .. import auth, db, oauth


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
        form = {k: request.form.get(k, "") for k in ("first_name", "last_name", "email", "intent", "birth_month",
                                                     "birth_year")}
        try:
            birth = _birth_for_signup(form)
            auth.create_account(password=request.form.get("password", ""), birth=birth,
                                **{k: v for k, v in form.items() if not k.startswith("birth_")})
            if next_url:
                return redirect(auth.safe_next(next_url))
            return redirect(url_for("public.home", welcome=1))
        except auth.SignUpError as exc:
            errors[exc.field] = exc.message
    return render_template("account/create_account.html", form=form, errors=errors,
                           **_page_args(next_url)), (400 if errors else 200)


def _birth_for_signup(form: dict):
    """0043: a student gives their birth month and year when they make their account (never on a booking form)."""
    from .. import account_setup
    if form.get("intent") == "instructor" or not (form.get("birth_month") or form.get("birth_year")):
        return None                         # the form asks for it; an account without it is asked on the dashboard
    try:
        return account_setup.read_birth(form)
    except account_setup.PasswordError as exc:
        raise auth.SignUpError(exc.field, exc.message) from None


@bp.post("/account/birth")
def save_birth():
    """0043: an account made before birth month and year were asked gives them on the dashboard."""
    from .. import account_setup
    user = auth.current_user()
    if user is None:
        return redirect(url_for("account.sign_in"))
    try:
        account_setup.save_birth(user.id, *account_setup.read_birth(request.form))
        flash("Thanks, saved.", "ok")
    except account_setup.PasswordError as exc:
        flash(exc.message, "error")
    return redirect(auth.safe_next(request.form.get("next")) or url_for("me.home"))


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
        form = {k: request.form.get(k, "") for k in ("first_name", "last_name", "birth_month", "birth_year")}
        try:
            uid = auth.create_account(email=found["attendee_email"], intent="student", welcome=False,
                                      password=request.form.get("password", ""),
                                      birth=_birth_for_signup({**form, "intent": "student"}),
                                      first_name=form["first_name"], last_name=form["last_name"])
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


@bp.post("/account/choose-password")
def choose_password():
    """The "Choose your password" window (a temporary password from an email): their own password, then on."""
    from .. import account_setup
    user = auth.current_user()
    if user is None:
        return redirect(url_for("account.sign_in"))
    back = auth.safe_next(request.form.get("next")) or url_for("me.home")
    try:
        if account_setup.needs_phone(user.email):               # 12/30: and their own mobile, if it was left empty
            account_setup.save_phone(user.email, request.form.get("phone", ""))
        account_setup.choose_password(user.id, request.form.get("password", ""),
                                      request.form.get("confirm_password", ""))
        if account_setup.needs_birth(user.id) and (request.form.get("birth_month") or request.form.get("birth_year")):
            account_setup.save_birth(user.id, *account_setup.read_birth(request.form))   # 0043: once, on the account
    except account_setup.PasswordError as exc:
        flash(exc.message, "error")
        return redirect(back)
    flash("Your password is saved. Next time, sign in with your email and this password.", "ok")
    return redirect(back)


@bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    """Ask for a "choose a new password" link. The same answer whether or not the email has an account, and at most
    one link every 10 minutes; GHL emails it (app/desk_actions.py)."""
    from .. import desk_actions
    sent, email = False, ""
    if request.method == "POST":
        email = request.form.get("email", "").strip()[:254]
        desk_actions.password_reset(email, by_staff=False)
        sent = True
    return render_template("account/forgot.html", sent=sent, email=email)


@bp.route("/reset/<token>", methods=["GET", "POST"])
def reset_password(token: str):
    """Choose a new password from the emailed link (one use, for a week)."""
    from .. import password_setup
    found = password_setup.lookup(token)
    if found is None:
        return render_template("account/reset.html", found=None, errors={}), 404
    errors: dict[str, str] = {}
    if request.method == "POST":
        try:
            password_setup.set_password(found, request.form.get("password", ""),
                                        request.form.get("confirm_password", ""))
        except password_setup.SetupError as exc:
            errors[exc.field] = exc.message
        else:
            auth._start_session(found["user_id"])
            flash("Your new password is saved. You're signed in.", "ok")
            return redirect(auth.landing())
    return render_template("account/reset.html", found=found, errors=errors), (400 if errors else 200)


@bp.route("/change/<token>", methods=["GET", "POST"])
def class_change(token: str):
    """A student's class was replaced by another: accept the new one, or keep the original (app/class_changes.py)."""
    from .. import class_changes
    found = class_changes.lookup(token)
    if found is None:
        return render_template("account/class_change.html", found=None, done=None, error=None), 404
    done, error = None, None
    if request.method == "POST":
        try:
            done = class_changes.answer(token, accept=request.form.get("choice") == "accept")
        except class_changes.ChangeError as exc:
            error = str(exc)
        if done is not None and not done.get("accepted"):
            # 0039 (12/29): "doesn't work for me" goes straight to picking another date, like a change of date.
            seat = db.fetch_value("SELECT public_id FROM registrations WHERE id = :r", r=found["registration_id"])
            flash("Thanks for letting us know. Pick another date below, or email info@nationsbestcpr.com.", "ok")
            return redirect(url_for("me.change", public_id=seat))
        found = class_changes.lookup(token) or found
    blended = db.fetch_value("SELECT delivery_mode IN ('blended', 'virtual') FROM sessions WHERE id = :s",
                             s=found["to_id"]) if found else False
    return render_template("account/class_change.html", found=found, done=done, error=error, blended=blended,
                           what=class_changes.WHAT), (400 if error else 200)


@bp.post("/sign-out")
def sign_out():
    auth.sign_out()
    return redirect(url_for("public.home"))
