"""Form protection (CSRF): every POST form carries a per-session token.

Forms that are embedded on another site (the vendor application, framed on
nationsbestcpr.com) can't rely on the session cookie: browsers don't send a
SameSite=Lax cookie inside a cross-site frame. Those paths carry a signed,
timed token instead (signed_form_token), checked the same way before the view.
"""

from __future__ import annotations

import hmac
import secrets

from flask import Flask, abort, current_app, request, session
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from markupsafe import Markup

_KEY = "_csrf"
# Webhooks are signed by Stripe / GHL instead.
_EXEMPT_PREFIXES = ("/webhooks/", "/api/")    # the API is called with a key, never a browser session
# Embeddable forms: path -> how long (seconds) their signed token stays good.
SIGNED_TOKEN_PATHS = {"/become-a-vendor": 24 * 3600, "/become-a-vendor/certificates/read": 24 * 3600}
# Paths that take the token of another path's form (the certificate reader is part of the application form).
SIGNED_TOKEN_SHARED = {"/become-a-vendor/certificates/read": "/become-a-vendor"}
# The vendor application carries its uploads (8 slots, 10 MB a file); refuse anything bigger before reading it.
SIGNED_PATH_MAX_BYTES = 90 * 1024 * 1024


def csrf_token() -> str:
    if _KEY not in session:
        session[_KEY] = secrets.token_urlsafe(32)
    return session[_KEY]


def csrf_input() -> Markup:
    return Markup(f'<input type="hidden" name="csrf_token" value="{csrf_token()}">')


def _serializer(purpose: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt=f"form:{purpose}")


def signed_form_token(purpose: str) -> str:
    """A token for an embeddable form: no cookie needed, good for SIGNED_TOKEN_PATHS[purpose] seconds."""
    return _serializer(purpose).dumps({"n": secrets.token_urlsafe(8)})


def signed_form_input(purpose: str) -> Markup:
    return Markup(f'<input type="hidden" name="csrf_token" value="{signed_form_token(purpose)}">')


def check_signed_form_token(purpose: str, token: str, max_age: int) -> bool:
    try:
        _serializer(purpose).loads(token, max_age=max_age)
        return True
    except (BadSignature, SignatureExpired):
        return False


def init_app(app: Flask) -> None:
    app.add_template_global(csrf_input)
    app.add_template_global(signed_form_input)

    @app.before_request
    def check_csrf():
        if request.method != "POST" or request.path.startswith(_EXEMPT_PREFIXES):
            return
        if request.path in SIGNED_TOKEN_PATHS:
            if (request.content_length or 0) > SIGNED_PATH_MAX_BYTES:
                abort(413)
            if not check_signed_form_token(SIGNED_TOKEN_SHARED.get(request.path, request.path),
                                           request.form.get("csrf_token", ""), SIGNED_TOKEN_PATHS[request.path]):
                abort(400, description="This form expired. Reload the page and try again.")
            return
        sent = request.form.get("csrf_token", "")
        if not sent or not hmac.compare_digest(sent, session.get(_KEY, "")):
            abort(400, description="This form expired. Reload the page and try again.")
