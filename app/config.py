"""Settings, read from environment variables (Replit Secrets in staging/production)."""

from __future__ import annotations

import os


class ConfigError(RuntimeError):
    """Raised at start-up when a required setting is missing or unsafe."""


class Config:
    # local | staging | production. Must match app_settings.environment in the database.
    APP_ENV = os.environ.get("APP_ENV", "local")

    SECRET_KEY = os.environ.get("SECRET_KEY", "")
    DATABASE_URL = os.environ.get("DATABASE_URL", "")

    # Public site address, used in canonical links and structured data.
    PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "http://localhost:5000")

    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"

    # Sign-in lockout: this many wrong passwords in a row locks the sign-in for LOCK_MINUTES.
    SIGN_IN_MAX_FAILURES = 5
    SIGN_IN_LOCK_MINUTES = 15
    PASSWORD_MIN_LENGTH = 10

    # Sites that may show the vendor application in an iframe (space-separated origins, wildcards allowed).
    # "Fill with test data" buttons on /become-a-vendor (demos). Never on the live site; off with "no".
    VENDOR_FORM_DEMO_FILL = os.environ.get("VENDOR_FORM_DEMO_FILL", "yes").strip().lower() not in ("no", "0", "false", "off")
    VENDOR_FORM_FRAME_ANCESTORS = os.environ.get("VENDOR_FORM_FRAME_ANCESTORS",
                                                 "https://nationsbestcpr.com https://*.nationsbestcpr.com")

    # Set by the static preview exporter; adds a banner and switches off forms.
    PREVIEW_MODE = False

    @classmethod
    def validate(cls, cfg: dict) -> None:
        env = cfg["APP_ENV"]
        if env not in {"local", "staging", "production"}:
            raise ConfigError(f"APP_ENV must be local, staging or production, not {env!r}")
        if not cfg.get("DATABASE_URL"):
            raise ConfigError("DATABASE_URL is not set")
        if env != "local":
            if len(cfg.get("SECRET_KEY") or "") < 32:
                raise ConfigError("SECRET_KEY must be set (32+ characters) outside local development")
            cfg["SESSION_COOKIE_SECURE"] = True
        elif not cfg.get("SECRET_KEY"):
            cfg["SECRET_KEY"] = "local-development-only"
