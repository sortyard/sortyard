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

The caller is the workspace member its token names (a person's session, or an operator token
on behalf of one); a caller that is no member is refused (403 `not_a_member`) by the store.
"""

from __future__ import annotations

from sortyard import principals as p
from sortyard.api.handlers import Reply, Request, closed, handles, object_body
from sortyard.api.store import Doc, unprocessable


def _doc(m: p.Member) -> Doc:
    return {
        "workspace_id": m.workspace_id,
        "principal_id": m.principal_id,
        "role": m.role,
        "project_scope": m.project_scope,
    }


def _caller(req: Request) -> p.Member:
    """The acting member as its token names it; the store reads it again, locked, as stored."""
    actor = req.actor
    pid = str(actor.get("id", "")) if actor.get("kind") == "operator" else ""
    return p.Member(pid, req.workspace_id, "")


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
