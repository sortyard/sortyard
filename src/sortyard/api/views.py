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

`saveView` writes one (SY-DEC-023: the API checks a view before storing it). A spec is refused
(422, every reason named) when `views.errors` refuses it or when a value it shows is not a field
of its bound read's 200 response (`view_fields.unbound_values`, the check the built-in views are
held to, run here from the packaged schemas). A new view is version 1; a save of a stored one
carries the version it read, else 409, and writes the next. Each save appends one
console_view_version row and writes its AuditLog entry and ledger Event, in one transaction.
"""

from __future__ import annotations

from datetime import UTC
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from sortyard.api import store
from sortyard.api.handlers import Reply, Request, handles, object_body, workspace_wide
from sortyard.api.store import ApiError, Doc, conflict, not_found, unprocessable
from sortyard.console import view_fields, views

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


def _refusals(spec: Any) -> list[str]:
    """Every reason the spec may not be stored, all at once: the rules `views.errors` holds and
    every shown value that is not a field of its bound read's response (`unbound_values` checks
    whatever of a refused spec is well-formed enough to check, and skips the rest, which
    `views.errors` names)."""
    unbound = view_fields.unbound_values(spec)
    return [*views.errors(spec), *(f"value not a field of its bound read: {p}" for p in unbound)]


def _refused(reasons: list[str]) -> ApiError:
    return ApiError(
        422,
        "Unprocessable Content",
        "the view is refused: " + "; ".join(reasons),
        "view_invalid",
        {"reasons": reasons},
    )


@handles("saveView")
def save_view(req: Request) -> Reply:
    workspace_wide(req.principal, "a console view")
    view_id = req.params["view_id"]
    if views.VIEW_ID.fullmatch(view_id) is None:
        raise unprocessable(f"{view_id!r} is not a view id", "view_id")
    body = object_body(req)
    unknown = set(body) - {"title", "spec", "version"}
    if unknown:
        raise unprocessable(f"unknown properties: {sorted(unknown)}")
    missing = {"title", "spec"} - set(body)
    if missing:
        raise unprocessable(f"required properties missing: {sorted(missing)}")
    title, spec, read = body["title"], body["spec"], body.get("version")
    if not isinstance(title, str) or not title:
        raise unprocessable("title must be a non-empty string")
    if "version" in body and (isinstance(read, bool) or not isinstance(read, int) or read < 1):
        raise unprocessable("version must be an integer of at least 1")
    reasons = _refusals(spec)
    if reasons:
        raise _refused(reasons)
    # One writer per view at a time, a first write too (there is no row to lock yet).
    req.conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s))",
        (f"console_view:{req.workspace_id}:{view_id}",),
    )
    with req.conn.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(_VIEWS + " AND id = %s", (req.workspace_id, view_id)).fetchone()
        if row is None:
            if read is not None:
                raise conflict(
                    f"view {view_id!r} has no stored version {read}: omit version for a new view",
                    "view_version",
                )
            version = 1
            saved = cursor.execute(
                "INSERT INTO sortyard.console_view"
                " (workspace_id, id, title, route, spec, version, created_by)"
                " VALUES (%s, %s, %s, %s, %s, 1, %s)"
                " RETURNING id, title, route, spec, version, created_by, updated_at",
                (req.workspace_id, view_id, title, spec["route"], Jsonb(spec), Jsonb(req.actor)),
            ).fetchone()
        else:
            if read != row["version"]:
                raise conflict(
                    f"view {view_id!r} is at version {row['version']}, not {read}:"
                    " read it again and save with its version",
                    "view_version",
                )
            version = row["version"] + 1
            saved = cursor.execute(
                "UPDATE sortyard.console_view SET title = %s, route = %s, spec = %s,"
                " version = %s, updated_at = clock_timestamp()"
                " WHERE workspace_id = %s AND id = %s"
                " RETURNING id, title, route, spec, version, created_by, updated_at",
                (title, spec["route"], Jsonb(spec), version, req.workspace_id, view_id),
            ).fetchone()
        cursor.execute(
            "INSERT INTO sortyard.console_view_version"
            " (workspace_id, view_id, version, title, route, spec, written_by)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (
                req.workspace_id,
                view_id,
                version,
                title,
                spec["route"],
                Jsonb(spec),
                Jsonb(req.actor),
            ),
        )
    assert saved is not None
    out = _stored(saved)
    forked = row is None and view_id in views.builtin_views()
    facts: Doc = {"version": version}
    if forked:
        out["forked_from"] = view_id
        facts["forked_from"] = view_id
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        "console_view",
        view_id,
        action="create" if row is None else "update",
        transition="save",
        before=None if row is None else {"title": row["title"], "version": row["version"]},
        after={"title": title, "version": version},
        facts=facts,
    )
    return Reply(201 if row is None else 200, out)
