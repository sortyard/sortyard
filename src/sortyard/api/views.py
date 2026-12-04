"""Console views (owner intent I96: Sortyard ships its dashboard): `listViews` and `getView`.

A view is what the console renders at one of its routes: A2UI v1.0 messages against Sortyard's
catalog and the API reads that fill the surface's data model (`sortyard.console.views` holds
the rules a spec must keep). The two reads answer the workspace's stored views
(`sortyard.console_view`, migration 0007) and the views Sortyard ships, packaged under
`src/sortyard/console/views/*.json`, marked `builtin: true`. A built-in view's id is the
workspace's to replace: a stored row under a built-in view's id is served in its place (the
workspace's own board, say), so every stored row is readable. Built-in files are checked by the
test suite, not here, so a request never fails on one. Every view is the workspace's, so a
project-confined token reads them too: a view holds no data, only which reads fill it.
"""

from __future__ import annotations

from datetime import UTC
from typing import Any

from psycopg.rows import dict_row

from sortyard.api.handlers import Reply, Request, handles
from sortyard.api.store import Doc, not_found
from sortyard.console import views

_VIEWS = (
    "SELECT id, title, route, spec, version, created_by, updated_at"
    " FROM sortyard.console_view WHERE workspace_id = %s"
)


def _stored(row: dict[str, Any]) -> Doc:
    return {
        "id": row["id"],
        "title": row["title"],
        "route": row["route"],
        "spec": row["spec"],
        "version": row["version"],
        "builtin": False,
        "created_by": row["created_by"],
        "updated_at": row["updated_at"].astimezone(UTC).isoformat().replace("+00:00", "Z"),
    }


@handles("listViews")
def list_views(req: Request) -> Reply:
    builtin = views.builtin_views()
    with req.conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(_VIEWS + " ORDER BY id", (req.workspace_id,)).fetchall()
    stored = [_stored(r) for r in rows]
    replaced = {v["id"] for v in stored}
    shipped = [builtin[k] for k in sorted(builtin) if k not in replaced]
    return Reply(200, {"items": [*shipped, *stored]})


@handles("getView")
def get_view(req: Request) -> Reply:
    view_id = req.params["view_id"]
    with req.conn.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(_VIEWS + " AND id = %s", (req.workspace_id, view_id)).fetchone()
    if row is not None:
        return Reply(200, _stored(row))
    builtin = views.builtin_views().get(view_id)
    if builtin is None:
        raise not_found("view", view_id)
    return Reply(200, builtin)
