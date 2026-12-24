"""Principals, acting identities and workspaces (SY-DEC-028 (2); build entry 3).

A **principal** is one accountable human, keyed by the (issuer, subject) an auth adapter
asserts. It is a **member** of a workspace with one role, `owner`, `admin`, `member` or
`viewer` (these name rights over the workspace; the kernel's operator/admin/grooming token
roles stay for machine tokens). It acts directly, or through **acting identities** (a digital
twin, an agent): separate records, each belonging to exactly one principal in one workspace.

Roles bind to the principal, never to an identity. An identity carries a rights set, and what
it may do is always ``principal_rights ∩ identity_rights`` computed at the time of the check
(`effective_rights`): it can only narrow, a principal's later loss of a right removes it from
every identity at once, and creating an identity with a right its principal does not hold is
refused, not clipped.

Every authorization question goes through one function, `can(principal, identity, action,
resource)`; the store operations below (invites, role changes, removal, identities, sessions)
ask it before they write, and each write leaves an AuditLog entry and a ledger Event
(`sortyard.api.store.record`). Each store operation is one transaction (`_atomic`) and reads
the membership and acting-identity rows it authorizes by as stored, locked until it ends, so
no removal, demotion or revocation lands between a check and its write. The tables are
migration 0017.

The rights of the (2).4 table, by role:

=================================  =====  =====  ======  ======
right                              owner  admin  member  viewer
=================================  =====  =====  ======  ======
``member.invite``                  any    admin, member, viewer (never owner)
``member.change_role``             any    only between member and viewer
``member.remove``                  any    only a member or viewer
``credential.shared.write``        yes    yes    no      no
``credential.personal.write``      own    own    own     no
``stage.start``                    yes    yes    yes     no
``view``                           yes    yes    yes     yes
=================================  =====  =====  ======  ======

No role acts on another principal's personal credential. An invite never carries a role above
the inviter's own and a role change never moves anyone above the changer's own. The last owner
of a workspace cannot be removed or demoted. A member confined to a project (SY-DEC-021's
project scope) writes only within it: workspace roles add to that check and never lift it.

Open points of the build entry, settled here for now: an invite lives 7 days unless the inviter
asks for less (at most 30); an admin removes only a `role=member` or `viewer` principal, as it
changes roles only between those two.
"""

from __future__ import annotations

import datetime as dt
import functools
import hashlib
import secrets
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any, ParamSpec, TypeVar

import psycopg

from sortyard.api import store
from sortyard.api.store import ApiError, Conn
from sortyard.auth import session as auth_session
from sortyard.auth.ports import AT_SOURCES, Assertion, AuthRefused

OWNER, ADMIN, MEMBER, VIEWER = "owner", "admin", "member", "viewer"
ROLES = (OWNER, ADMIN, MEMBER, VIEWER)
#: Higher is wider; a grant never goes above its granter's rank.
RANK = {VIEWER: 0, MEMBER: 1, ADMIN: 2, OWNER: 3}

INVITE = "member.invite"
CHANGE_ROLE = "member.change_role"
REMOVE = "member.remove"
SHARED_CREDENTIAL_WRITE = "credential.shared.write"
PERSONAL_CREDENTIAL_WRITE = "credential.personal.write"
START_STAGE = "stage.start"
#: Answer an item from a notification in one tap (SY-DEC-042 (4).1): a channel acting
#: identity's right.
ANSWER_ONE_TAP = "item.answer_one_tap"
VIEW = "view"
ACTIONS = (
    INVITE,
    CHANGE_ROLE,
    REMOVE,
    SHARED_CREDENTIAL_WRITE,
    PERSONAL_CREDENTIAL_WRITE,
    START_STAGE,
    ANSWER_ONE_TAP,
    VIEW,
)

_MEMBER_RIGHTS = frozenset({PERSONAL_CREDENTIAL_WRITE, START_STAGE, ANSWER_ONE_TAP, VIEW})
_MANAGER_RIGHTS = _MEMBER_RIGHTS | {INVITE, CHANGE_ROLE, REMOVE, SHARED_CREDENTIAL_WRITE}
ROLE_RIGHTS: dict[str, frozenset[str]] = {
    OWNER: _MANAGER_RIGHTS,
    ADMIN: _MANAGER_RIGHTS,
    MEMBER: _MEMBER_RIGHTS,
    VIEWER: frozenset({VIEW}),
}
#: The roles an invite by each role may carry.
INVITABLE: dict[str, frozenset[str]] = {
    OWNER: frozenset(ROLES),
    ADMIN: frozenset({ADMIN, MEMBER, VIEWER}),
    MEMBER: frozenset(),
    VIEWER: frozenset(),
}
#: The roles an admin moves between, source and destination (and the ones it may remove).
ADMIN_MANAGED = frozenset({MEMBER, VIEWER})

INVITE_TTL = dt.timedelta(days=7)
INVITE_TTL_MAX = dt.timedelta(days=30)
#: How long a session lasts from its sign-in, and from each time an open console extends it
#: (`extend_session`): it ends this long after a console window was last open.
SESSION_TTL = dt.timedelta(hours=24)
SESSION_PREFIX = "sys_"
#: Each session's id (`principal_session.id`): a session's caller carries it as its token id.
SESSION_ID_PREFIX = "session-"
INVITE_PREFIX = "syi_"


# --- the model ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Member:
    """A principal as a member of one workspace: its role there, and its project scope."""

    principal_id: str
    workspace_id: str
    role: str
    project_scope: str | None = None

    @property
    def rights(self) -> frozenset[str]:
        return ROLE_RIGHTS.get(self.role, frozenset())


@dataclass(frozen=True)
class ActingIdentity:
    id: str
    workspace_id: str
    principal_id: str
    kind: str
    name: str
    rights: frozenset[str]
    revoked_at: dt.datetime | None = None

    def body(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "workspace_id": self.workspace_id,
            "principal_id": self.principal_id,
            "kind": self.kind,
            "name": self.name,
            "rights": sorted(self.rights),
            "revoked_at": _iso(self.revoked_at),
        }


@dataclass(frozen=True)
class Resource:
    """What an action is on. Only the fields an action reads matter:

    - ``workspace_id``: the resource's workspace (a principal acts only in its own);
    - ``project_id``: the project a write lands in, for a project-scoped member;
    - ``owner_id``: the principal a personal credential belongs to;
    - ``role``: the role an invite carries, or a role change's destination;
    - ``current_role``: the target member's role now (role change, removal);
    - ``last_owner``: the target is the workspace's only owner.
    """

    kind: str = "workspace"
    workspace_id: str | None = None
    project_id: str | None = None
    owner_id: str | None = None
    role: str | None = None
    current_role: str | None = None
    last_owner: bool = False


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str | None = None
    detail: str = ""

    def __bool__(self) -> bool:
        return self.allowed

    def require(self) -> None:
        """Raise the refusal as a problem, if it is one."""
        if self.allowed:
            return
        status = 409 if self.reason == "last_owner" else 403
        title = "Conflict" if status == 409 else "Forbidden"
        raise ApiError(status, title, self.detail, self.reason)


ALLOWED = Decision(True)


def _no(reason: str, detail: str) -> Decision:
    return Decision(False, reason, detail)


