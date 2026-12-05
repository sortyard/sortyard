"""Acceptance (SY-DEC-028 build entry 3, sy-principals-acting-identities): principals, acting
identities and workspaces.

An identity never exceeds its principal; widening is refused; removal revokes sessions and
identities; an invite cannot grant above the inviter; the last owner is kept; and every cell of
the (2).4 permissions table except the credential rows (build entry 4's) is held to `can`.

The first half is `can` alone and needs nothing; the second runs the store operations on a
fresh migrated Postgres (tests/pg.py).
"""

from __future__ import annotations

import datetime as dt
import functools
from collections.abc import Iterator
from typing import Any

import psycopg
import psycopg.conninfo
import pytest
from psycopg.types.json import Jsonb

from sortyard import principals as p
from sortyard.api.store import ApiError
from sortyard.auth.ports import Assertion, Principal, SecondFactor
from sortyard.principals import ActingIdentity, Member, Resource, can
from tests.pg import migrated_database, requires_postgres

WS = "ws-a"
OTHER_WS = "ws-b"


def m(role: str, pid: str | None = None, scope: str | None = None) -> Member:
    return Member(pid or f"principal-{role}", WS, role, scope)


def ident(owner: Member, *rights: str, revoked: bool = False) -> ActingIdentity:
    return ActingIdentity(
        f"identity-of-{owner.principal_id}",
        owner.workspace_id,
        owner.principal_id,
        "twin",
        "twin",
        frozenset(rights),
        dt.datetime.now(dt.UTC) if revoked else None,
    )


# --- the (2).4 table, cell by cell (credential rows: build entry 4) -------------------------

INVITE_CELLS = {
    "owner": {"owner", "admin", "member", "viewer"},
    "admin": {"admin", "member", "viewer"},
    "member": set(),
    "viewer": set(),
}


@pytest.mark.parametrize("inviter", p.ROLES)
@pytest.mark.parametrize("role", p.ROLES)
def test_invite_cells(inviter: str, role: str) -> None:
    allowed = role in INVITE_CELLS[inviter]
    decision = can(m(inviter), None, p.INVITE, Resource(role=role))
    assert bool(decision) is allowed, decision
    if not allowed and inviter in ("owner", "admin"):
        assert decision.reason == "above_inviter"


def _change_allowed(changer: str, src: str, dst: str) -> bool:
    if changer == "owner":
        return True
    if changer == "admin":
        return {src, dst} <= {"member", "viewer"}
    return False


@pytest.mark.parametrize("changer", p.ROLES)
@pytest.mark.parametrize("src", p.ROLES)
@pytest.mark.parametrize("dst", p.ROLES)
def test_change_role_cells(changer: str, src: str, dst: str) -> None:
    decision = can(m(changer), None, p.CHANGE_ROLE, Resource(role=dst, current_role=src))
    assert bool(decision) is _change_allowed(changer, src, dst), decision
    if changer != "owner" and decision:
        # Never a move above the changer's own role.
        assert p.RANK[dst] <= p.RANK[changer]


@pytest.mark.parametrize("remover", p.ROLES)
@pytest.mark.parametrize("target", p.ROLES)
def test_remove_cells(remover: str, target: str) -> None:
    expected = remover == "owner" or (remover == "admin" and target in ("member", "viewer"))
    assert bool(can(m(remover), None, p.REMOVE, Resource(current_role=target))) is expected


@pytest.mark.parametrize(
    ("action", "roles"),
    [(p.START_STAGE, {"owner", "admin", "member"}), (p.VIEW, set(p.ROLES))],
)
def test_start_stage_and_view_cells(action: str, roles: set[str]) -> None:
    for role in p.ROLES:
        assert bool(can(m(role), None, action)) is (role in roles), (action, role)


def test_last_owner_cannot_be_demoted_or_removed() -> None:
    owner = m("owner")
    last = Resource(role="admin", current_role="owner", last_owner=True)
    assert can(owner, None, p.CHANGE_ROLE, last).reason == "last_owner"
    assert can(owner, None, p.REMOVE, Resource(current_role="owner", last_owner=True)).reason == (
        "last_owner"
    )
    # Re-asserting the last owner's own role is not a demotion.
    same = Resource(role="owner", current_role="owner", last_owner=True)
    assert can(owner, None, p.CHANGE_ROLE, same)


# --- narrowing ------------------------------------------------------------------------------


@pytest.mark.parametrize("role", p.ROLES)
def test_an_identity_never_exceeds_its_principal(role: str) -> None:
    principal = m(role)
    everything = ident(principal, *p.ACTIONS)
    assert p.effective_rights(principal, everything) == principal.rights
    for action in p.ACTIONS:
        if action not in principal.rights:
            assert not can(principal, everything, action, _resource_for(action, principal))


