"""Claude (Anthropic's Messages API): reads vendor applicants' documents (app/vendor_checks.py).

Secrets: ANTHROPIC_API_KEY (from console.anthropic.com → API keys). Optional ANTHROPIC_MODEL (default
claude-sonnet-5-5; claude-haiku-5-5 is cheaper, claude-opus-5-5 reads hard documents best).

Claude only reads: each call sends one document (a PDF, or a photo resized to fit) and asks for structured output
(output_config.format, a JSON schema of the fields to read); the answer is JSON in the text block. Code then decides
pass, fix or review from those fields (app/vendor_checks.py), never Claude. Calls go through http.request (retries
429 and 5xx; tests swap its transport).

Not a forced tool call: the current models (Sonnet 5.5, Opus 5.5, ...) refuse tool_choice "tool"/"any" with a 400
(found on 12/11 when the key went in), and structured outputs work on all models.
"""

from __future__ import annotations

import json
import os

from .http import IntegrationError, NotConfigured, request

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"
DEFAULT_MODEL = "claude-sonnet-5-5"


def configured() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())


def model() -> str:
    return os.environ.get("ANTHROPIC_MODEL", "").strip() or DEFAULT_MODEL


# JSON-schema keywords structured outputs don't take; their limits are kept in the field's description instead.
_UNSUPPORTED = ("minimum", "maximum", "minLength", "maxLength", "exclusiveMinimum", "exclusiveMaximum", "multipleOf")


def strict_schema(schema):
    """The schema as structured outputs accept it: every object closed (additionalProperties false), limits moved
    into descriptions."""
    if isinstance(schema, list):
        return [strict_schema(x) for x in schema]
    if not isinstance(schema, dict):
        return schema
    out = {k: strict_schema(v) for k, v in schema.items() if k not in _UNSUPPORTED}
    limits = [f"{k} {schema[k]}" for k in _UNSUPPORTED if k in schema]
    if limits:
        out["description"] = ((schema.get("description") or "").rstrip(". ") + " (" + ", ".join(limits) + ")").strip()
    if out.get("type") == "object" or "properties" in out:
        out["additionalProperties"] = False
    return out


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
        "output_config": {"format": {"type": "json_schema", "schema": strict_schema(schema)}},
        "messages": [{"role": "user", "content": content}],
    })
    stop = body.get("stop_reason")
    if stop in ("refusal", "max_tokens"):
        raise IntegrationError(f"Claude: no reading came back (stop reason {stop!r})")
    text = "".join(b.get("text") or "" for b in body.get("content") or [] if b.get("type") == "text").strip()
    try:
        fields = json.loads(text)
    except ValueError:
        raise IntegrationError(f"Claude: the reading wasn't JSON (stop reason {stop!r})") from None
    if not isinstance(fields, dict):
        raise IntegrationError("Claude: the reading wasn't a JSON object")
    usage = body.get("usage") or {}
    return fields, {"model": body.get("model") or model(), "input_tokens": usage.get("input_tokens"),
                    "output_tokens": usage.get("output_tokens")}
