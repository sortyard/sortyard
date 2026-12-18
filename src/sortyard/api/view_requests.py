"""Requests for a console view (owner intent I96; sy-api-view-requests-v2): `createViewRequest`,
`listViewRequests` and `getViewRequest`, and `record_answer`, the store call the kernel's view
agent uses to answer one.

A person (admin or operator, as `saveView`) files a request in words (`prompt`), for a new view
or for a change to an existing one (`base_view_id`: a stored or a built-in view's id, else 422).
It reads back `pending`, attributed to the actor that filed it (`requested_by`). Every member
role reads the workspace's requests, newest first. A request is workspace-wide: its prompt, draft
and reasons are free text that may quote any project's items, so a project-confined token neither
files nor reads one (403 `project_scope`).

Postgres stores no NUL in text or JSONB, and no text that is not UTF-8 (a lone surrogate, which
JSON's `\\ud800` escape decodes to), so nothing written here holds either: a prompt with one is
422, a draft with one is refused with that reason, and a reason that quotes one (an unbound key,
say) is stored with it escaped (a NUL as `\\u0000`, a surrogate as `\\ud800`).

`record_answer` takes a pending request's draft spec through the check `saveView` applies
(`sortyard.api.views._refusals`): one that passes leaves the request `answered` with that spec;
one that fails leaves it `failed` with every reason. Neither writes a stored view
(`sortyard.console_view`): an answer becomes a view only when a person saves it.

Filing and each answer write one AuditLog entry and one ledger Event, in their transaction.
Requests are not edited or deleted.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from sortyard.api import store
from sortyard.api.handlers import (
    Reply,
    Request,
    closed,
    handles,
    object_body,
    workspace_wide,
)
from sortyard.api.store import Conn, Doc, conflict, not_found, unprocessable
from sortyard.api.views import _refusals
from sortyard.console import views

KIND = "console_view_request"
#: The actor `record_answer` records when its caller names none: the kernel's view agent.
KERNEL: Doc = {"kind": "system", "id": "view-agent"}
_COLUMNS = (
    "id, prompt, base_view_id, state, answer_spec, reasons, requested_by, created_at, answered_at"
)
_REQUESTS = f"SELECT {_COLUMNS} FROM sortyard.console_view_request WHERE workspace_id = %s"


def _time(at: datetime | None) -> str | None:
    return None if at is None else at.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _doc(row: dict[str, Any]) -> Doc:
    return {
        "id": row["id"],
        "prompt": row["prompt"],
        "base_view_id": row["base_view_id"],
        "state": row["state"],
        "answer_spec": row["answer_spec"],
        "reasons": row["reasons"],
        "requested_by": row["requested_by"],
        "created_at": _time(row["created_at"]),
        "answered_at": _time(row["answered_at"]),
    }


def _view_exists(conn: Conn, workspace_id: str, view_id: str) -> bool:
    if view_id in views.builtin_views():
        return True
    row = conn.execute(
        "SELECT 1 FROM sortyard.console_view WHERE workspace_id = %s AND id = %s",
        (workspace_id, view_id),
    ).fetchone()
    return row is not None


def _unstorable_char(text: str) -> str | None:
    """The first character of `text` Postgres cannot store, named with its code point: a NUL,
    or a lone surrogate (not UTF-8). None when every character is storable."""
    for ch in text:
        if ch == "\x00":
            return "a NUL character (U+0000)"
        if "\ud800" <= ch <= "\udfff":
            return f"a lone surrogate (U+{ord(ch):04X})"
    return None


def _unstorable(value: Any) -> str | None:
    """The first unstorable character anywhere in `value` (its strings, keys and values), named;
    None when there is none. Every check of what is written here goes through it."""
    if isinstance(value, str):
        return _unstorable_char(value)
    items: list[Any] = []
    if isinstance(value, dict):
        items = [x for kv in value.items() for x in kv]
    elif isinstance(value, list):
        items = value
    for item in items:
        found = _unstorable(item)
        if found is not None:
            return found
    return None


def _storable(reason: str) -> str:
    escaped = reason.replace("\x00", "\\u0000")
    return escaped.encode("utf-8", "backslashreplace").decode("utf-8")


@handles("createViewRequest")
def create_view_request(req: Request) -> Reply:
    workspace_wide(req.principal, "a view request")
    body = object_body(req)
    closed(body, {"prompt", "base_view_id"}, ("prompt",))
    prompt, base = body["prompt"], body.get("base_view_id")
    if not isinstance(prompt, str) or not prompt.strip():
        raise unprocessable("prompt must be a non-empty string", "prompt")
    found = _unstorable(prompt)
    if found is not None:
        raise unprocessable(
            f"prompt holds unsupported text, {found}, which cannot be stored", "prompt"
        )
    if base is not None:
        if not isinstance(base, str) or views.VIEW_ID.fullmatch(base) is None:
            raise unprocessable(f"{base!r} is not a view id", "base_view_id")
        if not _view_exists(req.conn, req.workspace_id, base):
            raise unprocessable(f"no view {base!r} in this workspace", "base_view_id")
    request_id = f"vr-{uuid.uuid4().hex}"
    with req.conn.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            "INSERT INTO sortyard.console_view_request"
            " (workspace_id, id, prompt, base_view_id, state, requested_by)"
            " VALUES (%s, %s, %s, %s, 'pending', %s)"
            f" RETURNING {_COLUMNS}",
            (req.workspace_id, request_id, prompt, base, Jsonb(req.actor)),
        ).fetchone()
    assert row is not None
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        KIND,
        request_id,
        action="create",
        transition="file",
        before=None,
        after={"state": "pending", "base_view_id": base},
    )
    return Reply(201, _doc(row))


@handles("listViewRequests")
def list_view_requests(req: Request) -> Reply:
    workspace_wide(req.principal, "view requests")
    with req.conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(_REQUESTS + " ORDER BY seq DESC", (req.workspace_id,)).fetchall()
    return Reply(200, {"items": [_doc(r) for r in rows]})


@handles("getViewRequest")
def get_view_request(req: Request) -> Reply:
    workspace_wide(req.principal, "a view request")
    request_id = req.params["request_id"]
    with req.conn.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(_REQUESTS + " AND id = %s", (req.workspace_id, request_id)).fetchone()
    if row is None:
        raise not_found("view request", request_id)
    return Reply(200, _doc(row))


def record_answer(
    conn: Conn, workspace_id: str, request_id: str, spec: Any, *, actor: Doc | None = None
) -> Doc:
    """Answer a pending view request with a draft `spec`, in the caller's transaction: it is
    checked as `saveView` checks a spec; the request is left `answered` with the spec when it
    passes and `failed` with every reason when it does not. No stored view is created or
    changed. Returns the request as the API reads it. An unknown request raises 404; one that
    is no longer pending raises 409 (an answer is recorded once)."""
    reasons = [_storable(r) for r in _refusals(spec)]
    found = _unstorable(spec)
    if found is not None:
        reasons.append(f"a string holds unsupported text, {found}, which cannot be stored")
    return _settle(conn, workspace_id, request_id, spec, reasons, actor)


def record_failure(
    conn: Conn,
    workspace_id: str,
    request_id: str,
    reasons: list[str],
    *,
    actor: Doc | None = None,
) -> Doc:
    """Leave a pending view request `failed` with `reasons` (at least one), in the caller's
    transaction: what the kernel's view agent records when no answer came (its Job failed or
    passed its deadline, or no view agent is configured). 404 and 409 as `record_answer`."""
    kept = [_storable(r) for r in reasons] or ["the view agent gave no answer"]
    return _settle(conn, workspace_id, request_id, None, kept, actor)


def _settle(
    conn: Conn,
    workspace_id: str,
    request_id: str,
    spec: Any,
    reasons: list[str],
    actor: Doc | None,
) -> Doc:
    who = KERNEL if actor is None else actor
    with conn.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            _REQUESTS + " AND id = %s FOR UPDATE", (workspace_id, request_id)
        ).fetchone()
        if row is None:
            raise not_found("view request", request_id)
        if row["state"] != "pending":
            raise conflict(
                f"view request {request_id!r} is already {row['state']}", "view_request_state"
            )
        state = "failed" if reasons else "answered"
        saved = cursor.execute(
            "UPDATE sortyard.console_view_request SET state = %s, answer_spec = %s,"
            " reasons = %s, answered_at = clock_timestamp()"
            " WHERE workspace_id = %s AND id = %s"
            f" RETURNING {_COLUMNS}",
            (
                state,
                None if reasons else Jsonb(spec),
                Jsonb(reasons) if reasons else None,
                workspace_id,
                request_id,
            ),
        ).fetchone()
    assert saved is not None
    store.record(
        conn,
        workspace_id,
        who,
        KIND,
        request_id,
        action="update",
        transition="answer",
        before={"state": "pending"},
        after={"state": state},
        facts={"reasons": len(reasons)},
    )
    return _doc(saved)
