"""The workspace's members through the API (SY-DEC-028 (2).3; sy-api-members-v2).

- **listMembers** (`/members`): every member, with its principal, workspace role and project
  scope, to any person role.
- **changeMemberRole** and **removeMember** (`/members/{principal_id}`): an admin's (a signed-in
  owner or admin). The rules are the principals store's (`sortyard.principals.change_role` and
  `remove_member`, which ask `can`): never above the changer's own role, never the last owner.
  A change it refuses answers its reason (403 `above_changer`, 409 `last_owner`) and changes
  nothing; each change writes an AuditLog entry and a ledger Event in the same transaction.
  The member's next request is served under the role as stored then (sessions read the role at
  each check), and a removed member's sessions are revoked with its membership (401).

A change's caller is a person's own signed-in session: an operator or break-glass token is
refused (403 `session_required`), whatever its actor names; a caller that is no member is
refused (403 `not_a_member`) by the store. Any person role, or an admin's break-glass token,
lists the members.
"""

from __future__ import annotations

from sortyard import principals as p
from sortyard.api.handlers import Reply, Request, closed, handles, object_body
from sortyard.api.store import Doc, forbidden, unprocessable


def _doc(m: p.Member) -> Doc:
    return {
        "workspace_id": m.workspace_id,
        "principal_id": m.principal_id,
        "role": m.role,
        "project_scope": m.project_scope,
    }


def _caller(req: Request) -> p.Member:
    """The acting member of a change: a person's own live signed-in session, nothing else.

    An operator or break-glass token is refused (403 `session_required`) whatever its actor
    field names: a break-glass token's actor is a legacy RoleBinding id, never a principal, and
    lending it the authority of a member whose id it happens to equal would also drop its
    project restriction. The store reads the member again, locked, as stored."""
    principal = req.principal
    actor = principal.actor
    session = (
        p.session_by_id(req.conn, principal.token_id)
        if principal.token_id.startswith(p.SESSION_ID_PREFIX)
        else None
    )
    if (
        actor.get("kind") != "operator"
        or principal.break_glass
        or session is None
        or session.member.workspace_id != req.workspace_id
        or session.member.principal_id != str(actor.get("id") or "")
    ):
        raise forbidden(
            "only a person's signed-in session changes or removes a member", "session_required"
        )
    return p.Member(session.member.principal_id, req.workspace_id, "")


@handles("listMembers")
def list_members(req: Request) -> Reply:
    return Reply(200, {"items": [_doc(m) for m in p.members(req.conn, req.workspace_id)]})


@handles("changeMemberRole")
def change_member_role(req: Request) -> Reply:
    body = object_body(req)
    closed(body, {"role"}, ["role"])
    role = body["role"]
    if role not in p.ROLES:
        raise unprocessable(f"role is one of {list(p.ROLES)}", "invalid")
    changed = p.change_role(req.conn, _caller(req), None, req.params["principal_id"], role)
    return Reply(200, _doc(changed))


@handles("removeMember")
def remove_member(req: Request) -> Reply:
    p.remove_member(req.conn, _caller(req), None, req.params["principal_id"])
    return Reply(204)
