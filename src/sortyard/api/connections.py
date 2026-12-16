"""Connections (ROADMAP-2026-12-11 'Connectors', SORTYARD-335): the first slice of the connector
registry, `listConnections`, `putConnection` and `deleteConnection`.

A connection is a record of the workspace (`sortyard.connection`, migration 0047): which
installed adapter it uses (`connector`), its direction, who owns it, its scope (the workspace, or
one project), the adapter's own non-secret settings and the names of the secrets it reads.
Nothing reads the records yet: the notification dispatcher of SY-DEC-042 still enables its
channels from its configuration.

- direction is ``in``, ``out`` or ``tool`` as the roadmap names them; only ``out`` is accepted.
  ``in`` and ``tool`` are refused (422, the reason named): there is no connector group for
  inbound events or job tools yet.
- connector names an installed adapter of the out direction: an entry point of SY-DEC-042's
  group `sortyard.notify_channels`, looked up as `sortyard.auth.discovery` looks up auth
  providers. An unknown name is 422, naming it and the installed names.
- owner is the actor of the principal that created it (SY-DEC-028), kept on later writes.
- settings is a flat object of string values. A key naming a credential (BOT_TOKEN, whatever
  its value, empty included) or any key or value `sortyard.redaction.masked` would change (a
  credential-shaped string) is refused 422, so no part of a credential's value is stored,
  answered or audited.
- secrets is a list of secret names (SY-DEC-042: "its secrets by reference to the credential
  store"): names only. Resolving them is later work.

Every string a caller names that is stored or answered (the connection id, connector, project
id, settings keys and values, secret names, property names) passes one gate, `_plain`: a string
`sortyard.redaction.masked` would change is refused 422 without echoing it, so a credential
pasted into any of them is neither stored, audited nor reflected in a refusal.

A workspace-scoped connection is written only by a workspace-wide admin; a project-confined admin
writes only its own project's, and a project-confined reader lists only its project's. A new
connection is revision 1; a write of a stored one carries the revision it read, else 409, and
writes the next. Each write is one AuditLog entry and one ledger Event, in its transaction.
"""

from __future__ import annotations

import re
from datetime import UTC
from importlib import metadata
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from sortyard import redaction
from sortyard.api import store
from sortyard.api.handlers import Reply, Request, handles, object_body, workspace_wide
from sortyard.api.store import Doc, conflict, forbidden, not_found, unprocessable

#: SY-DEC-042's entry point group of notification channel adapters: the out direction.
OUT_GROUP = "sortyard.notify_channels"
DIRECTIONS = ("in", "out", "tool")
#: Why a direction is not accepted yet.
NOT_YET = {
    "in": "there is no connector group for inbound events yet",
    "tool": "there is no connector group for job tools yet",
}
CONNECTION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
SECRET_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
FIELDS = {
    "direction",
    "connector",
    "scope",
    "project_id",
    "settings",
    "secrets",
    "enabled",
    "revision",
}

_COLUMNS = (
    "id, direction, connector, owner, scope, project_id, settings, secrets, enabled,"
    " revision, updated_by, updated_at"
)
_CONNECTIONS = f"SELECT {_COLUMNS} FROM sortyard.connection WHERE workspace_id = %s"


def installed(direction: str = "out") -> list[str]:
    """The names of the installed adapters of `direction` (only out has a group)."""
    if direction != "out":
        return []
    return sorted({point.name for point in metadata.entry_points(group=OUT_GROUP)})


def _doc(row: dict[str, Any]) -> Doc:
    return {
        "id": row["id"],
        "direction": row["direction"],
        "connector": row["connector"],
        "owner": row["owner"],
        "scope": row["scope"],
        "project_id": row["project_id"],
        "settings": row["settings"],
        "secrets": row["secrets"],
        "enabled": row["enabled"],
        "revision": row["revision"],
        "updated_by": row["updated_by"],
        "updated_at": row["updated_at"].astimezone(UTC).isoformat().replace("+00:00", "Z"),
    }


def _summary(doc: Doc) -> Doc:
    """What the audit log and the ledger keep of a connection: everything but its timestamps.
    Its settings passed the credential check, so they hold no credential value."""
    return {
        k: doc[k]
        for k in (
            "direction",
            "connector",
            "scope",
            "project_id",
            "settings",
            "secrets",
            "enabled",
            "revision",
        )
    }


