"""An item's requests and their delivery marks (`listItemRequests`; ROADMAP-2026-12-11, 'The
asks inbox', first slice): whether an answer a person sent reached the item and whether the item
went on with it.

Read from records already written, and nothing is written here:

- each request is the AuditLog entry requestItemChange writes (object kind ``item_request``,
  ``after.item_id`` the item): its id, answer, reason, actor (``by``) and time (``sent_at``);
- ``delivered`` is the item's ledger Event whose transition is ``request`` and whose
  ``facts.request.id`` is the request's (the item workflow took the signal): its ts, its
  ``facts.sequence`` and the state it entered; null when the workflow never took it;
- ``picked_up`` is the first ``sortyard.trace_job`` row (migration 0027) of the item started at
  or after ``delivered.at``: its ``started_at`` and dispatch; null when no Job started after.

A project-confined token reads only its own project's items (`load_item`).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from psycopg.rows import dict_row

from sortyard.api.handlers import Reply, Request, handles, load_item
from sortyard.api.store import Doc

_SENT = (
    "SELECT doc FROM sortyard.audit_log"
    " WHERE workspace_id = %s AND action = 'create'"
    " AND doc -> 'object' ->> 'kind' = 'item_request' AND doc -> 'after' ->> 'item_id' = %s"
    " ORDER BY (doc ->> 'ts')::timestamptz, recorded_at, id"
)
_DELIVERED = (
    "SELECT doc FROM sortyard.event"
    " WHERE workspace_id = %s AND object_kind = 'item' AND object_id = %s"
    " AND transition = 'request' AND doc -> 'facts' -> 'request' ->> 'id' IS NOT NULL"
    " ORDER BY seq"
)
_PICKED_UP = (
    "SELECT started_at, dispatch FROM sortyard.trace_job"
    " WHERE workspace_id = %s AND item_id = %s AND started_at >= %s::timestamptz"
    " ORDER BY started_at, dispatch, attempt LIMIT 1"
)


def _instant(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


@handles("listItemRequests")
def list_item_requests(req: Request) -> Reply:
    item_id = load_item(req)
    with req.conn.cursor(row_factory=dict_row) as cursor:
        sent = [r["doc"] for r in cursor.execute(_SENT, (req.workspace_id, item_id)).fetchall()]
        events = cursor.execute(_DELIVERED, (req.workspace_id, item_id)).fetchall()
        taken: dict[str, Doc] = {}
        for row in events:  # the first Event that took a request is its delivery
            doc = row["doc"]
            taken.setdefault(doc["facts"]["request"]["id"], doc)
        items: list[Doc] = []
        for entry in sent:
            request_id = entry["object"]["id"]
            event = taken.get(request_id)
            delivered: Doc | None = None
            picked_up: Doc | None = None
            if event is not None:
                delivered = {
                    "at": event["ts"],
                    "sequence": event["facts"].get("sequence"),
                    "to": event["transition"].get("to"),
                }
                job = cursor.execute(
                    _PICKED_UP, (req.workspace_id, item_id, event["ts"])
                ).fetchone()
                if job is not None:
                    picked_up = {"at": _instant(job["started_at"]), "dispatch": job["dispatch"]}
            after: dict[str, Any] = entry.get("after") or {}
            items.append(
                {
                    "id": request_id,
                    "answer": after.get("answer"),
                    "reason": entry.get("reason"),
                    "by": entry.get("actor"),
                    "sent_at": entry["ts"],
                    "delivered": delivered,
                    "picked_up": picked_up,
                }
            )
    return Reply(200, {"items": items})