def effective_rights(member: Member | None, identity: ActingIdentity | None) -> frozenset[str]:
    """What the principal may do now, directly or through ``identity``: narrowing only."""
    if member is None:
        return frozenset()
    if identity is None:
        return member.rights
    if identity.revoked_at is not None or not _belongs(identity, member):
        return frozenset()
    return member.rights & identity.rights


def _belongs(identity: ActingIdentity, member: Member) -> bool:
    return (
        identity.principal_id == member.principal_id
        and identity.workspace_id == member.workspace_id
    )


def can(
    principal: Member | None,
    identity: ActingIdentity | None,
    action: str,
    resource: Resource | None = None,
) -> Decision:
    """May ``principal`` (acting directly, or through ``identity``) do ``action`` on
    ``resource``? The one authorization function of SY-DEC-028 (2)."""
    res = resource or Resource()
    if action not in ACTIONS:
        return _no("unknown_action", f"no action {action!r}")
    if principal is None:
        return _no("not_a_member", "the principal is not a member of this workspace")
    if principal.role not in ROLE_RIGHTS:
        return _no("role", f"no workspace role {principal.role!r}")
    if res.workspace_id is not None and res.workspace_id != principal.workspace_id:
        return _no("workspace", "the resource belongs to another workspace")
    if identity is not None:
        if not _belongs(identity, principal):
            return _no("identity", f"acting identity {identity.id!r} is not this principal's")
        if identity.revoked_at is not None:
            return _no("identity_revoked", f"acting identity {identity.id!r} is revoked")
    if action not in principal.rights:
        return _no("role", f"role {principal.role!r} may not {action}")
    if identity is not None and action not in identity.rights:
        return _no("narrowed", f"acting identity {identity.id!r} does not hold {action}")
    scope = principal.project_scope
    if (
        scope is not None
        and action not in (VIEW, PERSONAL_CREDENTIAL_WRITE)
        and res.project_id != scope
    ):
        return _no("out_of_scope", f"the principal writes only within project {scope!r}")
    return _rule(principal, action, res)


def _rule(principal: Member, action: str, res: Resource) -> Decision:
    role = principal.role
    if action == INVITE:
        if res.role not in RANK:
            return _no("invalid", f"no workspace role {res.role!r} to invite to")
        if res.role not in INVITABLE[role] or RANK[res.role] > RANK[role]:
            return _no("above_inviter", f"a {role} may not invite to role {res.role!r}")
    elif action == CHANGE_ROLE:
        if res.role not in RANK or res.current_role not in RANK:
            return _no("invalid", "a role change names the current and the new role")
        if role != OWNER and not {res.current_role, res.role} <= ADMIN_MANAGED:
            return _no(
                "above_changer",
                f"a {role} changes roles only between member and viewer, "
                f"not {res.current_role!r} to {res.role!r}",
            )
        if res.last_owner and res.role != OWNER:
            return _no("last_owner", "the workspace's last owner cannot be demoted")
    elif action == REMOVE:
        if res.current_role not in RANK:
            return _no("invalid", "a removal names the member's current role")
        if role != OWNER and res.current_role not in ADMIN_MANAGED:
            return _no("above_changer", f"a {role} may not remove a {res.current_role!r}")
        if res.last_owner:
            return _no("last_owner", "the workspace's last owner cannot be removed")
    elif action == PERSONAL_CREDENTIAL_WRITE and res.owner_id != principal.principal_id:
        return _no("not_owner", "a personal credential is acted on by its owner only")
    return ALLOWED


# --- the store ----------------------------------------------------------------------------


