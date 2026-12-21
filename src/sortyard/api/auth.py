"""Bearer tokens: who is calling, with which role, confined to what (design §7, §3.9).

A token belongs to one RoleBinding of one workspace and is stored only as its SHA-256
(``sortyard.api_token``, migration 0002). Two kinds:

- **Service-account tokens** — issued by an admin through ``issueServiceAccountToken`` for an
  ``agent-service-account`` binding, carrying one §7 agent role: ``conductor``,
  ``build-worker`` (confined to one stage run), ``sensor`` (confined to one project) or
  ``grooming-agent`` (optionally confined to one project). Issuance refuses any token whose
  permissions — together with every live token the same service account already holds —
  would include both task creation and claiming: the queue-poisoning vector (§7). Issuance
  holds a transaction lock on the service account itself (not just the binding), so two
  overlapping issuances through different bindings of one account cannot both pass the check.
  A project-scoped admin issues only tokens confined to its own project.
- **Sessions** — a person signed in through the auth adapter (``sortyard.api.signin``) holds a
  ``sys_`` session token (a cookie in the console): `authenticate_session` reads the member as
  stored now and maps its workspace role to a §7 role (`SESSION_ROLES`).
- **Operator tokens** — the break-glass operator credential
  (``sortyard-api --issue-operator-token <role-binding> --on-behalf-of <name>``, or an admin's
  ``issueOperatorToken`` under the same rules, its value in the issue response only): always flagged
  ``break_glass`` and naming the accountable human it is issued for. Since the session cutover
  (SY-DEC-028 build entry 8) a person reaches the API through a session or such a token only: a
  human-role token that is not break-glass or names no one (an ordinary operator token from
  before build entry 6) is refused. The role is always the binding's
  current role (admin, operator, viewer or filer); changing or deleting the binding takes
  effect on the next request. No token is issued for a disabled operator, and an operator's
  token is refused while the operator is disabled. A ``filer`` token (it files backlog entries
  and reads) renews itself (``renewSession``): a fresh token of the same binding; the
  presented one is not revoked and stays valid until its own expiry (SY-DEC-035).

A binding whose scope is a project names that project (``scope.ref``; the RoleBinding schema
refuses one without it at creation). One stored without it, from before that rule or written
directly, is never read as workspace-wide: no token is issued for it and every token of it is
refused (SY-V3-API-SCOPE-AND-DISABLED).
"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from psycopg.types.json import Jsonb

from sortyard import principals
from sortyard.api import permissions, store
from sortyard.api.store import ApiError, Conn, Doc

DEFAULT_TTL_SECONDS = 24 * 3600
#: What --issue-operator-token gives when --ttl is not passed; a renewal gets the same.
OPERATOR_TTL_SECONDS = 12 * 3600
TOKEN_PREFIX = "sy_"


@dataclass(frozen=True)
class Principal:
    """The authenticated caller."""

    actor: Doc  # {"kind": "operator" | "agent", "id": ...}
    role: str
    workspace_id: str
    project_id: str | None = None
    stage_run_id: str | None = None
    token_id: str = ""
    expires_at: datetime | None = None
    #: An operator token is a bootstrap/break-glass credential (SY-DEC-028 (1).6, (4).3): it is
    #: flagged ``break_glass`` and names the accountable human it acts for (``on_behalf_of``).
    #: Both are absent on a service-account token and a signed-in session.
    break_glass: bool = False
    on_behalf_of: Doc | None = None

    @property
    def is_agent(self) -> bool:
        return self.role in permissions.AGENT_ROLES


@dataclass(frozen=True)
class Issued:
    token: str
    token_id: str
    role: str
    expires_at: datetime
    project_id: str | None = None
    stage_run_id: str | None = None

    def body(self) -> Doc:
        """The ServiceAccountToken response (components/schemas/ServiceAccountToken)."""
        out: Doc = {
            "token": self.token,
            "agent_role": self.role,
            "expires_at": self.expires_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        }
        if self.project_id:
            out["project_id"] = self.project_id
        if self.stage_run_id:
            out["stage_run_id"] = self.stage_run_id
        return out


class IssuanceRefused(ApiError):
    def __init__(self, detail: str) -> None:
        super().__init__(422, "Unprocessable Content", detail, "create_and_claim")


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def check_combination(new: Iterable[str], held: Iterable[str]) -> None:
    """Refuse a token whose capabilities, with those the account already holds, include both
    task.create and task.claim (§7: the queue-poisoning combination)."""
    combined = set(new) | set(held)
    if combined >= permissions.CREATE_AND_CLAIM:
        raise IssuanceRefused(
            "refused at issuance: this token would let one account both create tasks and "
            "claim them (the queue-poisoning combination, design §7)"
        )


def _store_token(
    conn: Conn,
    binding: Doc,
    role: str,
    ttl_seconds: int,
    *,
    project_id: str | None = None,
    stage_run_id: str | None = None,
    issued_by: Doc | None = None,
    on_behalf_of: Doc | None = None,
    break_glass: bool = False,
) -> Issued:
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    token_id = store.new_id("tok")
    expires_at = datetime.now(UTC) + timedelta(seconds=ttl_seconds)
    conn.execute(
        "INSERT INTO sortyard.api_token (id, token_sha256, workspace_id, role_binding_id,"
        " principal, role, capabilities, project_id, stage_run_id, issued_by, expires_at,"
        " on_behalf_of, break_glass)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        [
            token_id,
            hash_token(token),
            binding["workspace_id"],
            binding["id"],
            Jsonb(binding["principal"]),
            role,
            sorted(permissions.capabilities(role)),
            project_id,
            stage_run_id,
            Jsonb(issued_by) if issued_by else None,
            expires_at,
            Jsonb(on_behalf_of) if on_behalf_of else None,
            break_glass,
        ],
    )
    return Issued(token, token_id, role, expires_at, project_id, stage_run_id)


def _binding(
    conn: Conn, role_binding_id: str, workspace_id: str | None = None, *, lock: bool = False
) -> Doc | None:
    if workspace_id is None:
        row = conn.execute(
            "SELECT doc FROM sortyard.role_binding WHERE id = %s", [role_binding_id]
        ).fetchone()
        return None if row is None else dict(row[0])
    return store.get(conn, "role_binding", workspace_id, role_binding_id, lock=lock)


def unnamed_project(binding: Doc) -> bool:
    """A project scope that names no project: confined to nothing known, never workspace-wide."""
    scope = binding.get("scope") or {}
    return scope.get("kind") == "project" and not scope.get("ref")


def operator_disabled(conn: Conn, workspace_id: str, principal: Doc) -> bool:
    operator = store.get(conn, "operator", workspace_id, str(principal.get("id", "")))
    return operator is not None and operator.get("state") != "active"


def admission_binding_problem(
    conn: Conn, workspace_id: str, role_binding_id: str, project_id: str
) -> str | None:
    """Why an operator token of this binding could not admit a backlog entry of `project_id`
    (admitBacklogEntry: admin or operator, in the project's scope), or None when it could. Reads
    only: the checks `issue_operator_token` and the route make, without issuing a token."""
    binding = _binding(conn, role_binding_id, workspace_id)
    if binding is None:
        return f"{role_binding_id}: no such role binding in the workspace"
    role = binding.get("role")
    if role not in ("admin", "operator"):
        return f"{role_binding_id}: role {role!r} cannot admit (admin or operator)"
    if unnamed_project(binding):
        return f"{role_binding_id}: scoped to a project but names none"
    scope = binding.get("scope") or {}
    if scope.get("kind") == "project" and scope.get("ref") != project_id:
        return f"{role_binding_id}: scoped to project {scope.get('ref')!r}, not {project_id!r}"
    if operator_disabled(conn, workspace_id, binding.get("principal") or {}):
        return f"{role_binding_id}: its operator is disabled"
    return None


def on_behalf_of_party(on_behalf_of: str) -> Doc:
    """The ``on_behalf_of`` party a ``--on-behalf-of`` names: the accountable human, by the name
    the operator passes. It is not a session principal (an operator token is not a session), so
    it is recorded as a named human the operator vouches for, keyed by that name: any non-blank
    text up to ``MAX_ON_BEHALF_OF`` characters, a full name with spaces or non-ASCII letters
    included (the shape ``common.schema.json#/$defs/on_behalf_of`` publishes for kind human).
    Every operator token (CLI or API) names its human through here."""
    name = on_behalf_of.strip()
    if not name:
        raise ValueError("on_behalf_of must name the accountable human")
    if len(name) > MAX_ON_BEHALF_OF:
        raise ValueError(f"on_behalf_of is at most {MAX_ON_BEHALF_OF} characters")
    return {"kind": "human", "id": name}


def issue_operator_token(
    conn: Conn,
    role_binding_id: str,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    *,
    on_behalf_of: str,
) -> Issued:
    """An operator credential for an admin/operator/viewer/filer RoleBinding: the bootstrap and
    break-glass credential (SY-DEC-028 (1).6, build entry 6); since the session cutover (build
    entry 8) it is, with a session, the only way a person reaches the API. Every operator token
    names the accountable human it is issued for (``on_behalf_of``, from ``--on-behalf-of``),
    required: one issued without it is refused here,
    before any row is written. The token is flagged ``break_glass``, so every AuditLog entry and
    ledger Event of an action it takes carries both (SY-DEC-028 (4).3). Service-account tokens
    (conductor, worker, sensor, grooming) are not operator tokens and carry no ``--on-behalf-of``;
    they take their attribution from the run's binding or the system principal, and are issued
    by `issue_service_account_token`."""
    if not on_behalf_of or not on_behalf_of.strip():
        raise ValueError(
            f"role binding {role_binding_id!r}: an operator token is a bootstrap or break-glass "
            "credential and is refused without --on-behalf-of naming the accountable human"
        )
    binding = _binding(conn, role_binding_id)
    if binding is None:
        raise ValueError(f"no role binding {role_binding_id!r}")
    if binding.get("role") not in permissions.HUMAN_ROLES:
        raise ValueError(
            f"role binding {role_binding_id!r} is {binding.get('role')!r}, not an operator "
            "role; service accounts get tokens from issueServiceAccountToken"
        )
    if unnamed_project(binding):
        raise ValueError(
            f"role binding {role_binding_id!r} is scoped to a project but names no project"
        )
    if operator_disabled(conn, binding["workspace_id"], binding["principal"]):
        raise ValueError(
            f"role binding {role_binding_id!r} is for operator "
            f"{binding['principal'].get('id')!r}, which is disabled"
        )
    return _store_token(
        conn,
        binding,
        binding["role"],
        ttl_seconds,
        on_behalf_of=on_behalf_of_party(on_behalf_of.strip()),
        break_glass=True,
    )


#: The longest accountable-human name an issueOperatorToken body may carry.
MAX_ON_BEHALF_OF = 200


def issue_operator_token_by_api(
    conn: Conn,
    workspace_id: str,
    role_binding_id: str,
    request: Doc,
    issued_by: Doc,
    ttl_seconds: int = OPERATOR_TTL_SECONDS,
    *,
    issuer_project_id: str | None = None,
) -> Doc:
    """issueOperatorToken: an admin issues a break-glass operator token for an operator-role
    binding of the workspace, under the rules `issue_operator_token` (the CLI's) holds: it names
    the accountable human (``on_behalf_of``), is flagged ``break_glass``, and is refused for a
    disabled operator or a project binding that names no project. Every refusal is raised
    before the token row is written. The issue is recorded (AuditLog and ledger) with the
    token's id, role, binding, accountable human and expiry, never its value.

    ``issuer_project_id`` is the project a project-scoped admin is confined to: it issues only
    for a binding confined to that project. Returns the OperatorToken response: the only place
    the token's value is ever given."""
    unknown = set(request) - {"on_behalf_of"}
    if unknown:
        raise store.unprocessable(f"unknown properties: {sorted(unknown)}")
    behalf = request.get("on_behalf_of")
    if not isinstance(behalf, str) or not behalf.strip():
        raise store.unprocessable(
            "an operator token is a break-glass credential: on_behalf_of must name the "
            "accountable human it is issued for",
            "on_behalf_of_required",
        )
    behalf = behalf.strip()
    if len(behalf) > MAX_ON_BEHALF_OF:
        raise store.unprocessable(
            f"on_behalf_of is at most {MAX_ON_BEHALF_OF} characters", "on_behalf_of_required"
        )
    if ttl_seconds <= 0:
        raise ApiError(
            500, "Internal Server Error", "token lifetime must be positive", "invalid_token_ttl"
        )

    # Locked, so a concurrent change or delete of the binding commits before this read or
    # waits for our commit (the lock order renewSession takes: binding, then operator).
    binding = _binding(conn, role_binding_id, workspace_id, lock=True)
    if binding is None:
        raise store.not_found("role binding", role_binding_id)
    if binding.get("role") not in permissions.HUMAN_ROLES:
        raise store.conflict(
            f"role binding {role_binding_id!r} is {binding.get('role')!r}, not an operator "
            "role; service accounts get tokens from issueServiceAccountToken",
            "not_an_operator_binding",
        )
    if unnamed_project(binding):
        raise store.unprocessable(
            f"role binding {role_binding_id!r} is scoped to a project but names no project",
            "out_of_binding_scope",
        )
    scope = binding.get("scope") or {}
    project_id = scope.get("ref") if scope.get("kind") == "project" else None
    if issuer_project_id is not None and project_id != issuer_project_id:
        raise store.forbidden(
            f"this admin is confined to project {issuer_project_id!r}: it issues only "
            "tokens for bindings confined to that project",
            "project_scope",
        )
    # The operator row is share-locked after the binding, so disabling the operator either
    # commits before its state is read below or waits until this issue commits.
    principal = binding.get("principal") or {}
    conn.execute(
        "SELECT 1 FROM sortyard.operator WHERE workspace_id = %s AND id = %s FOR SHARE",
        [workspace_id, str(principal.get("id", ""))],
    )
    if operator_disabled(conn, workspace_id, principal):
        raise store.unprocessable(
            f"role binding {role_binding_id!r} is for operator {principal.get('id')!r}, "
            "which is disabled",
            "operator_disabled",
        )

    party = on_behalf_of_party(behalf)
    issued = _store_token(
        conn,
        binding,
        binding["role"],
        min(OPERATOR_TTL_SECONDS, ttl_seconds),
        issued_by=issued_by,
        on_behalf_of=party,
        break_glass=True,
    )
    # What the audit records of the issue: the response without the token's value.
    summary: Doc = {
        "token_id": issued.token_id,
        "role": issued.role,
        "role_binding_id": binding["id"],
        "on_behalf_of": party,
        "break_glass": True,
        "expires_at": issued.expires_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
    }
    if project_id is not None:
        summary["project_id"] = project_id
    store.record(
        conn,
        workspace_id,
        issued_by,
        "api_token",
        issued.token_id,
        action="create",
        transition="token_issued",
        before=None,
        after=dict(summary),
    )
    return {"token": issued.token, **summary}


def renew_filer_token(
    conn: Conn, principal: Principal, ttl_seconds: int = DEFAULT_TTL_SECONDS
) -> Issued:
    """renewSession: a filer token for a fresh one of the same role binding, written to the
    AuditLog and the ledger. The presented token is NOT revoked: one token is shared through
    the credential store and copies of it are held by more than one holder, so revoking it
    here would strand the others — it stays valid until its own expiry (SY-DEC-035).
    Refused (401) when the token was revoked or expired meanwhile, or its binding is
    gone or disabled; the lifetime is the one --issue-operator-token gives by default, capped
    at the server's."""
    refused = ApiError(401, "Unauthorized", "unknown or expired token", "unauthenticated")
    if principal.role != "filer":
        raise store.forbidden("only a filer token renews itself", "role")
    if ttl_seconds <= 0:
        raise ApiError(
            500, "Internal Server Error", "token lifetime must be positive", "invalid_token_ttl"
        )
    # Lock order is binding, then token: deleting a binding locks it first and cascades to its
    # tokens, so the opposite order here could deadlock with it.
    row = conn.execute(
        "SELECT workspace_id, role_binding_id, on_behalf_of FROM sortyard.api_token WHERE id = %s",
        [principal.token_id],
    ).fetchone()
    if row is None:
        raise refused
    behalf = row[2]
    # Locked, so a concurrent role change commits before this read or waits for our commit.
    binding = _binding(conn, row[1], row[0], lock=True)
    if (
        binding is None
        or binding.get("role") != "filer"
        or binding.get("principal") != principal.actor
        or unnamed_project(binding)
    ):
        raise refused
    # The operator row is share-locked after the binding, so disabling the operator (an update
    # of that row) either commits before the state is read below or waits until this renewal
    # commits: a token is never issued after a disable has committed. The state is read by a
    # separate statement once the lock is held, as for the token below.
    conn.execute(
        "SELECT 1 FROM sortyard.operator WHERE workspace_id = %s AND id = %s FOR SHARE",
        [binding["workspace_id"], str(binding["principal"].get("id", ""))],
    )
    if operator_disabled(conn, binding["workspace_id"], binding["principal"]):
        raise refused
    # The token row is locked after the binding. Revocation and expiry are judged by a separate
    # statement run after the lock is held: one SELECT ... FOR UPDATE may evaluate its
    # predicates before the lock is acquired, so a token that expired or was revoked while we
    # waited could still be exchanged.
    locked = conn.execute(
        "SELECT 1 FROM sortyard.api_token WHERE id = %s FOR UPDATE", [principal.token_id]
    ).fetchone()
    if locked is None:
        raise refused
    token = conn.execute(
        "SELECT revoked_at IS NULL AND expires_at > clock_timestamp()"
        " FROM sortyard.api_token WHERE id = %s",
        [principal.token_id],
    ).fetchone()
    if token is None or not token[0]:
        raise refused
    # SY-DEC-035: no revocation here. The presented token keeps working until its own
    # expires_at; a token revoked outright, an expired one, a disabled operator or a deleted
    # binding is still refused at once, by authenticate() on every request.
    # The fresh filer token carries the renewed one's attribution: the operator token it
    # replaces is break-glass and names the same accountable human (SY-DEC-028 (4).3). A token
    # issued before build entry 6 (no on_behalf_of, not break-glass) is renewed as a break-glass
    # token for the reserved `store.LEGACY_OPERATOR` — exactly the party its actions already
    # record (`on_behalf_of`) — so the fresh row holds the operator-token constraint and the
    # attribution does not change across the renewal.
    renewed_behalf = dict(behalf) if behalf else dict(store.LEGACY_OPERATOR)
    issued = _store_token(
        conn,
        binding,
        "filer",
        min(OPERATOR_TTL_SECONDS, ttl_seconds),
        on_behalf_of=renewed_behalf,
        break_glass=True,
    )
    summary = {k: v for k, v in issued.body().items() if k != "token"}
    store.record(
        conn,
        binding["workspace_id"],
        principal.actor,
        "api_token",
        issued.token_id,
        action="update",
        transition="token_renewed",
        before={"id": principal.token_id, "revoked": False},
        after={**summary, "role_binding_id": binding["id"], "replaces": principal.token_id},
    )
    return issued


def lock_principal(conn: Conn, workspace_id: str, principal: Doc) -> None:
    """Serialise token issuance per service account: a transaction-scoped advisory lock on
    (workspace, principal), held until commit, so the capability check and the insert of one
    issuance cannot interleave with another for the same account — whichever binding it
    goes through."""
    key = "sortyard.api_token:" + json.dumps(
        [workspace_id, principal], sort_keys=True, separators=(",", ":")
    )
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [key])


def issue_service_account_token(
    conn: Conn,
    workspace_id: str,
    role_binding_id: str,
    request: Doc,
    issued_by: Doc,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    *,
    issuer_project_id: str | None = None,
) -> Issued:
    """issueServiceAccountToken: validate the request against the binding and the issuer's
    scope, refuse the create+claim combination, store the token's hash.

    ``issuer_project_id`` is the project a project-scoped admin is confined to: such an admin
    issues only tokens confined to that project (never a workspace-wide conductor or
    grooming token, never a build-worker token for another project's stage run)."""
    unknown = set(request) - {"agent_role", "project_id", "stage_run_id"}
    if unknown:
        raise store.unprocessable(f"unknown properties: {sorted(unknown)}")
    role = request.get("agent_role")
    if role not in permissions.AGENT_ROLES:
        raise store.unprocessable(f"agent_role must be one of {list(permissions.AGENT_ROLES)}")
    project_id = request.get("project_id")
    stage_run_id = request.get("stage_run_id")
    for name, value in (("project_id", project_id), ("stage_run_id", stage_run_id)):
        if value is not None and not isinstance(value, str):
            raise store.unprocessable(f"{name} must be a string")

    binding = store.get(conn, "role_binding", workspace_id, role_binding_id, lock=True)
    if binding is None:
        raise store.not_found("role binding", role_binding_id)
    if binding.get("role") != "agent-service-account":
        raise store.conflict(
            f"role binding {role_binding_id!r} is {binding.get('role')!r}: service-account "
            "tokens are issued only for agent-service-account bindings",
            "not_a_service_account",
        )
    if unnamed_project(binding):
        raise store.unprocessable(
            f"role binding {role_binding_id!r} is scoped to a project but names no project",
            "out_of_binding_scope",
        )
    scope = binding.get("scope") or {}
    if scope.get("kind") == "project":
        if project_id is None:
            project_id = scope.get("ref")
        elif project_id != scope.get("ref"):
            raise store.unprocessable(
                f"the binding is scoped to project {scope.get('ref')!r}", "out_of_binding_scope"
            )

    if role == "build-worker":
        if stage_run_id is None:
            raise store.unprocessable(
                "a build-worker token is confined to one stage run: stage_run_id is required"
            )
        if project_id is not None:
            raise store.unprocessable("a build-worker token is confined by stage_run_id only")
        if not store.exists(conn, "stage_run", workspace_id, stage_run_id):
            raise store.not_found("stage run", stage_run_id)
    elif stage_run_id is not None:
        raise store.unprocessable("stage_run_id confines build-worker tokens only")
    if role == "sensor" and project_id is None:
        raise store.unprocessable(
            "a sensor token is confined to its project: project_id is required"
        )
    if role == "conductor" and project_id is not None:
        raise store.unprocessable("the conductor token is workspace-wide; omit project_id")
    if role == "notifier" and project_id is not None:
        raise store.unprocessable("the notifier token is workspace-wide; omit project_id")
    if project_id is not None and not store.exists(conn, "project", workspace_id, project_id):
        raise store.not_found("project", project_id)
    if issuer_project_id is not None:
        if role == "build-worker":
            confined_to = _stage_run_project(conn, workspace_id, str(stage_run_id))
        else:
            confined_to = project_id
        if confined_to != issuer_project_id:
            raise store.forbidden(
                f"this admin is confined to project {issuer_project_id!r}: it issues only "
                "tokens confined to that project",
                "project_scope",
            )

    lock_principal(conn, workspace_id, binding["principal"])

    held = conn.execute(
        "SELECT coalesce(array_agg(DISTINCT c), '{}') FROM sortyard.api_token,"
        " unnest(capabilities) AS c WHERE workspace_id = %s AND principal = %s"
        " AND revoked_at IS NULL AND expires_at > now()",
        [workspace_id, Jsonb(binding["principal"])],
    ).fetchone()
    check_combination(permissions.capabilities(role), held[0] if held else [])

    issued = _store_token(
        conn,
        binding,
        role,
        ttl_seconds,
        project_id=project_id,
        stage_run_id=stage_run_id,
        issued_by=issued_by,
    )
    summary = {k: v for k, v in issued.body().items() if k != "token"}
    store.record(
        conn,
        workspace_id,
        issued_by,
        "api_token",
        issued.token_id,
        action="create",
        transition="token_issued",
        before=None,
        after={**summary, "role_binding_id": role_binding_id},
    )
    return issued


def _stage_run_project(conn: Conn, workspace_id: str, stage_run_id: str) -> str | None:
    row = conn.execute(
        "SELECT t.project_id FROM sortyard.stage_run AS sr"
        " JOIN sortyard.chain AS c ON c.workspace_id = sr.workspace_id AND c.id = sr.chain_id"
        " JOIN sortyard.task AS t ON t.workspace_id = c.workspace_id AND t.id = c.task_id"
        " WHERE sr.workspace_id = %s AND sr.id = %s",
        [workspace_id, stage_run_id],
    ).fetchone()
    return None if row is None else row[0]


#: The kernel role a signed-in person's workspace role acts with on the §7 matrix. The session
#: cutover (SY-DEC-028 build entry 8) kept this mapping (the 2026-12-05 application): an owner
#: or admin acts as ``admin``, ``role=member`` as ``operator`` (starts and changes work, no
#: administration), a viewer as ``viewer``. The member's project scope confines it as a
#: project-scoped RoleBinding does (SY-DEC-021).
SESSION_ROLES = {
    principals.OWNER: "admin",
    principals.ADMIN: "admin",
    principals.MEMBER: "operator",
    principals.VIEWER: "viewer",
}


def authenticate_session(conn: Conn, token: str) -> Principal | None:
    """The person behind a session token (browser sign-in, `sortyard.api.signin`), as a
    caller of the §7 matrix; None when the session is unknown, expired, revoked, begun with no
    second factor asserted and none waived (`principals.live_session`), or its principal is no
    longer a member. The role is read at each request, never cached."""
    found = principals.live_session(conn, token)
    if found is None:
        return None
    member = found.member
    role = SESSION_ROLES.get(member.role)
    if role is None:
        return None
    return Principal(
        actor={"kind": "operator", "id": member.principal_id},
        role=role,
        workspace_id=member.workspace_id,
        project_id=member.project_scope,
        token_id=found.id,
        expires_at=found.expires_at,
    )


#: The header a signed-in person's request names one of their acting identities in, to act
#: through it (SY-DEC-028 (2)): the request's actor is then the identity, on behalf of the person.
ACTING_IDENTITY_HEADER = "X-Sortyard-Acting-Identity"


#: The kernel roles an acting identity may act with, highest first, each with the workspace
#: role whose rights it must hold in full (`SESSION_ROLES`, read the other way).
IDENTITY_ROLES = (
    ("admin", principals.ADMIN),
    ("operator", principals.MEMBER),
    ("viewer", principals.VIEWER),
)


def _ranks(kernel_role: str) -> int:
    return {"viewer": 0, "operator": 1, "admin": 2}.get(kernel_role, -1)


def on_behalf_of(conn: Conn, principal: Principal) -> dict[str, str]:
    """The accountable party of an authenticated caller, from how it authenticated: a signed-in
    person's session is on behalf of that person, an acting identity of its principal, a
    break-glass operator token of the named human it was issued for (``--on-behalf-of``,
    SY-DEC-028 (4).3; a pre-entry-6 token renewed before the cutover names
    `store.LEGACY_OPERATOR`, and `authenticate` refuses one that names no one), and a service
    account of the workspace's `store.SYSTEM_PRINCIPAL`."""
    kind, oid = principal.actor.get("kind"), str(principal.actor.get("id") or "")
    if kind == "identity":
        identity = principals.get_identity(conn, principal.workspace_id, oid)
        return {"kind": "principal", "id": "" if identity is None else identity.principal_id}
    if kind == "operator" and principal.token_id.startswith("session-"):
        return {"kind": "principal", "id": oid}
    if kind == "operator":
        return (
            dict(principal.on_behalf_of) if principal.on_behalf_of else dict(store.LEGACY_OPERATOR)
        )
    return dict(store.SYSTEM_PRINCIPAL)


def identity_role(
    member: principals.Member, identity: principals.ActingIdentity, ceiling: str
) -> str:
    """The kernel role ``identity`` acts with for ``member`` (its principal, as stored now), no
    higher than ``ceiling``: the highest session role every right of which both hold
    (``principal_rights ∩ identity_rights``). Refused (403 ``narrowed``) when none is left.
    The one computation behind `act_as` and an identity token (`authenticate_identity`)."""
    rights = principals.effective_rights(member, identity)
    # The identity acts with the highest session role every right of which it holds: a role's
    # operations exercise all of that role's rights, so no operation it reaches needs a right
    # the identity lacks (an identity with only stage.start, missing view, reaches none).
    # item.answer_one_tap is a channel identity's right, added after identities were stored:
    # a role's HTTP reach does not need it, so an identity granted before it keeps its role
    # (and gains no one-tap right: its rights are still only what it was granted).
    role = next(
        (
            kernel_role
            for kernel_role, member_role in IDENTITY_ROLES
            if _ranks(ceiling) >= _ranks(kernel_role)
            and principals.ROLE_RIGHTS[member_role] - {principals.ANSWER_ONE_TAP} <= rights
        ),
        None,
    )
    if role is None:
        raise store.forbidden(
            f"acting identity {identity.id!r} holds no role's full rights", "narrowed"
        )
    return role


def act_as(conn: Conn, principal: Principal, identity_id: str) -> Principal:
    """``principal`` (a signed-in person) acting through its acting identity ``identity_id``:
    the actor is the identity, and its role on the §7 matrix narrows to what the person's
    rights and the identity's rights both hold (``principal_rights ∩ identity_rights``).
    Refused (403 ``identity``) for a token that is not a person's session, an identity that is
    not theirs or is revoked, or one left with no right to act at all."""
    person = principal.actor
    if person.get("kind") != "operator" or not principal.token_id.startswith("session-"):
        raise store.forbidden("only a signed-in person acts through an acting identity", "identity")
    identity = principals.get_identity(conn, principal.workspace_id, identity_id)
    member = principals.member(conn, principal.workspace_id, str(person.get("id")))
    if identity is None or member is None or identity.principal_id != member.principal_id:
        raise store.forbidden(f"no acting identity {identity_id!r} of this principal", "identity")
    if identity.revoked_at is not None:
        raise store.forbidden(f"acting identity {identity_id!r} is revoked", "identity_revoked")
    role = identity_role(member, identity, principal.role)
    return Principal(
        actor={"kind": "identity", "id": identity.id},
        role=role,
        workspace_id=principal.workspace_id,
        project_id=principal.project_id,
        token_id=principal.token_id,
        expires_at=principal.expires_at,
    )


#: The prefix of a token bound to one acting identity (`issue_identity_token`).
IDENTITY_TOKEN_PREFIX = "sya_"
#: Who an identity token's issue is recorded by: the CLI, run by whoever holds the database.
IDENTITY_TOKEN_ISSUER = {"kind": "system", "id": "sortyard-api-issue-identity-token"}


def issue_identity_token(conn: Conn, identity_id: str, ttl_seconds: int) -> Issued:
    """A bearer token bound to the acting identity ``identity_id``
    (``sortyard-api --issue-identity-token <identity-id> --ttl <seconds>``; lead decision
    2026-12-21): an agent holding it acts as that identity, on behalf of its principal, with the
    rights `identity_role` computes at each request. Refused (ValueError, nothing written) for an
    unknown or revoked identity, or one whose principal is no longer a member of its workspace.
    Only the token's SHA-256 is stored (``sortyard.identity_token``, 0058); the issue is recorded
    (AuditLog and ledger) with the token's id and expiry, never its value."""
    if ttl_seconds <= 0:
        raise ValueError(f"token lifetime must be positive (got {ttl_seconds} seconds)")
    row = conn.execute(
        "SELECT workspace_id FROM sortyard.acting_identity WHERE id = %s FOR SHARE", [identity_id]
    ).fetchone()
    if row is None:
        raise ValueError(f"no acting identity {identity_id!r}")
    identity = principals.get_identity(conn, row[0], identity_id)
    assert identity is not None
    if identity.revoked_at is not None:
        raise ValueError(f"acting identity {identity_id!r} is revoked")
    if principals.member(conn, identity.workspace_id, identity.principal_id) is None:
        raise ValueError(
            f"acting identity {identity_id!r}: its principal is no longer a member of "
            f"workspace {identity.workspace_id!r}"
        )
    token = IDENTITY_TOKEN_PREFIX + secrets.token_urlsafe(32)
    token_id = store.new_id("idtok")
    expires_at = datetime.now(UTC) + timedelta(seconds=ttl_seconds)
    conn.execute(
        "INSERT INTO sortyard.identity_token"
        " (id, token_sha256, workspace_id, acting_identity_id, expires_at)"
        " VALUES (%s, %s, %s, %s, %s)",
        [token_id, hash_token(token), identity.workspace_id, identity.id, expires_at],
    )
    store.record(
        conn,
        identity.workspace_id,
        dict(IDENTITY_TOKEN_ISSUER),
        "acting_identity",
        identity.id,
        action="update",
        transition="identity.token_issued",
        before=None,
        after={
            "token_id": token_id,
            "acting_identity_id": identity.id,
            "expires_at": expires_at.isoformat().replace("+00:00", "Z"),
        },
        channel="system",
        on_behalf_of={"kind": "principal", "id": identity.principal_id},
        acting_identity_id=identity.id,
    )
    return Issued(token, token_id, "", expires_at)


def authenticate_identity(conn: Conn, token: str) -> Principal | None:
    """The acting identity behind an identity token: actor kind identity, on behalf of its
    principal (`on_behalf_of`), with the role `identity_role` gives its rights intersected with
    its principal's membership as stored now, confined to the member's project scope. None
    (401) when the token is unknown, expired or revoked, its identity is revoked, or its
    principal is no longer a member; refused 403 ``narrowed`` as `act_as` refuses one left with
    no role."""
    row = conn.execute(
        "SELECT id, workspace_id, acting_identity_id, expires_at FROM sortyard.identity_token"
        " WHERE token_sha256 = %s AND revoked_at IS NULL AND expires_at > now()",
        [hash_token(token)],
    ).fetchone()
    if row is None:
        return None
    token_id, workspace_id, identity_id, expires_at = row
    identity = principals.get_identity(conn, workspace_id, identity_id)
    if identity is None or identity.revoked_at is not None:
        return None
    member = principals.member(conn, workspace_id, identity.principal_id)
    if member is None or member.role not in SESSION_ROLES:
        return None
    role = identity_role(member, identity, SESSION_ROLES[member.role])
    return Principal(
        actor={"kind": "identity", "id": identity.id},
        role=role,
        workspace_id=workspace_id,
        project_id=member.project_scope,
        token_id=token_id,
        expires_at=expires_at,
    )


def authenticate(conn: Conn, token: str) -> Principal | None:
    """The principal behind a bearer token or a session token; None when unknown, expired,
    revoked, or its binding (membership) no longer grants it."""
    if token.startswith(principals.SESSION_PREFIX):
        return authenticate_session(conn, token)
    if token.startswith(IDENTITY_TOKEN_PREFIX):
        return authenticate_identity(conn, token)
    row: Any = conn.execute(
        "SELECT t.id, t.workspace_id, t.principal, t.role, t.project_id, t.stage_run_id,"
        " rb.doc, t.expires_at, t.break_glass, t.on_behalf_of FROM sortyard.api_token AS t"
        " JOIN sortyard.role_binding AS rb ON rb.id = t.role_binding_id"
        " WHERE t.token_sha256 = %s AND t.revoked_at IS NULL AND t.expires_at > now()",
        [hash_token(token)],
    ).fetchone()
    if row is None:
        return None
    (token_id, workspace_id, principal, role, project_id, stage_run_id, binding, expires_at,
     break_glass, behalf) = row  # fmt: skip
    if binding.get("principal") != principal or unnamed_project(binding):
        return None
    if role in permissions.AGENT_ROLES:
        if binding.get("role") != "agent-service-account":
            return None
        # A service-account token neither is break-glass nor names a human (0038). A row from
        # before 0038 that does is refused, as an unattributed human-role one is below:
        # neither can be revoked (`tokens.revoke_token`), so neither may be live.
        if break_glass or behalf:
            return None
    else:
        role = binding.get("role")
        if role not in permissions.HUMAN_ROLES:
            return None
        # The session cutover (SY-DEC-028 build entry 8): a person reaches the API through a
        # signed-in session, or through a break-glass operator token naming the accountable
        # human. An ordinary human-role token from before build entry 6 (not break-glass, or
        # naming no one) is refused, whatever its role.
        if not break_glass or not behalf:
            return None
        scope = binding.get("scope") or {}
        if scope.get("kind") == "project":
            project_id = scope.get("ref")
        if operator_disabled(conn, workspace_id, principal):
            return None
    return Principal(
        actor=dict(principal),
        role=role,
        workspace_id=workspace_id,
        project_id=project_id,
        stage_run_id=stage_run_id,
        token_id=token_id,
        expires_at=expires_at,
        break_glass=bool(break_glass),
        on_behalf_of=dict(behalf) if behalf else None,
    )
