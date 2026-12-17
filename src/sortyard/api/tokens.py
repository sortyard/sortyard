"""Access management through the API: role bindings and their tokens (I98; sy-api-tokens-v2).

- **listRoleBindings** (`/role-bindings`): the workspace's bindings, ordered by id, to any
  person role. A project-scoped caller sees only the bindings scoped to its own project.
- **listRoleBindingTokens** (`/role-bindings/{role_binding_id}/tokens`): an admin's. The
  binding's live tokens (neither revoked nor expired): id, kind, role, issued, expires,
  break-glass and on whose behalf. Never the token or its SHA-256: tokens are stored only as
  the hash (``sortyard.api_token``), and the hash is never selected here.
- **revokeToken** (`/role-bindings/{role_binding_id}/tokens/{token_id}`): an admin's. Sets
  ``revoked_at`` in one compare-and-set (`auth.authenticate` refuses it from the next request
  on), writes an AuditLog entry and a ledger Event in the same transaction, and touches no other
  token. A token unknown to the binding answers 404 and one already revoked 409
  (``already_revoked``); neither changes anything.

A project-scoped admin reaches only its own project's tokens: every token of a binding scoped
to its project, and on a workspace-wide binding the tokens confined to its project (as
issuance lets it issue them, `auth.issue_service_account_token`). Anything else is 403.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sortyard.api import permissions, store
from sortyard.api.handlers import Reply, Request, handles, in_project_scope, listing
from sortyard.api.store import Doc, conflict, forbidden, not_found

#: The columns a token is listed by: never ``token_sha256``.
_COLUMNS = (
    "id, role, issued_at, expires_at, revoked_at, break_glass, on_behalf_of, project_id,"
    " stage_run_id"
)


def _ts(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _token(row: Any) -> Doc:
    (token_id, role, issued_at, expires_at, revoked_at, break_glass, behalf, project_id,
     stage_run_id) = row  # fmt: skip
    return {
        "id": token_id,
        "kind": "service-account" if role in permissions.AGENT_ROLES else "operator",
        "role": role,
        "issued_at": _ts(issued_at),
        "expires_at": _ts(expires_at),
        "revoked_at": _ts(revoked_at),
        "break_glass": bool(break_glass),
        "on_behalf_of": dict(behalf) if behalf else None,
        "project_id": project_id,
        "stage_run_id": stage_run_id,
    }


def _project_of(binding: Doc) -> str | None:
    scope = binding.get("scope") or {}
    return scope.get("ref") if scope.get("kind") == "project" else None


def _binding(req: Request) -> tuple[Doc, str | None]:
    """The path's binding in this workspace (404 otherwise), and the project a project-scoped
    caller is confined to on it: None when the caller reaches all of its tokens."""
    rbid = req.params["role_binding_id"]
    binding = store.get(req.conn, "role_binding", req.workspace_id, rbid)
    if binding is None:
        raise not_found("role binding", rbid)
    own = req.principal.project_id
    if own is None:
        return binding, None
    bound = _project_of(binding)
    if bound is not None:
        in_project_scope(req.principal, bound)
        return binding, None
    return binding, own


@handles("listRoleBindings")
def list_role_bindings(req: Request) -> Reply:
    own = req.principal.project_id
    extra = None
    if own is not None:
        extra = (
            "doc -> 'scope' ->> 'kind' = 'project' AND doc -> 'scope' ->> 'ref' = %s",
            [own],
        )
    return listing(req, "role_binding", {}, extra=extra)


@handles("listRoleBindingTokens")
def list_role_binding_tokens(req: Request) -> Reply:
    binding, confined = _binding(req)
    rows = req.conn.execute(
        f"SELECT {_COLUMNS} FROM sortyard.api_token"
        " WHERE workspace_id = %s AND role_binding_id = %s"
        "   AND revoked_at IS NULL AND expires_at > now()"
        "   AND (%s::text IS NULL OR project_id = %s)"
        " ORDER BY issued_at, id",
        [req.workspace_id, binding["id"], confined, confined],
    ).fetchall()
    return Reply(200, {"items": [_token(r) for r in rows]})


@handles("revokeToken")
def revoke_token(req: Request) -> Reply:
    binding, confined = _binding(req)
    token_id = req.params["token_id"]
    row = req.conn.execute(
        f"SELECT {_COLUMNS} FROM sortyard.api_token"
        " WHERE id = %s AND workspace_id = %s AND role_binding_id = %s FOR UPDATE",
        [token_id, req.workspace_id, binding["id"]],
    ).fetchone()
    if row is None:
        raise not_found("token", token_id)
    before = _token(row)
    if confined is not None and before["project_id"] != confined:
        raise forbidden(f"this token is confined to project {confined!r}", "project_scope")
    if before["revoked_at"] is not None:
        raise conflict(
            f"token {token_id!r} was already revoked at {before['revoked_at']}; nothing changed",
            "already_revoked",
        )
    revoked = req.conn.execute(
        f"UPDATE sortyard.api_token SET revoked_at = now() WHERE id = %s RETURNING {_COLUMNS}",
        [token_id],
    ).fetchone()
    after = _token(revoked)
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        "api_token",
        token_id,
        action="update",
        transition="revoke",
        before=before,
        after=after,
        facts={"role_binding_id": binding["id"]},
        refs=[f"role_binding:{binding['id']}"],
    )
    return Reply(200, after)