def _resource_for(action: str, who: Member) -> Resource:
    return Resource(role="viewer", current_role="viewer", owner_id=who.principal_id)


def test_an_identity_narrows_and_follows_its_principal_s_loss() -> None:
    admin = m("admin", "principal-x")
    twin = ident(admin, p.VIEW, p.START_STAGE, p.INVITE)
    assert can(admin, twin, p.START_STAGE)
    assert can(admin, None, p.SHARED_CREDENTIAL_WRITE)
    assert can(admin, twin, p.SHARED_CREDENTIAL_WRITE).reason == "narrowed"
    # The principal is demoted to viewer: the twin loses start and invite at once.
    demoted = m("viewer", "principal-x")
    assert p.effective_rights(demoted, twin) == {p.VIEW}
    assert not can(demoted, twin, p.START_STAGE)
    assert not can(demoted, twin, p.INVITE, Resource(role="viewer"))


def test_an_identity_acts_only_for_its_own_live_principal() -> None:
    admin = m("admin")
    other = m("admin", "principal-other")
    twin = ident(admin, p.VIEW)
    assert can(other, twin, p.VIEW).reason == "identity"
    assert can(admin, ident(admin, p.VIEW, revoked=True), p.VIEW).reason == "identity_revoked"
    assert can(None, None, p.VIEW).reason == "not_a_member"
    assert can(admin, None, p.VIEW, Resource(workspace_id=OTHER_WS)).reason == "workspace"


def test_an_identity_invite_is_bounded_by_the_principal() -> None:
    admin = m("admin")
    twin = ident(admin, p.INVITE, p.VIEW)
    assert can(admin, twin, p.INVITE, Resource(role="member"))
    assert can(admin, twin, p.INVITE, Resource(role="owner")).reason == "above_inviter"


def test_project_scope_is_kept_never_lifted() -> None:
    scoped = m("owner", scope="proj-a")
    assert can(scoped, None, p.START_STAGE, Resource(project_id="proj-a"))
    assert can(scoped, None, p.START_STAGE, Resource(project_id="proj-b")).reason == (
        "out_of_scope"
    )
    assert can(scoped, None, p.START_STAGE).reason == "out_of_scope"
    assert can(scoped, None, p.VIEW, Resource(project_id="proj-b"))


def test_an_unknown_action_is_refused() -> None:
    assert can(m("owner"), None, "everything").reason == "unknown_action"


# --- the store, on Postgres ---------------------------------------------------------------


def assertion(subject: str, *, factor: bool = True, issuer: str = "https://idp.test/") -> Assertion:
    now = dt.datetime.now(dt.UTC)
    return Assertion(
        principal=Principal(issuer=issuer, subject=subject, email=f"{subject}@example.test"),
        second_factor=SecondFactor(
            asserted=factor, method="otp" if factor else None, at=now, source="claim"
        ),
        issued_at=now,
        expires_at=now + dt.timedelta(hours=1),
    )


INSTALLATION = {
    "id": "inst-test",
    "cluster": {"name": "kind"},
    "namespaces": {"control_plane": "sortyard", "workers": "sortyard-jobs"},
    "storage": {"storage_class": "standard"},
    "ingress": {"host": "sortyard.invalid"},
    "auth_provider": {"kind": "oidc", "issuer": "https://auth.invalid/", "client_id": "c"},
}


@pytest.fixture
def conn() -> Iterator[psycopg.Connection[Any]]:
    for db in migrated_database():
        opener = functools.partial(psycopg.connect, psycopg.conninfo.make_conninfo(dbname=db.name))
        with opener(autocommit=True) as c:
            c.execute("INSERT INTO sortyard.installation (doc) VALUES (%s)", [Jsonb(INSTALLATION)])
            for ws in (WS, OTHER_WS):
                doc = {"id": ws, "installation_id": "inst-test", "name": ws, "slug": ws}
                c.execute("INSERT INTO sortyard.workspace (doc) VALUES (%s)", [Jsonb(doc)])
            yield c


def owner_of(conn: psycopg.Connection[Any], subject: str = "olivia") -> Member:
    pid = p.ensure_principal(conn, "https://idp.test/", subject)
    return p.add_member(conn, WS, pid, "owner", actor={"kind": "system", "id": "bootstrap"})


def join(conn: psycopg.Connection[Any], inviter: Member, subject: str, role: str) -> Member:
    invite = p.create_invite(conn, inviter, None, role)
    return p.accept_invite(conn, invite.code, assertion(subject))


