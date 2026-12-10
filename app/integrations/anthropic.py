"""Claude (Anthropic's Messages API): reads vendor applicants' documents (app/vendor_checks.py).

Secrets: ANTHROPIC_API_KEY (from console.anthropic.com → API keys). Optional ANTHROPIC_MODEL (default
claude-sonnet-5-5; claude-haiku-5-5 is cheaper, claude-opus-5-5 reads hard documents best).

Claude only reads: each call sends one document (a PDF, or a photo resized to fit) and forces one tool,
`record_reading`, whose input schema is the list of fields to read. Code then decides pass, fix or review from those
fields (app/vendor_checks.py), never Claude. Calls go through http.request (retries 429 and 5xx; tests swap its
transport).
"""

from __future__ import annotations

import os

from .http import IntegrationError, NotConfigured, request

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"
DEFAULT_MODEL = "claude-sonnet-5-5"


def configured() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())


def model() -> str:
    return os.environ.get("ANTHROPIC_MODEL", "").strip() or DEFAULT_MODEL


def read(*, system: str, content: list[dict], schema: dict, max_tokens: int = 1500) -> tuple[dict, dict]:
    """Ask Claude to fill in `schema` from `content` (document or image blocks plus text).

    Returns (the fields, {"model", "input_tokens", "output_tokens"})."""
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        raise NotConfigured("Claude: ANTHROPIC_API_KEY is not set, so documents wait unchecked")
    body = request("POST", API_URL, service="Claude", timeout=180, headers={
        "x-api-key": key, "anthropic-version": API_VERSION, "content-type": "application/json",
    }, json={
        "model": model(),
        "max_tokens": max_tokens,
        "system": system,
        "tools": [{"name": "record_reading", "description": "Record what the document shows.",
                   "input_schema": schema}],
        "tool_choice": {"type": "tool", "name": "record_reading"},
        "messages": [{"role": "user", "content": content}],
    })
    for block in body.get("content") or []:
        if block.get("type") == "tool_use" and block.get("name") == "record_reading":
            usage = body.get("usage") or {}
            return dict(block.get("input") or {}), {"model": body.get("model") or model(),
                                                    "input_tokens": usage.get("input_tokens"),
                                                    "output_tokens": usage.get("output_tokens")}
    raise IntegrationError(f"Claude: no reading came back (stop reason {body.get('stop_reason')!r})")