def _iso(value: dt.datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(dt.UTC).isoformat().replace("+00:00", "Z")


def _sha256(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _actor(principal_id: str) -> dict[str, str]:
    return {"kind": "operator", "id": principal_id}


def _now(conn: Conn) -> dt.datetime:
    row = conn.execute("SELECT now()").fetchone()
    assert row is not None
    value: dt.datetime = row[0]
    return value


_P = ParamSpec("_P")
_T = TypeVar("_T")


def _atomic(fn: Callable[_P, _T]) -> Callable[_P, _T]:
    """Run a store operation as one transaction on its connection (its first argument): its
    own on an autocommit connection, a savepoint inside the caller's. Its row locks hold until
    that transaction ends, and a refusal or failure part way through leaves nothing behind."""

    @functools.wraps(fn)
    def run(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        conn = args[0]
        assert isinstance(conn, psycopg.Connection)
        with conn.transaction():
            return fn(*args, **kwargs)

    return run


def ensure_principal(
    conn: Conn,
    issuer: str,
    subject: str,
    display_name: str | None = None,
    email: str | None = None,
) -> str:
    """The id of the human principal (issuer, subject), recorded on first sight. Display name
    and email are hints, refreshed on each sign-in, never keys."""
    if not issuer or not subject:
        raise store.unprocessable("a principal is keyed by a non-empty issuer and subject")
    row = conn.execute(
        "INSERT INTO sortyard.principal (id, issuer, subject, display_name, email)"
        " VALUES (%s, %s, %s, %s, %s)"
        " ON CONFLICT (issuer, subject) DO UPDATE SET"
        " display_name = COALESCE(EXCLUDED.display_name, sortyard.principal.display_name),"
        " email = COALESCE(EXCLUDED.email, sortyard.principal.email)"
        " RETURNING id, kind",
        [f"principal-{uuid.uuid4().hex}", issuer, subject, display_name, email],
    ).fetchone()
    assert row is not None
    if row[1] != "human":
        raise store.forbidden(f"({issuer}, {subject}) is a {row[1]} principal", "system")
    return str(row[0])


def member(conn: Conn, workspace_id: str, principal_id: str, *, lock: str = "") -> Member | None:
    """The member as stored now; ``lock`` ("UPDATE" or "SHARE") locks its row until the
    transaction ends, so no removal or role change lands between the read and what follows."""
    assert lock in ("", "UPDATE", "SHARE")
    row = conn.execute(
        "SELECT role, project_scope FROM sortyard.workspace_member"
        " WHERE workspace_id = %s AND principal_id = %s" + (f" FOR {lock}" if lock else ""),
        [workspace_id, principal_id],
    ).fetchone()
    return None if row is None else Member(principal_id, workspace_id, row[0], row[1])


def members(conn: Conn, workspace_id: str) -> list[Member]:
    rows = conn.execute(
        "SELECT principal_id, role, project_scope FROM sortyard.workspace_member"
        " WHERE workspace_id = %s ORDER BY principal_id",
        [workspace_id],
    ).fetchall()
    return [Member(r[0], workspace_id, r[1], r[2]) for r in rows]


@_atomic
def add_member(
    conn: Conn,
    workspace_id: str,
    principal_id: str,
    role: str,
    *,
    actor: dict[str, str],
    project_scope: str | None = None,
) -> Member:
    """Make a principal a member, unchecked: for invite redemption (`accept_invite`) and the
    first owner's bootstrap (build entry 6) only. Every other grant goes through `can`."""
    if role not in RANK:
        raise store.unprocessable(f"no workspace role {role!r}")
    found = conn.execute(
        "SELECT kind FROM sortyard.principal WHERE id = %s", [principal_id]
    ).fetchone()
    if found is None:
        raise store.not_found("principal", principal_id)
    if found[0] != "human":
        raise store.forbidden("a system principal holds no role", "system")
    inserted = conn.execute(
        "INSERT INTO sortyard.workspace_member (workspace_id, principal_id, role, project_scope)"
        " VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING 1",
        [workspace_id, principal_id, role, project_scope],
    ).fetchone()
    if inserted is None:
        raise store.conflict(f"{principal_id!r} is already a member", "already_member")
    made = Member(principal_id, workspace_id, role, project_scope)
    store.record(
        conn,
        workspace_id,
        actor,
        "workspace_member",
        principal_id,
        action="create",
        transition="member.added",
        before=None,
        after=_member_doc(made),
    )
    return made


def _member_doc(m: Member) -> dict[str, Any]:
    return {
        "workspace_id": m.workspace_id,
        "principal_id": m.principal_id,
        "role": m.role,
        "project_scope": m.project_scope,
    }


def _target(conn: Conn, actor: Member, target_id: str) -> tuple[Member, Member, bool]:
    """The acting member as stored now, the target member, both locked, and whether the target
    is the workspace's last owner. The owner rows are locked first, so two owners demoting or
    removing each other cannot both pass, and the actor's role is read after them."""
    owners = conn.execute(
        "SELECT principal_id FROM sortyard.workspace_member"
        " WHERE workspace_id = %s AND role = 'owner' ORDER BY principal_id FOR UPDATE",
        [actor.workspace_id],
    ).fetchall()
    actor = _current(conn, actor, lock="UPDATE")
    target = member(conn, actor.workspace_id, target_id, lock="UPDATE")
    if target is None:
        raise store.not_found("member", target_id)
    owner_ids = {r[0] for r in owners}
    return actor, target, target.role == OWNER and owner_ids <= {target_id}


def _current(conn: Conn, actor: Member, *, lock: str = "SHARE") -> Member:
    """The acting member as stored now, its row locked (a stale role is never trusted, and
    none changes under the operation)."""
    now = member(conn, actor.workspace_id, actor.principal_id, lock=lock)
    if now is None:
        raise store.forbidden("the principal is not a member of this workspace", "not_a_member")
    return now


def _stored_identity(
    conn: Conn, actor: Member, identity: ActingIdentity | None
) -> ActingIdentity | None:
    """The acting identity as stored now, its row locked: a snapshot taken before it was
    revoked (or before its principal was removed) is never trusted."""
    if identity is None:
        return None
    row = conn.execute(
        _IDENTITY + " WHERE workspace_id = %s AND id = %s FOR SHARE",
        [actor.workspace_id, identity.id],
    ).fetchone()
    if row is None:
        raise store.forbidden(f"no acting identity {identity.id!r} in this workspace", "identity")
    return _identity(row)


@_atomic
def change_role(
    conn: Conn,
    actor: Member,
    identity: ActingIdentity | None,
    target_id: str,
    role: str,
) -> Member:
    actor, target, last_owner = _target(conn, actor, target_id)
    identity = _stored_identity(conn, actor, identity)
    can(
        actor,
        identity,
        CHANGE_ROLE,
        Resource("workspace_member", actor.workspace_id, None, None, role, target.role, last_owner),
    ).require()
    if target.role == role:
        return target
    conn.execute(
        "UPDATE sortyard.workspace_member SET role = %s"
        " WHERE workspace_id = %s AND principal_id = %s",
        [role, actor.workspace_id, target_id],
    )
    changed = Member(target_id, actor.workspace_id, role, target.project_scope)
    store.record(
        conn,
        actor.workspace_id,
        _actor(actor.principal_id),
        "workspace_member",
        target_id,
        action="update",
        transition="member.role_changed",
        before=_member_doc(target),
        after=_member_doc(changed),
    )
    return changed


@dataclass(frozen=True)
class Removal:
    principal_id: str
    sessions_revoked: int
    identities_revoked: int


@_atomic
def remove_member(
    conn: Conn, actor: Member, identity: ActingIdentity | None, target_id: str
) -> Removal:
    """Remove a member: its membership goes, and its sessions and acting identities in this
    workspace are revoked in the same transaction, and so are its personal credentials there
    (sortyard.credential_precedence)."""
    actor, target, last_owner = _target(conn, actor, target_id)
    identity = _stored_identity(conn, actor, identity)
    can(
        actor,
        identity,
        REMOVE,
        Resource(
            "workspace_member", actor.workspace_id, current_role=target.role, last_owner=last_owner
        ),
    ).require()
    ws = actor.workspace_id
    conn.execute(
        "DELETE FROM sortyard.workspace_member WHERE workspace_id = %s AND principal_id = %s",
        [ws, target_id],
    )
    sessions = conn.execute(
        "UPDATE sortyard.principal_session SET revoked_at = now()"
        " WHERE workspace_id = %s AND principal_id = %s AND revoked_at IS NULL",
        [ws, target_id],
    ).rowcount
    identities = conn.execute(
        "UPDATE sortyard.acting_identity SET revoked_at = now()"
        " WHERE workspace_id = %s AND principal_id = %s AND revoked_at IS NULL",
        [ws, target_id],
    ).rowcount
    from sortyard.credential_precedence import revoke_personal

    credentials = revoke_personal(conn, ws, target_id)
    # Its notification address bindings (sortyard.api.notify), whose acting identities the
    # update above revoked.
    # Their open deliveries are retired with them, each claimed one's attempt closed.
    from sortyard.api.notify import retire_deliveries

    revoked_bindings = [
        r[0]
        for r in conn.execute(
            "UPDATE sortyard.notify_binding SET state = 'revoked', revoked_at = now()"
            " WHERE workspace_id = %s AND principal_id = %s AND state <> 'revoked' RETURNING id",
            [ws, target_id],
        ).fetchall()
    ]
    retire_deliveries(conn, revoked_bindings)
    bindings = len(revoked_bindings)
    store.record(
        conn,
        ws,
        _actor(actor.principal_id),
        "workspace_member",
        target_id,
        action="delete",
        transition="member.removed",
        before=_member_doc(target),
        after=None,
        facts={
            "sessions_revoked": sessions,
            "identities_revoked": identities,
            "credentials_revoked": credentials,
            "bindings_revoked": bindings,
        },
    )
    return Removal(target_id, sessions, identities)


# --- invites ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Invite:
    id: str
    workspace_id: str
    role: str
    invited_by: str
    expires_at: dt.datetime
    #: The code, given once, to the inviter; only its SHA-256 is stored.
    code: str = field(default="", repr=False)

    def body(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "workspace_id": self.workspace_id,
            "role": self.role,
            "invited_by": self.invited_by,
            "expires_at": _iso(self.expires_at),
        }
        if self.code:
            out["code"] = self.code
        return out


@_atomic
def create_invite(
    conn: Conn,
    actor: Member,
    identity: ActingIdentity | None,
    role: str,
    ttl: dt.timedelta = INVITE_TTL,
) -> Invite:
    """A single-use, expiring invite carrying ``role``; never a role above the inviter's."""
    actor = _current(conn, actor)
    identity = _stored_identity(conn, actor, identity)
    can(
        actor, identity, INVITE, Resource("workspace_invite", actor.workspace_id, role=role)
    ).require()
    if not dt.timedelta(0) < ttl <= INVITE_TTL_MAX:
        raise store.unprocessable(f"an invite lives more than 0 and at most {INVITE_TTL_MAX}")
    code = INVITE_PREFIX + secrets.token_urlsafe(32)
    invite_id = f"invite-{uuid.uuid4().hex}"
    # The expiry is counted from the row's own created_at (one now()), never from an earlier
    # statement's clock: a slow moment between the two cannot put it before its creation.
    row = conn.execute(
        "INSERT INTO sortyard.workspace_invite"
        " (id, workspace_id, code_sha256, role, invited_by, expires_at)"
        " VALUES (%s, %s, %s, %s, %s, now() + %s) RETURNING expires_at",
        [invite_id, actor.workspace_id, _sha256(code), role, actor.principal_id, ttl],
    ).fetchone()
    assert row is not None
    invite = Invite(invite_id, actor.workspace_id, role, actor.principal_id, row[0], code)
    store.record(
        conn,
        actor.workspace_id,
        _actor(actor.principal_id),
        "workspace_invite",
        invite.id,
        action="create",
        transition="invite.created",
        before=None,
        after={k: v for k, v in invite.body().items() if k != "code"},
    )
    return invite


def _accepted(assertion: Assertion, now: dt.datetime | None, waiver: str | None = None) -> None:
    """Core's own check of a sign-in (second factor asserted, or waived by the deployer's
    `waiver`; not expired), as a problem."""
    try:
        auth_session.accept(assertion, now, waiver)
    except AuthRefused as refused:
        raise ApiError(401, "Unauthorized", refused.reason, refused.code) from None


@_atomic
def accept_invite(
    conn: Conn,
    workspace_id: str,
    code: str,
    assertion: Assertion,
    now: dt.datetime | None = None,
) -> Member:
    """Redeem an invite to ``workspace_id`` as the signed-in human of ``assertion`` (second
    factor asserted, or refused by core). The invite is used once; one to another workspace, an
    expired, used or revoked one is refused, and so is one whose inviter could no longer grant
    its role. The invite and the inviter's membership stay locked until the grant is made, and
    both the invite and the assertion must still be unexpired, by the wall clock, once it is."""
    _accepted(assertion, now)
    row = conn.execute(
        "SELECT id, role, invited_by, accepted_at, revoked_at FROM sortyard.workspace_invite"
        " WHERE code_sha256 = %s AND workspace_id = %s FOR UPDATE",
        [_sha256(code), workspace_id],
    ).fetchone()
    if row is None:
        raise store.forbidden("no such invite to this workspace", "invite_invalid")
    invite_id, role, invited_by, accepted_at, revoked_at = row
    if accepted_at is not None:
        raise store.conflict("the invite has been used", "invite_used")
    if revoked_at is not None:
        raise store.forbidden("the invite was revoked", "invite_revoked")
    inviter = member(conn, workspace_id, invited_by, lock="SHARE")
    _unexpired(conn, invite_id)
    can(inviter, None, INVITE, Resource("workspace_invite", workspace_id, role=role)).require()
    who = assertion.principal
    principal_id = ensure_principal(conn, who.issuer, who.subject, who.display_name, who.email)
    made = add_member(conn, workspace_id, principal_id, role, actor=_actor(principal_id))
    # The last statement, after every wait (the invite's lock, the inviter's, the principal's
    # and the membership's inserts): the grant stands only if the invite is unexpired now.
    # Expired here, the refusal undoes the whole redemption (`_atomic`).
    used = conn.execute(
        "UPDATE sortyard.workspace_invite SET accepted_at = clock_timestamp(), accepted_by = %s"
        " WHERE id = %s AND expires_at > clock_timestamp() RETURNING 1",
        [principal_id, invite_id],
    ).fetchone()
    if used is None:
        raise store.forbidden("the invite has expired", "invite_expired")
    # The invitee's sign-in, too, is judged again by the wall clock after those waits: an
    # assertion accepted before them that expired during one grants nothing (401, as core's
    # own refusal of an expired assertion), and the refusal undoes the redemption.
    live = conn.execute("SELECT %s > clock_timestamp()", [assertion.expires_at]).fetchone()
    assert live is not None
    if not live[0]:
        raise ApiError(401, "Unauthorized", "the assertion has expired", "expired")
    return made


def _unexpired(conn: Conn, invite_id: str) -> None:
    """Refuse an invite expired by the wall clock as of now, read after its locks are held:
    never the transaction's start (now()), which a transaction begun before the deadline would
    still see after it, nor a clock read before a wait."""
    expired = conn.execute(
        "SELECT expires_at <= clock_timestamp() FROM sortyard.workspace_invite WHERE id = %s",
        [invite_id],
    ).fetchone()
    assert expired is not None
    if expired[0]:
        raise store.forbidden("the invite has expired", "invite_expired")


# --- the first owner (SY-DEC-028 (4).3, build entry 6's claim) -----------------------------

CLAIM_PREFIX = "syc_"
CLAIM_TTL = dt.timedelta(hours=24)
CLAIM_TTL_MAX = dt.timedelta(days=7)
#: Presentations by a sign-in that does not match the declaration, before the claim is spent.
CLAIM_ATTEMPTS = 5
#: Who declares a first owner: the operator running ``sortyard-api --declare-owner`` in the
#: installation (with the database's own credentials), recorded as the system.
DECLARER = {"kind": "system", "id": "sortyard-api-declare-owner"}


@dataclass(frozen=True)
class OwnerClaim:
    id: str
    workspace_id: str
    expires_at: dt.datetime
    #: Given once, to the operator, for the declared human; only its SHA-256 is stored.
    code: str = field(default="", repr=False)


@_atomic
def declare_owner(
    conn: Conn,
    workspace_id: str,
    issuer: str,
    *,
    email: str | None = None,
    subject: str | None = None,
    ttl: dt.timedelta = CLAIM_TTL,
) -> OwnerClaim:
    """Declare the first owner of a workspace that has none: an issuer and a verified email or
    an expected subject, and a single-use claim code for that human. The declared human holds
    nothing until they sign in: a matching sign-in claims the workspace by itself
    (`claim_owner_on_sign_in`), and the code stays an optional way to present it
    (`redeem_owner_claim`). A new declaration replaces an earlier unredeemed one of the same
    workspace."""
    issuer, email, subject = issuer.strip(), (email or "").strip(), (subject or "").strip()
    if not issuer:
        raise store.unprocessable("a first owner is declared with the issuer they sign in at")
    if not email and not subject:
        raise store.unprocessable("a first owner is declared by a verified email or a subject")
    if not dt.timedelta(0) < ttl <= CLAIM_TTL_MAX:
        raise store.unprocessable(f"a claim lives more than 0 and at most {CLAIM_TTL_MAX}")
    found = conn.execute(
        "SELECT 1 FROM sortyard.workspace WHERE id = %s", [workspace_id]
    ).fetchone()
    if found is None:
        raise store.not_found("workspace", workspace_id)
    if _owners(conn, workspace_id):
        raise store.conflict(
            f"workspace {workspace_id!r} already has an owner: invite further people instead",
            "owner_exists",
        )
    conn.execute(
        "DELETE FROM sortyard.owner_claim WHERE workspace_id = %s AND redeemed_at IS NULL",
        [workspace_id],
    )
    code = CLAIM_PREFIX + secrets.token_urlsafe(32)
    claim_id = f"owner-claim-{uuid.uuid4().hex}"
    row = conn.execute(
        "INSERT INTO sortyard.owner_claim"
        " (id, workspace_id, issuer, email, subject, code_sha256, expires_at)"
        " VALUES (%s, %s, %s, %s, %s, %s, now() + %s) RETURNING expires_at",
        [claim_id, workspace_id, issuer, email.lower() or None, subject or None,
         _sha256(code), ttl],
    ).fetchone()  # fmt: skip
    assert row is not None
    store.record(
        conn,
        workspace_id,
        DECLARER,
        "owner_claim",
        claim_id,
        action="create",
        transition="owner.declared",
        before=None,
        after={
            "id": claim_id,
            "issuer": issuer,
            "email": email.lower() or None,
            "subject": subject or None,
            "expires_at": _iso(row[0]),
        },
        channel="system",
    )
    return OwnerClaim(claim_id, workspace_id, row[0], code)


def _first_owner_lock(conn: Conn, workspace_id: str) -> None:
    """A transaction-scoped lock on the workspace's first-owner bootstrap (re-entrant)."""
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        ["sortyard.first_owner:" + workspace_id],
    )


def _owners(conn: Conn, workspace_id: str) -> list[str]:
    """The workspace's owners, their rows locked until the transaction ends. A workspace-level
    lock is taken first and held as long: with no owner there is no row to lock, so two first-
    owner declarations or claims of one workspace would otherwise both see none."""
    _first_owner_lock(conn, workspace_id)
    rows = conn.execute(
        "SELECT principal_id FROM sortyard.workspace_member"
        " WHERE workspace_id = %s AND role = 'owner' FOR UPDATE",
        [workspace_id],
    ).fetchall()
    return [r[0] for r in rows]


def _matches(claim: Any, assertion: Assertion) -> bool:
    """The sign-in is the declared human's: the declared issuer, and the declared subject if
    one was declared, else the declared email asserted as verified. Display name and an
    unverified email are hints only, never matched."""
    issuer, email, subject = claim
    who = assertion.principal
    if who.issuer != issuer:
        return False
    if subject is not None:
        return bool(who.subject == subject)
    return bool(
        who.email_verified is True
        and isinstance(who.email, str)
        and who.email.strip().lower() == email
    )


class _Undo(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason


def redeem_owner_claim(
    conn: Conn,
    workspace_id: str,
    code: str,
    assertion: Assertion,
    now: dt.datetime | None = None,
) -> Member | str:
    """`redeem_owner_claim_by_hash` with the code itself."""
    return redeem_owner_claim_by_hash(conn, workspace_id, _sha256(code), assertion, now)


def redeem_owner_claim_by_hash(
    conn: Conn,
    workspace_id: str,
    code_sha256: str,
    assertion: Assertion,
    now: dt.datetime | None = None,
    waiver: str | None = None,
) -> Member | str:
    """Make the signed-in human of ``assertion`` (second factor asserted, or refused by core)
    the first owner of ``workspace_id``, if they hold its claim code (given by its SHA-256: the
    browser sign-in keeps only that between its start and its callback) and match its declaration.
    Answers the new owner, or the reason it was refused: ``claim_invalid`` (no such claim
    here), ``claim_used``, ``claim_expired``, ``claim_spent`` (too many mismatched
    presentations), ``claim_mismatch`` (another account or issuer; counted as an attempt) or
    ``owner_exists``. A refusal grants nothing; a mismatch's attempt is written in the caller's
    transaction, which it is expected to commit (so the reason is answered, not raised).
    ``waiver`` is the configured adapter's waiver of the second factor (I114), if any."""
    _accepted(assertion, now, waiver)
    # The workspace's first-owner lock before the claim's row, in the order a declaration
    # takes them (`_owners`, then the earlier claims it deletes): no deadlock between the two.
    _first_owner_lock(conn, workspace_id)
    row = conn.execute(
        "SELECT id, issuer, email, subject, attempts, redeemed_at,"
        " expires_at <= clock_timestamp() FROM sortyard.owner_claim"
        " WHERE code_sha256 = %s AND workspace_id = %s FOR UPDATE",
        [code_sha256, workspace_id],
    ).fetchone()
    if row is None:
        return "claim_invalid"
    claim_id, issuer, email, subject, attempts, redeemed_at, expired = row
    if redeemed_at is not None:
        return "claim_used"
    if expired:
        return "claim_expired"
    if attempts >= CLAIM_ATTEMPTS:
        return "claim_spent"
    if not _matches((issuer, email, subject), assertion):
        conn.execute(
            "UPDATE sortyard.owner_claim SET attempts = attempts + 1 WHERE id = %s", [claim_id]
        )
        return "claim_mismatch"
    return _redeem(conn, workspace_id, claim_id, assertion, "code")


def _redeem(
    conn: Conn, workspace_id: str, claim_id: str, assertion: Assertion, via: str
) -> Member | str:
    """Grant the matched claim: the signed-in human becomes the workspace's first owner (an
    existing membership is promoted, not refused), the
    claim is marked redeemed (only if still unexpired by the wall clock) and the redemption is
    audited (``owner.claimed``, with ``via`` saying whether a code or the sign-in alone carried
    it). Answers the owner, or ``owner_exists`` / ``claim_expired`` with nothing granted."""
    try:
        with conn.transaction():
            if _owners(conn, workspace_id):
                raise _Undo("owner_exists")
            who = assertion.principal
            principal_id = ensure_principal(
                conn, who.issuer, who.subject, who.display_name, who.email
            )
            made = _make_owner(conn, workspace_id, principal_id)
            used = conn.execute(
                "UPDATE sortyard.owner_claim SET redeemed_at = clock_timestamp(),"
                " redeemed_by = %s WHERE id = %s AND expires_at > clock_timestamp() RETURNING 1",
                [principal_id, claim_id],
            ).fetchone()
            if used is None:
                raise _Undo("claim_expired")
            store.record(
                conn,
                workspace_id,
                _actor(principal_id),
                "owner_claim",
                claim_id,
                action="update",
                transition="owner.claimed",
                before={"id": claim_id, "redeemed": False},
                after={"id": claim_id, "redeemed": True, "principal_id": principal_id,
                       "via": via},
            )  # fmt: skip
            return made
    except _Undo as undo:
        return undo.reason


def _make_owner(conn: Conn, workspace_id: str, principal_id: str) -> Member:
    """The claimant as the workspace's owner: added, or, already a member (an ownerless
    workspace can have members), their membership promoted to owner, workspace-wide."""
    found = member(conn, workspace_id, principal_id, lock="UPDATE")
    if found is None:
        return add_member(conn, workspace_id, principal_id, OWNER, actor=_actor(principal_id))
    conn.execute(
        "UPDATE sortyard.workspace_member SET role = %s, project_scope = NULL"
        " WHERE workspace_id = %s AND principal_id = %s",
        [OWNER, workspace_id, principal_id],
    )
    made = Member(principal_id, workspace_id, OWNER, None)
    store.record(
        conn,
        workspace_id,
        _actor(principal_id),
        "workspace_member",
        principal_id,
        action="update",
        transition="member.role_changed",
        before=_member_doc(found),
        after=_member_doc(made),
    )
    return made


#: `claim_owner_on_sign_in`'s answer when the workspace waits for its declared owner and this
#: sign-in is another account: the console says so, never whose account it waits for.
OWNER_PENDING = "owner_pending"


def claim_owner_on_sign_in(
    conn: Conn,
    workspace_id: str,
    assertion: Assertion,
    now: dt.datetime | None = None,
    waiver: str | None = None,
) -> Member | str | None:
    """First-owner sign-in is one click (owner intent I111, amended 2026-12-06): a sign-in with
    no claim code that matches the workspace's pending declaration (`_matches`: the declared
    issuer and subject, or the declared email asserted verified) redeems it, audited as a code
    redemption is (``owner.claimed``, ``via: sign_in``). Only while the workspace has no owner,
    and only an unredeemed, unexpired claim that is not spent.

    Answers the new owner; or, with nothing granted, a reason the caller may show in place of
    ``not_a_member`` if the sign-in turns out to hold no membership: `OWNER_PENDING` (an open
    declaration for another account; no attempt is counted, so others signing in never spend
    it), ``claim_expired`` or ``claim_spent`` (this account's declaration can no longer be
    claimed); or None (no open declaration, or the workspace already has an owner)."""
    _accepted(assertion, now, waiver)
    if _owners(conn, workspace_id):
        return None
    row = conn.execute(
        "SELECT id, issuer, email, subject, attempts, expires_at <= clock_timestamp()"
        " FROM sortyard.owner_claim WHERE workspace_id = %s AND redeemed_at IS NULL"
        " ORDER BY created_at DESC LIMIT 1 FOR UPDATE",
        [workspace_id],
    ).fetchone()
    if row is None:
        return None
    claim_id, issuer, email, subject, attempts, expired = row
    if not _matches((issuer, email, subject), assertion):
        open_ = not expired and attempts < CLAIM_ATTEMPTS
        return OWNER_PENDING if open_ else None
    if expired:
        return "claim_expired"
    if attempts >= CLAIM_ATTEMPTS:
        return "claim_spent"
    return _redeem(conn, workspace_id, claim_id, assertion, "sign_in")


# --- acting identities --------------------------------------------------------------------


_IDENTITY = (
    "SELECT id, workspace_id, principal_id, kind, name, rights, revoked_at"
    " FROM sortyard.acting_identity"
)


#: Who makes and revokes an identity by ``sortyard-api --create-identity`` and
#: ``--revoke-identity``: the command, run by whoever holds the database, never the principal.
IDENTITY_CREATOR = {"kind": "system", "id": "sortyard-api-create-identity"}
IDENTITY_REVOKER = {"kind": "system", "id": "sortyard-api-revoke-identity"}


def _record_identity(
    conn: Conn,
    actor: Member,
    command: dict[str, str] | None,
    identity_id: str,
    *,
    action: str,
    transition: str,
    before: dict[str, Any] | None,
    after: dict[str, Any],
) -> None:
    """The paper trail of an identity's change: by its principal, or, made by ``command``, by
    that system actor on behalf of the principal, flagged break-glass (SY-DEC-028 (4).3)."""
    write = functools.partial(
        store.record,
        conn,
        actor.workspace_id,
        kind="acting_identity",
        oid=identity_id,
        action=action,
        transition=transition,
        before=before,
        after=after,
    )
    if command is None:
        write(actor=_actor(actor.principal_id))
        return
    with store.caller(command, {"kind": "principal", "id": actor.principal_id}, break_glass=True):
        write(actor=command, channel="system")


def _identity(row: Any) -> ActingIdentity:
    return ActingIdentity(row[0], row[1], row[2], row[3], row[4], frozenset(row[5]), row[6])


def _issuing(conn: Conn, actor: Member) -> Member:
    """The acting member as stored now, for issuing it a session or an acting identity: its
    row is rewritten (unchanged), not only locked. A removal that already holds the row makes
    this wait and then find no member (or, under Repeatable Read, fail to serialize); one whose
    snapshot predates this issuance's commit fails to serialize on the rewritten row instead of
    deleting the membership without seeing, and so without revoking, what was issued. A locked
    read alone would leave that second case open: a lock leaves no row version a later
    snapshot's update can conflict with."""
    row = conn.execute(
        "UPDATE sortyard.workspace_member SET role = role"
        " WHERE workspace_id = %s AND principal_id = %s RETURNING role, project_scope",
        [actor.workspace_id, actor.principal_id],
    ).fetchone()
    if row is None:
        raise store.forbidden("the principal is not a member of this workspace", "not_a_member")
    return Member(actor.principal_id, actor.workspace_id, row[0], row[1])


@_atomic
def create_identity(
    conn: Conn,
    actor: Member,
    kind: str,
    name: str,
    rights: Iterable[str],
    *,
    command: dict[str, str] | None = None,
) -> ActingIdentity:
    """An acting identity of ``actor``'s principal. Its rights must be a subset of the
    principal's: a wider set is refused, never clipped silently. ``command`` is the system
    actor that makes it for the principal, when the principal does not (`_record_identity`)."""
    actor = _issuing(conn, actor)
    wanted = frozenset(rights)
    unknown = sorted(wanted - set(ACTIONS))
    if unknown:
        raise store.unprocessable(f"no such rights: {', '.join(unknown)}")
    wider = sorted(wanted - actor.rights)
    if wider:
        raise store.forbidden(
            f"an acting identity never exceeds its principal: role {actor.role!r} does not hold "
            f"{', '.join(wider)}",
            "widening",
        )
    if not kind or not name:
        raise store.unprocessable("an acting identity has a kind and a name")
    made = ActingIdentity(
        f"identity-{uuid.uuid4().hex}", actor.workspace_id, actor.principal_id, kind, name, wanted
    )
    inserted = conn.execute(
        "INSERT INTO sortyard.acting_identity (id, workspace_id, principal_id, kind, name, rights)"
        " VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING 1",
        [made.id, made.workspace_id, made.principal_id, kind, name, sorted(wanted)],
    ).fetchone()
    if inserted is None:
        raise store.conflict(f"the principal already has an identity named {name!r}", "exists")
    _record_identity(
        conn,
        actor,
        command,
        made.id,
        action="create",
        transition="identity.created",
        before=None,
        after=made.body(),
    )
    return made


def get_identity(conn: Conn, workspace_id: str, identity_id: str) -> ActingIdentity | None:
    row = conn.execute(
        _IDENTITY + " WHERE workspace_id = %s AND id = %s", [workspace_id, identity_id]
    ).fetchone()
    return None if row is None else _identity(row)


def create_identity_by_command(
    conn: Conn, principal_id: str, kind: str, name: str, rights: Iterable[str]
) -> ActingIdentity:
    """``sortyard-api --create-identity``: `create_identity` for a principal named by id alone,
    in the workspace it is a member of. A member of several is refused: nothing names which."""
    rows = conn.execute(
        "SELECT workspace_id FROM sortyard.workspace_member WHERE principal_id = %s"
        " ORDER BY workspace_id",
        [principal_id],
    ).fetchall()
    if not rows:
        raise store.not_found("member", principal_id)
    if len(rows) > 1:
        raise store.conflict(
            f"principal {principal_id!r} is a member of several workspaces "
            f"({', '.join(r[0] for r in rows)}): which one the identity is for is not known",
            "ambiguous_workspace",
        )
    actor = member(conn, rows[0][0], principal_id)
    if actor is None:
        raise store.not_found("member", principal_id)
    return create_identity(conn, actor, kind, name, rights, command=IDENTITY_CREATOR)


def revoke_identity_by_command(conn: Conn, identity_id: str) -> ActingIdentity:
    """``sortyard-api --revoke-identity``: `revoke_identity` for the identity's own principal.
    One already revoked (as its principal's removal does) is left as it is."""
    row = conn.execute(_IDENTITY + " WHERE id = %s", [identity_id]).fetchone()
    if row is None:
        raise store.not_found("acting identity", identity_id)
    found = _identity(row)
    if found.revoked_at is not None:
        return found
    actor = member(conn, found.workspace_id, found.principal_id)
    if actor is None:
        raise store.forbidden("the principal is not a member of this workspace", "not_a_member")
    return revoke_identity(conn, actor, identity_id, command=IDENTITY_REVOKER)


def identities(conn: Conn, workspace_id: str, principal_id: str) -> list[ActingIdentity]:
    rows = conn.execute(
        _IDENTITY + " WHERE workspace_id = %s AND principal_id = %s ORDER BY created_at, id",
        [workspace_id, principal_id],
    ).fetchall()
    return [_identity(r) for r in rows]


@_atomic
def revoke_identity(
    conn: Conn, actor: Member, identity_id: str, *, command: dict[str, str] | None = None
) -> ActingIdentity:
    """Revoke one of the actor's own acting identities (removal revokes them all). ``command``
    is the system actor that does it for the principal, as for `create_identity`."""
    actor = _current(conn, actor)
    row = conn.execute(
        _IDENTITY + " WHERE workspace_id = %s AND id = %s FOR UPDATE",
        [actor.workspace_id, identity_id],
    ).fetchone()
    found = None if row is None else _identity(row)
    if found is None or found.principal_id != actor.principal_id:
        raise store.not_found("acting identity", identity_id)
    if found.revoked_at is not None:
        return found
    row = conn.execute(
        "UPDATE sortyard.acting_identity SET revoked_at = now() WHERE id = %s RETURNING revoked_at",
        [identity_id],
    ).fetchone()
    assert row is not None
    revoked = ActingIdentity(
        found.id,
        found.workspace_id,
        found.principal_id,
        found.kind,
        found.name,
        found.rights,
        row[0],
    )
    _record_identity(
        conn,
        actor,
        command,
        identity_id,
        action="update",
        transition="identity.revoked",
        before=found.body(),
        after=revoked.body(),
    )
    return revoked


# --- sessions -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Session:
    """A session. `second_factor_at` and `second_factor_at_source` are when its second factor
    was presented and how that was known (`sortyard.auth.stepup`; null for a session from
    before migration 0048 or under the I114 waiver: never fresh)."""

    id: str
    member: Member
    expires_at: dt.datetime
    token: str = field(default="", repr=False)
    second_factor_at: dt.datetime | None = None
    second_factor_at_source: str | None = None


@_atomic
def start_session(
    conn: Conn,
    workspace_id: str,
    assertion: Assertion,
    ttl: dt.timedelta = SESSION_TTL,
    now: dt.datetime | None = None,
    waiver: str | None = None,
) -> Session:
    """A session in ``workspace_id`` for the human ``assertion`` names: only from an assertion
    core accepts (second factor asserted, or waived by the deployer's evidence rule, which the
    session records; ``waiver`` is the configured adapter's, I114) and still unexpired, by the
    wall clock, as the session is written, and only for a member. It lasts ``ttl`` from then,
    whenever the assertion itself ends."""
    _accepted(assertion, now, waiver)
    who = assertion.principal
    principal_id = ensure_principal(conn, who.issuer, who.subject, who.display_name, who.email)
    # Rewritten and locked until the session is written: a removal waits for it (and then
    # revokes it), lands first and the principal is no longer found, or, begun before this
    # commits, fails to serialize rather than miss the session (`_issuing`).
    found = _issuing(conn, Member(principal_id, workspace_id, VIEWER))
    token = SESSION_PREFIX + secrets.token_urlsafe(32)
    session_id = f"{SESSION_ID_PREFIX}{uuid.uuid4().hex}"
    factor = assertion.second_factor
    asserted = factor.asserted is True
    # A waived session records no source: it never passes a step-up check.
    at = factor.at if asserted else None
    source = factor.at_source if asserted and factor.at_source in AT_SOURCES else None
    # The issuer's factor time is kept as it is. One later than the database's clock (by any
    # amount, no skew) is recorded without a source: future-dated evidence never makes a
    # session pass a step-up check (it would become fresh later and stay so past its window).
    # The assertion is judged again by the write itself, by the wall clock, after every wait
    # (the row locks above, the table's own): one that expired during a wait starts nothing.
    # The session's end counts from that same moment. The workspace's row is locked first, as
    # the insert's foreign key would lock it only after that judgement.
    conn.execute("SELECT 1 FROM sortyard.workspace WHERE id = %s FOR KEY SHARE", [workspace_id])
    stored = conn.execute(
        "INSERT INTO sortyard.principal_session"
        " (id, workspace_id, principal_id, token_sha256, expires_at,"
        " second_factor_asserted, second_factor_waiver, second_factor_at,"
        " second_factor_at_source)"
        " SELECT %(id)s::text, %(workspace)s::text, %(principal)s::text, %(token)s::text,"
        " clock_timestamp() + %(ttl)s::interval, %(asserted)s::boolean, %(waiver)s::text,"
        " %(at)s::timestamptz, CASE WHEN %(at)s::timestamptz IS NULL"
        "  OR %(at)s::timestamptz <= clock_timestamp() THEN %(source)s::text END"
        " WHERE %(until)s::timestamptz > clock_timestamp()"
        " RETURNING second_factor_at, second_factor_at_source, expires_at",
        {
            "id": session_id,
            "workspace": workspace_id,
            "principal": principal_id,
            "token": _sha256(token),
            "ttl": ttl,
            "until": assertion.expires_at,
            "asserted": asserted,
            "waiver": None if asserted else factor.waived,
            "at": at,
            "source": source,
        },
    ).fetchone()
    if stored is None:
        raise ApiError(401, "Unauthorized", "the assertion has expired", "expired")
    return Session(session_id, found, stored[2], token, stored[0], stored[1])


# A session's factor evidence as read: none unless its second factor was asserted (a waived
# session, I114, never carries any, whatever its row holds).
_FACTOR_EVIDENCE = (
    "CASE WHEN s.second_factor_asserted AND s.second_factor_waiver IS NULL"
    " THEN s.second_factor_at END,"
    " CASE WHEN s.second_factor_asserted AND s.second_factor_waiver IS NULL"
    " THEN s.second_factor_at_source END"
)


def record_step_up(
    conn: Conn,
    session_id: str,
    principal_id: str,
    assertion: Assertion,
    max_age: dt.timedelta,
) -> Session | None:
    """A step-up re-authentication lands on the live session it stepped up: its second
    factor's time and source become the assertion's (its token unchanged), only when the
    session is still live, holds an asserted second factor (never one under the I114 waiver)
    and the assertion names its principal. None, and nothing written, otherwise. The caller
    has accepted the assertion as step-up evidence (`sortyard.auth.session.accept_step_up`).

    The factor's age is checked again once the session's row lock is held, against the
    database's clock at the write: a factor older than `max_age` by then, or later than that
    clock by any amount (no skew), is not written (None). The issuer's time is written as it
    is, and the newest factor evidence is kept: a callback landing after a later one leaves
    it in place."""
    factor = assertion.second_factor
    who = assertion.principal
    if factor.asserted is not True or factor.at_source != "factor" or factor.at is None:
        return None
    locked = conn.execute(
        "SELECT s.id FROM sortyard.principal_session s JOIN sortyard.principal p"
        " ON p.id = s.principal_id"
        " WHERE s.id = %(id)s AND s.principal_id = %(principal)s"
        " AND p.issuer = %(issuer)s AND p.subject = %(subject)s"
        " AND s.second_factor_asserted AND s.second_factor_waiver IS NULL"
        " AND s.revoked_at IS NULL AND s.expires_at > clock_timestamp()"
        " FOR UPDATE OF s",
        {"id": session_id, "principal": principal_id, "issuer": who.issuer, "subject": who.subject},
    ).fetchone()
    if locked is None:
        return None
    # Under the lock, immediately before the write: still fresh by the database's clock.
    row = conn.execute(
        "UPDATE sortyard.principal_session s SET"
        " second_factor_at = CASE WHEN s.second_factor_at_source = 'factor'"
        "  AND s.second_factor_at >= %(at)s THEN s.second_factor_at ELSE %(at)s END,"
        " second_factor_at_source = 'factor'"
        " WHERE s.id = %(id)s"
        " AND %(at)s::timestamptz >= clock_timestamp() - %(max_age)s"
        " AND %(at)s::timestamptz <= clock_timestamp()"
        " RETURNING s.id",
        {"at": factor.at, "id": session_id, "max_age": max_age},
    ).fetchone()
    if row is None:
        return None
    return session_by_id(conn, session_id)


def session_by_id(conn: Conn, session_id: str) -> Session | None:
    """A live session by its id (no token), with its member, or None."""
    row = conn.execute(
        "SELECT m.principal_id, m.workspace_id, m.role, m.project_scope, s.expires_at, s.id,"
        f" {_FACTOR_EVIDENCE}"
        " FROM sortyard.principal_session s JOIN sortyard.workspace_member m"
        " ON m.workspace_id = s.workspace_id AND m.principal_id = s.principal_id"
        " WHERE s.id = %s AND s.revoked_at IS NULL AND s.expires_at > clock_timestamp()"
        " AND (s.second_factor_asserted OR s.second_factor_waiver IS NOT NULL)",
        [session_id],
    ).fetchone()
    if row is None:
        return None
    return Session(row[5], Member(row[0], row[1], row[2], row[3]), row[4], "", row[6], row[7])


@_atomic
def authenticate_session(conn: Conn, token: str) -> Member | None:
    """The member a session token stands for now, or None (`live_session`)."""
    found = live_session(conn, token)
    return None if found is None else found.member


@_atomic
def live_session(conn: Conn, token: str, *, lock: str = "SHARE") -> Session | None:
    """The member a session token stands for now, or None: unknown, expired, revoked, or its
    principal no longer a member, or begun with no second factor asserted and no waiver recorded
    (the session cutover, SY-DEC-028 build entry 8; a session under the I114 waiver is accepted).
    The role is read at each check, never cached in the token.
    The session and membership rows are read locked, so as stored now, not as a snapshot: under
    Read Committed a sign-out or removal committed since the snapshot is seen, and under
    Repeatable Read the read fails to serialize rather than trust the stale rows. Expiry is
    judged by the wall clock (clock_timestamp()) read once those locks are held, never by the
    transaction's start (now()) nor by a clock read before waiting on a lock: a check begun
    before the deadline that waits past it finds the session expired.

    Locks are taken membership first, then session: the order a removal (`remove_member`) and
    an issuance (`start_session`) take them in, so a check overlapping either waits on it, never
    deadlocks with it. The session's membership is found unlocked, locked, then the session and
    membership are read again locked, as stored now. ``lock`` is the session row's: ``UPDATE``
    for a caller that then writes it (two that shared it first would deadlock)."""
    found = conn.execute(
        "SELECT workspace_id, principal_id FROM sortyard.principal_session WHERE token_sha256 = %s",
        [_sha256(token)],
    ).fetchone()
    if found is None:
        return None
    conn.execute(
        "SELECT 1 FROM sortyard.workspace_member"
        " WHERE workspace_id = %s AND principal_id = %s FOR SHARE",
        [found[0], found[1]],
    )
    row = conn.execute(
        "SELECT m.principal_id, m.workspace_id, m.role, m.project_scope, s.expires_at, s.id,"
        f" {_FACTOR_EVIDENCE}"
        " FROM sortyard.principal_session s JOIN sortyard.workspace_member m"
        " ON m.workspace_id = s.workspace_id AND m.principal_id = s.principal_id"
        " WHERE s.token_sha256 = %s AND s.revoked_at IS NULL"
        " AND (s.second_factor_asserted OR s.second_factor_waiver IS NOT NULL)"
        f" FOR SHARE OF m FOR {lock} OF s",
        [_sha256(token)],
    ).fetchone()
    if row is None:
        return None
    live = conn.execute("SELECT %s > clock_timestamp()", [row[4]]).fetchone()
    assert live is not None
    if not live[0]:
        return None
    return Session(row[5], Member(row[0], row[1], row[2], row[3]), row[4], "", row[6], row[7])


@_atomic
def extend_session(
    conn: Conn, token: str, principal_id: str, ttl: dt.timedelta = SESSION_TTL
) -> Session | None:
    """The live session of ``token``, now ending ``ttl`` from now: the same session and token,
    its second-factor record as it was. None, and nothing written, when the session is not live
    (`live_session`: one that ended or was revoked is never revived) or is not
    ``principal_id``'s. It never shortens a session. The write judges the end again, by the wall
    clock: it may itself have waited (for a lock on the table) past the end read before it."""
    found = live_session(conn, token, lock="UPDATE")
    if found is None or found.member.principal_id != principal_id:
        return None
    row = conn.execute(
        "UPDATE sortyard.principal_session"
        " SET expires_at = greatest(expires_at, clock_timestamp() + %s)"
        " WHERE id = %s AND expires_at > clock_timestamp() RETURNING expires_at",
        [ttl, found.id],
    ).fetchone()
    if row is None:
        return None
    return replace(found, expires_at=row[0], token=token)


def revoke_session(conn: Conn, token: str) -> bool:
    """Sign out: the session ends now. True if a live session was revoked."""
    row = conn.execute(
        "UPDATE sortyard.principal_session SET revoked_at = now()"
        " WHERE token_sha256 = %s AND revoked_at IS NULL RETURNING 1",
        [_sha256(token)],
    ).fetchone()
    return row is not None