class refused:
    """Expect the block to be refused with ``reason`` (the problem's reason_code)."""

    def __init__(self, reason: str) -> None:
        self.reason = reason

    def __enter__(self) -> None:
        return None

    def __exit__(self, kind: Any, error: Any, tb: Any) -> bool:
        assert isinstance(error, ApiError), f"expected a refusal {self.reason!r}, got {error!r}"
        assert error.reason_code == self.reason, (error.reason_code, error.detail)
        return True


@requires_postgres
def test_an_invite_is_single_use_role_carrying_and_needs_a_second_factor(
    conn: psycopg.Connection[Any],
) -> None:
    owner = owner_of(conn)
    invite = p.create_invite(conn, owner, None, "member")
    with refused("second_factor_missing"):
        p.accept_invite(conn, invite.code, assertion("mia", factor=False))
    joined = p.accept_invite(conn, invite.code, assertion("mia"))
    assert joined.role == "member"
    assert p.member(conn, WS, joined.principal_id) == joined
    with refused("invite_used"):
        p.accept_invite(conn, invite.code, assertion("someone-else"))
    with refused("invite_invalid"):
        p.accept_invite(conn, "syi_not-a-code", assertion("someone-else"))
    # The code itself is not stored, only its hash.
    stored = conn.execute("SELECT code_sha256 FROM sortyard.workspace_invite").fetchone()
    assert stored is not None and invite.code not in stored[0]
    # Each step left its paper trail.
    trail = conn.execute(
        "SELECT doc->'transition'->>'name' FROM sortyard.event ORDER BY seq"
    ).fetchall()
    assert [r[0] for r in trail] == ["member.added", "invite.created", "member.added"]


@requires_postgres
def test_an_expired_invite_is_refused(conn: psycopg.Connection[Any]) -> None:
    owner = owner_of(conn)
    invite = p.create_invite(conn, owner, None, "viewer", ttl=dt.timedelta(seconds=1))
    conn.execute(
        "UPDATE sortyard.workspace_invite SET created_at = now() - interval '2 days',"
        " expires_at = now() - interval '1 day'"
    )
    with refused("invite_expired"):
        p.accept_invite(conn, invite.code, assertion("late"))
    with refused("invalid"):
        p.create_invite(conn, owner, None, "viewer", ttl=dt.timedelta(days=31))


@requires_postgres
def test_an_invite_cannot_grant_above_the_inviter(conn: psycopg.Connection[Any]) -> None:
    owner = owner_of(conn)
    admin = join(conn, owner, "ada", "admin")
    member = join(conn, owner, "mia", "member")
    with refused("above_inviter"):
        p.create_invite(conn, admin, None, "owner")
    with refused("role"):
        p.create_invite(conn, member, None, "viewer")
    assert p.create_invite(conn, admin, None, "admin").role == "admin"
    # Checked again when the invite is redeemed: an inviter demoted since cannot grant it.
    pending = p.create_invite(conn, admin, None, "admin")
    p.change_role(conn, owner, None, admin.principal_id, "member")
    with refused("role"):
        p.accept_invite(conn, pending.code, assertion("too-late"))
    assert conn.execute("SELECT count(*) FROM sortyard.workspace_member").fetchone() == (3,)


@requires_postgres
def test_an_identity_never_exceeds_its_principal_and_widening_is_refused(
    conn: psycopg.Connection[Any],
) -> None:
    owner = owner_of(conn)
    member = join(conn, owner, "mia", "member")
    with refused("widening"):
        p.create_identity(conn, member, "twin", "mia-twin", {p.VIEW, p.INVITE})
    assert p.identities(conn, WS, member.principal_id) == []
    with refused("invalid"):
        p.create_identity(conn, member, "twin", "mia-twin", {"root"})
    twin = p.create_identity(conn, member, "twin", "mia-twin", {p.VIEW, p.START_STAGE})
    assert p.get_identity(conn, WS, twin.id) == twin
    assert can(member, twin, p.START_STAGE)
    # Demoted to viewer: the identity's stored rights stay, its effective rights shrink.
    viewer = p.change_role(conn, owner, None, member.principal_id, "viewer")
    stored = p.get_identity(conn, WS, twin.id)
    assert stored is not None and stored.rights == {p.VIEW, p.START_STAGE}
    assert p.effective_rights(viewer, stored) == {p.VIEW}
    assert not can(viewer, stored, p.START_STAGE)
    # An identity acting for its principal cannot invite above it either.
    owner_twin = p.create_identity(conn, owner, "agent", "olivia-agent", {p.INVITE})
    admin = join(conn, owner, "ada", "admin")
    admin_twin = p.create_identity(conn, admin, "agent", "ada-agent", {p.INVITE})
    assert p.create_invite(conn, owner, owner_twin, "owner").role == "owner"
    with refused("above_inviter"):
        p.create_invite(conn, admin, admin_twin, "owner")
    revoked = p.revoke_identity(conn, admin, admin_twin.id)
    with refused("identity_revoked"):
        p.create_invite(conn, admin, revoked, "viewer")


