"""Access management through the API: role bindings and their tokens (I98; sy-api-tokens-v2).

- **listRoleBindings** (`/role-bindings`): the workspace's bindings, ordered by id, to any
  person role. A project-scoped operator or viewer sees only the bindings scoped to its own
  project; a project-scoped admin also sees the workspace-wide bindings holding a live token in
  its project.
- **listRoleBindingTokens** (`/role-bindings/{role_binding_id}/tokens`): any person role, read
  only (sy-console-access-v2: Settings > Access shows an operator or viewer the lists without
  actions). The binding's live tokens (neither revoked nor expired): id, kind, role, issued,
  expires, break-glass and on whose behalf. Never the token or its SHA-256: tokens are stored
  only as the hash (``sortyard.api_token``), and the hash is never selected here.
- **revokeToken** (`/role-bindings/{role_binding_id}/tokens/{token_id}`): an admin's. Sets
  ``revoked_at`` in one compare-and-set (`auth.authenticate` refuses it from the next request
  on), writes an AuditLog entry and a ledger Event in the same transaction, and touches no other
  token. A token unknown to the binding answers 404 and one already revoked 409
  (``already_revoked``); neither changes anything.

A project-scoped admin reaches only its own project's tokens: every token of a binding scoped
to its project, and on a workspace-wide binding the tokens confined to its project (as
issuance lets it issue them, `auth.issue_service_account_token`). A project-scoped operator or
viewer reads the tokens of its own project's bindings only. A token's project is its
``project_id`` or, for a build-worker token (confined by ``stage_run_id`` only), its stage
run's task's project: the one place that is worked out is ``_PROJECT``. One rule, ``_visible``,
says which bindings a caller may know of; listRoleBindings lists by it and every binding path
resolves through it: a binding outside it, and another project's token on a visible
workspace-wide binding, answer the same 404 ``not_found`` as an id that names nothing, so a
project-scoped caller never learns that something hidden from it exists.
listRoleBindings shows such an admin the workspace-wide bindings holding a live token of its
project too, so it can start from the list.

A token row written before 0038 without its attribution (a human-role token naming no one, or
a service-account token naming someone) breaks ``operator_token_names_a_human``, which every
UPDATE checks, and sign-in refuses it (`auth.authenticate`). Such a row is not live: it is
never listed, and revoking it answers 409 (``legacy_token``) and changes nothing.

No response echoes a path identifier that matched nothing: a caller who pastes a token or its
SHA-256 where an id belongs never gets it back.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sortyard.api import permissions, store
from sortyard.api.handlers import Reply, Request, handles, listing
from sortyard.api.store import ApiError, Doc, conflict

#: The columns a token is listed by: never ``token_sha256``.
_COLUMNS = (
    "t.id, t.role, t.issued_at, t.expires_at, t.revoked_at, t.break_glass, t.on_behalf_of,"
    " t.project_id, t.stage_run_id"
)

#: The project a token row ``t`` of ``sortyard.api_token`` is confined to: its own
#: ``project_id``, or its stage run's task's project (a build-worker token stores only
#: ``stage_run_id``; `auth._stage_run_project` resolves it the same way at issuance).
_PROJECT = (
    "COALESCE(t.project_id, (SELECT tk.project_id FROM sortyard.stage_run AS sr"
    " JOIN sortyard.chain AS c ON c.workspace_id = sr.workspace_id AND c.id = sr.chain_id"
    " JOIN sortyard.task AS tk ON tk.workspace_id = c.workspace_id AND tk.id = c.task_id"
    " WHERE sr.workspace_id = t.workspace_id AND sr.id = t.stage_run_id))"
)

#: Whether row ``t`` holds ``operator_token_names_a_human`` (0038), the constraint every UPDATE
#: of it is checked against: only such a row can be revoked.
_ATTRIBUTED = (
    "(CASE WHEN t.role IN ("
    + ", ".join(f"'{r}'" for r in permissions.HUMAN_ROLES)
    + ") THEN t.on_behalf_of IS NOT NULL AND t.break_glass"
    " ELSE t.on_behalf_of IS NULL AND NOT t.break_glass END)"
)

#: A live token: neither revoked nor expired, and attributed (so revocable).
_LIVE = f"t.revoked_at IS NULL AND t.expires_at > now() AND {_ATTRIBUTED}"


def _unknown(what: str) -> ApiError:
    """404 for a path identifier that matched nothing, never echoing it: what was supplied may
    be a token or its SHA-256 pasted in place of an id."""
    return ApiError(404, "Not Found", f"no such {what} in this workspace", "not_found")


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


def _visible(principal: Any) -> tuple[str, list[Any]] | None:
    """The bindings a caller may know of, as a WHERE clause over ``sortyard.role_binding``:
    None for a workspace-wide caller (all of them). The one rule listRoleBindings lists by and
    every binding path (`_binding`) resolves through, so a binding a caller's list hides
    answers exactly as one that does not exist."""
    own = principal.project_id
    if own is None:
        return None
    if principal.role == "admin":
        return (
            "((doc -> 'scope' ->> 'kind' = 'project' AND doc -> 'scope' ->> 'ref' = %s)"
            " OR (COALESCE(doc -> 'scope' ->> 'kind', 'workspace') <> 'project'"
            "     AND EXISTS (SELECT 1 FROM sortyard.api_token AS t"
            "       WHERE t.workspace_id = sortyard.role_binding.workspace_id"
            "         AND t.role_binding_id = sortyard.role_binding.id"
            f"        AND {_LIVE} AND {_PROJECT} = %s)))",
            [own, own],
        )
    return (
        "doc -> 'scope' ->> 'kind' = 'project' AND doc -> 'scope' ->> 'ref' = %s",
        [own],
    )


def _binding(req: Request) -> tuple[Doc, str | None]:
    """The path's binding in this workspace, and the project a project-scoped caller is
    confined to on it: None when the caller reaches all of its tokens. A binding absent, or
    outside what the caller's listRoleBindings shows it (another project's; for a
    project-scoped operator or viewer any workspace-wide one; for a project-scoped admin a
    workspace-wide one holding no live token of its project), is the same 404: a caller never
    learns that a binding hidden from it exists."""
    rbid = req.params["role_binding_id"]
    where, args = _visible(req.principal) or ("TRUE", [])
    # One query, the visibility rule inside it: an absent id and a hidden binding take the same
    # path (this one lookup, no second) and get the same 404 body, so neither the answer nor
    # its timing tells a project-scoped caller that a hidden binding exists.
    row = req.conn.execute(
        f"SELECT doc FROM sortyard.role_binding WHERE workspace_id = %s AND id = %s AND ({where})",
        [req.workspace_id, rbid, *args],
    ).fetchone()
    if row is None:
        raise _unknown("role binding")
    binding = dict(row[0])
    if req.principal.project_id is None or _project_of(binding) is not None:
        return binding, None
    return binding, req.principal.project_id


@handles("listRoleBindings")
def list_role_bindings(req: Request) -> Reply:
    """Every binding for a workspace-wide caller. A project-scoped caller sees the bindings
    scoped to its project; only a project-scoped admin, who lists and revokes its project's
    tokens, also sees the workspace-wide bindings holding a live token in its project. A
    project-scoped operator or viewer learns nothing of workspace-wide bindings or their tokens."""
    extra = _visible(req.principal)
    return listing(req, "role_binding", {}, extra=extra)


@handles("listRoleBindingTokens")
def list_role_binding_tokens(req: Request) -> Reply:
    binding, confined = _binding(req)
    rows = req.conn.execute(
        f"SELECT {_COLUMNS} FROM sortyard.api_token AS t"
        " WHERE t.workspace_id = %s AND t.role_binding_id = %s"
        f"  AND {_LIVE}"
        f"  AND (%s::text IS NULL OR {_PROJECT} = %s)"
        " ORDER BY t.issued_at, t.id",
        [req.workspace_id, binding["id"], confined, confined],
    ).fetchall()
    return Reply(200, {"items": [_token(r) for r in rows]})


@handles("revokeToken")
def revoke_token(req: Request) -> Reply:
    binding, confined = _binding(req)
    token_id = req.params["token_id"]
    row = req.conn.execute(
        f"SELECT {_COLUMNS}, {_PROJECT}, {_ATTRIBUTED} FROM sortyard.api_token AS t"
        " WHERE t.id = %s AND t.workspace_id = %s AND t.role_binding_id = %s FOR UPDATE",
        [token_id, req.workspace_id, binding["id"]],
    ).fetchone()
    if row is None:
        raise _unknown("token on this role binding")
    *columns, project, attributed = row
    before = _token(columns)
    if confined is not None and project != confined:
        # Another project's token on a workspace-wide binding: as unknown as a made-up id.
        raise _unknown("token on this role binding")
    if before["revoked_at"] is not None:
        raise conflict(
            f"token {token_id!r} was already revoked at {before['revoked_at']}; nothing changed",
            "already_revoked",
        )
    if not attributed:
        raise conflict(
            f"token {token_id!r} was issued before tokens named their human (0038) and is"
            " already refused at sign-in; nothing changed",
            "legacy_token",
        )
    revoked = req.conn.execute(
        "UPDATE sortyard.api_token AS t SET revoked_at = now() WHERE t.id = %s"
        f" RETURNING {_COLUMNS}",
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
