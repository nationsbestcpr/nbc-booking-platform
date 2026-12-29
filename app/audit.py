"""The action log (audit_log): every staff action is recorded, never changed.

Call record() inside the same transaction as the change, so the change and
its log entry are saved together or not at all.
"""

from __future__ import annotations

import json
from typing import Any

from flask import request
from sqlalchemy import text
from sqlalchemy.engine import Connection

from . import auth


def record(conn: Connection, action: str, entity_type: str, entity_id: int | None = None, *,
           before: Any = None, after: Any = None, reason: str | None = None) -> None:
    user = auth.current_user()
    actor_id = user.id
    key = getattr(user, "key", None)
    if key is not None:
        # A call to /api/v1 from another tool (the NBC Ops Hub), for this staff member.
        mark = {"via_api": key.name, "api_key": key.prefix}
        if getattr(user, "on_behalf_of", None):
            # The Ops Hub vouches for this person (customer service has no booking-app account, 0031).
            mark |= {"for": user.on_behalf_of["name"], "for_email": user.on_behalf_of["email"]}
        after = {**after, **mark} if isinstance(after, dict) else ({**mark, "value": after} if after is not None
                                                                   else mark)
    viewing = auth.viewing_as() if key is None else None
    if viewing:
        # An admin using "View as": the admin did it, from this account's role.
        actor_id = viewing["admin_id"]
        mark = {"viewing_as_user_id": user.id, "viewing_as": user.display_name}
        after = {**after, **mark} if isinstance(after, dict) else ({**mark, "value": after} if after is not None
                                                                   else mark)
    conn.execute(text("""
        INSERT INTO audit_log (actor_type, user_account_id, acting_role, action, entity_type, entity_id,
                               reason, before, after, ip)
        VALUES ('user', :uid, :role, :action, :etype, :eid, :reason,
                CAST(:before AS jsonb), CAST(:after AS jsonb), CAST(:ip AS inet))
    """), {
        "uid": actor_id, "role": user.main_role["code"], "action": action, "etype": entity_type,
        "eid": entity_id, "reason": reason,
        "before": None if before is None else json.dumps(before, default=str),
        "after": None if after is None else json.dumps(after, default=str),
        "ip": request.remote_addr,
    })