def _reach(req: Request, scope: str, project_id: str | None, what: str) -> None:
    """A workspace-scoped connection is a workspace-wide admin's; a project-confined admin
    reaches its own project's only."""
    if scope == "workspace":
        workspace_wide(req.principal, what)
    elif req.principal.project_id is not None and project_id != req.principal.project_id:
        raise forbidden(
            f"this token is confined to project {req.principal.project_id!r}:"
            f" {what} of project {project_id!r} is beyond it",
            "project_scope",
        )


@handles("listConnections")
def list_connections(req: Request) -> Reply:
    sql, args = _CONNECTIONS, [req.workspace_id]
    if req.principal.project_id is not None:
        sql += " AND scope = 'project' AND project_id = %s"
        args.append(req.principal.project_id)
    with req.conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(sql + " ORDER BY id", args).fetchall()
    return Reply(200, {"items": [_doc(r) for r in rows]})


def _is_plain(text: str) -> bool:
    """Whether `text` holds nothing credential-shaped: the redactor leaves it as it is."""
    return bool(redaction.masked(text) == text)


def _plain(value: Any, what: str, reason_code: str) -> None:
    """Refuse a credential-shaped string the caller names, without echoing any part of it."""
    if isinstance(value, str) and not _is_plain(value):
        raise unprocessable(
            f"{what} is shaped like a credential: a connection stores no credential value",
            reason_code,
        )


def _names_credential(key: str) -> bool:
    """Whether a settings key names a credential (BOT_TOKEN), whatever value it holds: the
    redactor masks a non-empty, unmasked value under it."""
    return bool(redaction.masked({key: "x"}) != {key: "x"})


def _settings(value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or not all(
        isinstance(k, str) and k and isinstance(v, str) for k, v in value.items()
    ):
        raise unprocessable("settings must be a flat object of string values", "settings")
    # A key naming a credential, whatever its value (empty, or already the mask), and any
    # credential-shaped key or value. A refusal names a key only when the key is itself plain,
    # and never any part of a value.
    shaped = [
        k for k, v in value.items() if _names_credential(k) or not _is_plain(k) or not _is_plain(v)
    ]
    if shaped:
        named = sorted(repr(k) for k in shaped if _is_plain(k))
        hidden = len(shaped) - len(named)
        under = named + ([f"{hidden} key(s) shaped like a credential"] if hidden else [])
        raise unprocessable(
            "settings hold a credential-named key or a credential-shaped key or value under "
            + ", ".join(under)
            + ": a connection stores no credential value; name the secret in secrets instead",
            "settings_credential",
        )
    return value


def _secrets(value: Any) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(n, str) and SECRET_NAME.fullmatch(n) for n in value
    ):
        raise unprocessable(
            "secrets must be a list of secret names (letters, digits, '.', '_', '-')", "secrets"
        )
    for name in value:
        _plain(name, "a secret name", "secrets_credential")
    if len(set(value)) != len(value):
        raise unprocessable("secrets names a secret more than once", "secrets")
    return value


def _connection_id(req: Request) -> str:
    connection_id = req.params["connection_id"]
    _plain(connection_id, "the connection id", "connection_id")
    if CONNECTION_ID.fullmatch(connection_id) is None:
        raise unprocessable(f"{connection_id!r} is not a connection id", "connection_id")
    return connection_id


def _project_exists(req: Request, project_id: str) -> None:
    """A project-scoped connection names a project of this workspace."""
    row = req.conn.execute(
        "SELECT 1 FROM sortyard.project WHERE workspace_id = %s AND id = %s",
        (req.workspace_id, project_id),
    ).fetchone()
    if row is None:
        raise unprocessable(
            f"no project {project_id!r} in this workspace: a project-scoped connection names"
            " a project of its workspace",
            "project_id",
        )