@requires_postgres
def test_removal_revokes_sessions_and_identities(conn: psycopg.Connection[Any]) -> None:
    owner = owner_of(conn)
    member = join(conn, owner, "mia", "member")
    session = p.start_session(conn, WS, assertion("mia"))
    assert p.authenticate_session(conn, session.token) == member
    twin = p.create_identity(conn, member, "twin", "mia-twin", {p.VIEW})
    removal = p.remove_member(conn, owner, None, member.principal_id)
    assert (removal.sessions_revoked, removal.identities_revoked) == (1, 1)
    assert p.member(conn, WS, member.principal_id) is None
    assert p.authenticate_session(conn, session.token) is None
    gone = p.get_identity(conn, WS, twin.id)
    assert gone is not None and gone.revoked_at is not None
    assert p.effective_rights(None, gone) == frozenset()
    # A removed principal cannot sign in to the workspace again.
    with refused("not_a_member"):
        p.start_session(conn, WS, assertion("mia"))
    with refused("not_a_member"):
        p.create_identity(conn, member, "twin", "again", {p.VIEW})


@requires_postgres
def test_a_session_needs_a_second_factor_and_reads_the_role_now(
    conn: psycopg.Connection[Any],
) -> None:
    owner = owner_of(conn)
    member = join(conn, owner, "mia", "member")
    with refused("second_factor_missing"):
        p.start_session(conn, WS, assertion("mia", factor=False))
    session = p.start_session(conn, WS, assertion("mia"))
    p.change_role(conn, owner, None, member.principal_id, "viewer")
    found = p.authenticate_session(conn, session.token)
    assert found is not None and found.role == "viewer"
    assert p.revoke_session(conn, session.token)
    assert p.authenticate_session(conn, session.token) is None
    # A stranger with a second factor is still not a member.
    with refused("not_a_member"):
        p.start_session(conn, WS, assertion("stranger"))


@requires_postgres
def test_the_last_owner_is_kept(conn: psycopg.Connection[Any]) -> None:
    owner = owner_of(conn)
    with refused("last_owner"):
        p.change_role(conn, owner, None, owner.principal_id, "admin")
    with refused("last_owner"):
        p.remove_member(conn, owner, None, owner.principal_id)
    second = join(conn, owner, "otto", "owner")
    # With two owners one may step down; then the other is the last again.
    p.change_role(conn, second, None, owner.principal_id, "admin")
    with refused("last_owner"):
        p.remove_member(conn, second, None, second.principal_id)
    owners = conn.execute(
        "SELECT principal_id FROM sortyard.workspace_member WHERE role = 'owner'"
    ).fetchall()
    assert owners == [(second.principal_id,)]


@requires_postgres
def test_an_admin_changes_roles_only_between_member_and_viewer(
    conn: psycopg.Connection[Any],
) -> None:
    owner = owner_of(conn)
    admin = join(conn, owner, "ada", "admin")
    other_admin = join(conn, owner, "abe", "admin")
    member = join(conn, owner, "mia", "member")
    assert p.change_role(conn, admin, None, member.principal_id, "viewer").role == "viewer"
    assert p.change_role(conn, admin, None, member.principal_id, "member").role == "member"
    for target, role in (
        (member.principal_id, "admin"),
        (other_admin.principal_id, "member"),
        (owner.principal_id, "member"),
    ):
        with refused("above_changer"):
            p.change_role(conn, admin, None, target, role)
    with refused("above_changer"):
        p.remove_member(conn, admin, None, other_admin.principal_id)
    with refused("role"):
        p.change_role(conn, member, None, member.principal_id, "admin")
    # The acting role is the stored one: a demoted admin's stale object grants nothing.
    p.change_role(conn, owner, None, admin.principal_id, "viewer")
    with refused("role"):
        p.change_role(conn, admin, None, member.principal_id, "viewer")


@requires_postgres
def test_a_system_principal_holds_no_role(conn: psycopg.Connection[Any]) -> None:
    conn.execute(
        "INSERT INTO sortyard.principal (id, issuer, subject, kind)"
        " VALUES ('system-ws-a', 'sortyard:system', 'ws-a', 'system')"
    )
    with refused("system"):
        p.add_member(conn, WS, "system-ws-a", "owner", actor={"kind": "system", "id": "x"})
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(
            "INSERT INTO sortyard.workspace_member (workspace_id, principal_id, principal_kind,"
            " role) VALUES ('ws-a', 'system-ws-a', 'system', 'owner')"
        )
