"""Urgent team alerts posted to a Microsoft Teams channel (0026, Build checklist e30).

The channel's incoming webhook address is a secret: TEAMS_WEBHOOK_URL in the site's Secrets (Teams → the channel →
Workflows → "Post to a channel when a webhook request is received", or a classic Incoming Webhook). Until it is set
nothing is posted and the jobs wait quietly; the alert is still on the desk and emailed.
"""

from __future__ import annotations

import os

from sqlalchemy import text

from .. import db
from . import http
from .http import NotConfigured
from .outbox import handler


def _base_url() -> str:
    from ..waitlist import base_url
    return base_url()


@handler("internal", "teams_alert")
def teams_alert(job: dict) -> None:
    from .. import alerts
    if not alerts.engine_sends():
        return                       # 0032: the Ops Hub sends staff alerts; one queued before the switch is dropped
    url = os.environ.get("TEAMS_WEBHOOK_URL", "").strip()
    if not url:
        raise NotConfigured("Teams: TEAMS_WEBHOOK_URL isn't set, so urgent alerts aren't posted to Teams yet.")
    with db.engine().connect() as conn:
        a = conn.execute(text("""
            SELECT t.id, t.kind, t.desk, t.title, t.detail, t.handled_at, t.created_at, m.name AS city_name,
                   g.name AS group_name
              FROM team_alerts t LEFT JOIN metros m ON m.id = t.metro_id
              LEFT JOIN staff_groups g ON g.code = t.desk
             WHERE t.id = :a"""), {"a": job["payload"]["alert_id"]}).mappings().first()
    if a is None or a["handled_at"] is not None:
        return
    link = f"{_base_url()}/admin/alerts?desk={a['desk']}"
    facts = [{"title": "For", "value": a["group_name"] or a["desk"]}]
    if a["city_name"]:
        facts.append({"title": "City", "value": a["city_name"]})
    card = {
        "type": "message",
        "attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive",
            "content": {
                "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard",
                "version": "1.4",
                "body": [{"type": "TextBlock", "text": "NBC team alert", "weight": "Bolder", "color": "Attention"},
                         {"type": "TextBlock", "text": a["title"], "size": "Medium", "weight": "Bolder", "wrap": True},
                         {"type": "TextBlock", "text": a["detail"] or "", "wrap": True},
                         {"type": "FactSet", "facts": facts}],
                "actions": [{"type": "Action.OpenUrl", "title": "Open team alerts", "url": link}],
            }}],
    }
    http.request("POST", url, service="Teams", json=card)
    with db.transaction() as conn:
        conn.execute(text("""
            INSERT INTO notifications (kind, audience, channel, provider, recipient, subject_type, subject_id,
                                       dedupe_key, status, sent_at)
            VALUES ('team_alert', 'staff', 'teams', 'teams_webhook', 'teams', 'team_alert', :a, :k, 'sent', now())
            ON CONFLICT (dedupe_key) DO NOTHING
        """), {"a": a["id"], "k": f"teams-alert:{a['id']}"})