@handles("putConnection")
def put_connection(req: Request) -> Reply:
    connection_id = _connection_id(req)
    body = object_body(req)
    unknown = set(body) - FIELDS
    if unknown:
        named = sorted(k for k in unknown if _is_plain(k))
        hidden = len(unknown) - len(named)
        raise unprocessable(
            f"unknown properties: {named}"
            + (f" and {hidden} shaped like a credential" if hidden else "")
        )
    missing = {"direction", "connector", "scope"} - set(body)
    if missing:
        raise unprocessable(f"required properties missing: {sorted(missing)}")
    scope, project_id = body["scope"], body.get("project_id")
    if scope not in ("workspace", "project"):
        raise unprocessable("scope must be workspace or project", "scope")
    if scope == "workspace" and project_id is not None:
        raise unprocessable("a workspace-scoped connection names no project_id", "project_id")
    if scope == "project" and not store.is_id(project_id):
        raise unprocessable("a project-scoped connection names its project_id", "project_id")
    _plain(project_id, "project_id", "project_id")
    _reach(req, scope, project_id, "a connection")
    if scope == "project":
        _project_exists(req, str(project_id))
    direction, connector = body["direction"], body["connector"]
    if direction not in DIRECTIONS:
        raise unprocessable(f"direction must be one of {', '.join(DIRECTIONS)}", "direction")
    if direction in NOT_YET:
        raise unprocessable(
            f"direction {direction!r} is not accepted: {NOT_YET[direction]}", "direction"
        )
    if not isinstance(connector, str) or not connector:
        raise unprocessable("connector must be the name of an installed adapter", "connector")
    _plain(connector, "connector", "connector")
    names = installed(direction)
    if connector not in names:
        raise _unknown_connector(
            f"connector {connector!r} is not an installed adapter of direction {direction!r}"
            f" (entry point group {OUT_GROUP}); installed: {', '.join(names) or 'none'}",
            {"connector": connector, "installed": names},
        )
    settings = _settings(body.get("settings", {}))
    secrets = _secrets(body.get("secrets", []))
    enabled = body.get("enabled", True)
    if not isinstance(enabled, bool):
        raise unprocessable("enabled must be true or false", "enabled")
    read = body.get("revision")
    if "revision" in body and (isinstance(read, bool) or not isinstance(read, int) or read < 1):
        raise unprocessable("revision must be an integer of at least 1", "revision")
    # One writer per connection at a time, a first write too (there is no row to lock yet).
    req.conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s))",
        (f"connection:{req.workspace_id}:{connection_id}",),
    )
    values = (direction, connector, scope, project_id, Jsonb(settings), Jsonb(secrets), enabled)
    with req.conn.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            _CONNECTIONS + " AND id = %s FOR UPDATE", (req.workspace_id, connection_id)
        ).fetchone()
        if row is None:
            if read is not None:
                raise conflict(
                    f"connection {connection_id!r} has no stored revision {read}:"
                    " omit revision for a new connection",
                    "connection_revision",
                )
            saved = cursor.execute(
                "INSERT INTO sortyard.connection (workspace_id, id, direction, connector, scope,"
                " project_id, settings, secrets, enabled, owner, revision, updated_by)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 1, %s)"
                f" RETURNING {_COLUMNS}",
                (req.workspace_id, connection_id, *values, Jsonb(req.actor), Jsonb(req.actor)),
            ).fetchone()
        else:
            # The stored one is reached too: a confined admin moves no connection into its
            # project, nor its own out of it.
            _reach(req, row["scope"], row["project_id"], f"connection {connection_id!r}")
            if read != row["revision"]:
                raise conflict(
                    f"connection {connection_id!r} is at revision {row['revision']}, not {read}:"
                    " read it again and write with its revision",
                    "connection_revision",
                )
            saved = cursor.execute(
                "UPDATE sortyard.connection SET direction = %s, connector = %s, scope = %s,"
                " project_id = %s, settings = %s, secrets = %s, enabled = %s,"
                " revision = revision + 1, updated_by = %s, updated_at = clock_timestamp()"
                f" WHERE workspace_id = %s AND id = %s RETURNING {_COLUMNS}",
                (*values, Jsonb(req.actor), req.workspace_id, connection_id),
            ).fetchone()
    assert saved is not None
    out = _doc(saved)
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        "connection",
        connection_id,
        action="create" if row is None else "update",
        transition="put",
        before=None if row is None else _summary(_doc(row)),
        after=_summary(out),
        facts={"revision": out["revision"]},
    )
    return Reply(201 if row is None else 200, out)


@handles("deleteConnection")
def delete_connection(req: Request) -> Reply:
    connection_id = _connection_id(req)
    with req.conn.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            _CONNECTIONS + " AND id = %s FOR UPDATE", (req.workspace_id, connection_id)
        ).fetchone()
        if row is None:
            raise not_found("connection", connection_id)
        _reach(req, row["scope"], row["project_id"], f"connection {connection_id!r}")
        cursor.execute(
            "DELETE FROM sortyard.connection WHERE workspace_id = %s AND id = %s",
            (req.workspace_id, connection_id),
        )
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        "connection",
        connection_id,
        action="delete",
        transition="delete",
        before=_summary(_doc(row)),
        after=None,
        facts={"revision": row["revision"]},
    )
    return Reply(204)


def _unknown_connector(detail: str, extra: Doc) -> store.ApiError:
    return store.ApiError(422, "Unprocessable Content", detail, "connector_unknown", extra)
