"""Acceptance (SY-DEC-028 build entry 3, sy-principals-acting-identities): principals, acting
identities and workspaces.

An identity never exceeds its principal; widening is refused; removal revokes sessions and
identities; an invite cannot grant above the inviter; the last owner is kept; and every cell of
the (2).4 permissions table except the credential rows (build entry 4's) is held to `can`.

The first half is `can` alone and needs nothing; the second runs the store operations on a
fresh migrated Postgres (tests/pg.py).
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import functools
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import psycopg
import psycopg.conninfo
import pytest
from psycopg.types.json import Jsonb

from sortyard import principals as p
from sortyard.api import store
from sortyard.api.store import ApiError
from sortyard.auth import session as auth_session
from sortyard.auth import stepup
from sortyard.auth.fake import FakeProvider
from sortyard.auth.ports import (
    Assertion,
    AuthRefused,
    Principal,
    Reauth,
    SecondFactor,
)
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
    return p.accept_invite(conn, WS, invite.code, assertion(subject))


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
        p.accept_invite(conn, WS, invite.code, assertion("mia", factor=False))
    waived = dataclasses.replace(
        assertion("mia", factor=False),
        second_factor=SecondFactor(False, None, None, "claim", waived="I114"),
    )
    with refused("second_factor_missing"):  # the I114 waiver never redeems an invite
        p.accept_invite(conn, WS, invite.code, waived)
    joined = p.accept_invite(conn, WS, invite.code, assertion("mia"))
    assert joined.role == "member"
    assert p.member(conn, WS, joined.principal_id) == joined
    with refused("invite_used"):
        p.accept_invite(conn, WS, invite.code, assertion("someone-else"))
    with refused("invite_invalid"):
        p.accept_invite(conn, WS, "syi_not-a-code", assertion("someone-else"))
    # An invite is redeemed only in its own workspace, the one the request names.
    elsewhere = p.create_invite(conn, owner, None, "viewer")
    with refused("invite_invalid"):
        p.accept_invite(conn, OTHER_WS, elsewhere.code, assertion("vic"))
    assert p.member(conn, OTHER_WS, p.ensure_principal(conn, "https://idp.test/", "vic")) is None
    # The code itself is not stored, only its hash.
    stored = conn.execute("SELECT code_sha256 FROM sortyard.workspace_invite").fetchone()
    assert stored is not None and invite.code not in stored[0]
    # Each step left its paper trail.
    trail = conn.execute(
        "SELECT doc->'transition'->>'name' FROM sortyard.event ORDER BY seq"
    ).fetchall()
    assert [r[0] for r in trail] == [
        "member.added",
        "invite.created",
        "member.added",
        "invite.created",
    ]


@requires_postgres
def test_an_expired_invite_is_refused(conn: psycopg.Connection[Any]) -> None:
    owner = owner_of(conn)
    invite = p.create_invite(conn, owner, None, "viewer", ttl=dt.timedelta(seconds=1))
    conn.execute(
        "UPDATE sortyard.workspace_invite SET created_at = now() - interval '2 days',"
        " expires_at = now() - interval '1 day'"
    )
    with refused("invite_expired"):
        p.accept_invite(conn, WS, invite.code, assertion("late"))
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
        p.accept_invite(conn, WS, pending.code, assertion("too-late"))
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
    # The identity is read as stored at each operation: a snapshot fetched before its
    # revocation grants nothing after it.
    assert admin_twin.revoked_at is None
    with refused("identity_revoked"):
        p.create_invite(conn, admin, admin_twin, "viewer")
    owner_hand = p.create_identity(conn, owner, "agent", "olivia-hand", p.ROLE_RIGHTS["owner"])
    p.revoke_identity(conn, owner, owner_hand.id)
    with refused("identity_revoked"):
        p.change_role(conn, owner, owner_hand, member.principal_id, "member")
    with refused("identity_revoked"):
        p.remove_member(conn, owner, owner_hand, member.principal_id)
    assert p.member(conn, WS, member.principal_id) == viewer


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
    # The deployer's waiver (I114): a session begun without a second factor records so.
    waived = dataclasses.replace(
        assertion("mia", factor=False),
        second_factor=SecondFactor(False, None, None, "claim", waived="I114"),
    )
    with refused("second_factor_missing"):
        p.start_session(conn, WS, waived)  # the waiver is the caller's to pass, not the adapter's
    plain = p.start_session(conn, WS, assertion("mia"))
    bare = p.start_session(conn, WS, waived, waiver="I114")
    rows = dict(
        (row[0], row[1:])
        for row in conn.execute(
            "SELECT id, second_factor_asserted, second_factor_waiver"
            " FROM sortyard.principal_session WHERE id = ANY(%s)",
            [[plain.id, bare.id]],
        ).fetchall()
    )
    assert rows == {plain.id: (True, None), bare.id: (False, "I114")}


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


# --- one transaction per operation, and the rows it reads locked until it ends ---------------


def second_connection(conn: psycopg.Connection[Any]) -> psycopg.Connection[Any]:
    """A connection whose transaction is open (not autocommit, begun), so an operation run on
    it keeps its locks until the test commits."""
    held = psycopg.connect(psycopg.conninfo.make_conninfo(dbname=conn.info.dbname))
    held.execute("SELECT 1")
    return held


def blocked_while(
    hold: psycopg.Connection[Any], call: Callable[[], Any], wait: float = 0.5
) -> Callable[[], Any]:
    """Run ``call`` in a thread while ``hold``'s transaction is open; it must wait for it
    (``wait`` seconds at least). Commits ``hold`` and returns a function giving what ``call``
    returned or raised."""
    outcome: list[Any] = []

    def run() -> None:
        try:
            outcome.append(call())
        except ApiError as error:
            outcome.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(wait)
    assert thread.is_alive(), f"did not wait for the open transaction: {outcome!r}"
    hold.commit()
    thread.join(10)
    assert not thread.is_alive()
    return lambda: outcome[0]


@requires_postgres
def test_a_failed_removal_leaves_nothing_behind(
    conn: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = owner_of(conn)
    member = join(conn, owner, "mia", "member")
    session = p.start_session(conn, WS, assertion("mia"))
    twin = p.create_identity(conn, member, "twin", "mia-twin", {p.VIEW})

    def fail(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("the ledger write failed")

    monkeypatch.setattr(store, "record", fail)
    with pytest.raises(RuntimeError):
        p.remove_member(conn, owner, None, member.principal_id)
    # On the autocommit connection too, the operation was one transaction: all of it undone.
    assert p.member(conn, WS, member.principal_id) == member
    assert p.authenticate_session(conn, session.token) == member
    assert p.get_identity(conn, WS, twin.id) == twin


@requires_postgres
def test_a_removal_and_a_new_identity_or_session_do_not_interleave(
    conn: psycopg.Connection[Any],
) -> None:
    owner = owner_of(conn)
    member = join(conn, owner, "mia", "member")
    with second_connection(conn) as hold:
        p.remove_member(hold, owner, None, member.principal_id)
        created = blocked_while(
            hold, lambda: p.create_identity(conn, member, "twin", "mia-twin", {p.VIEW})
        )
        assert isinstance(created(), ApiError) and created().reason_code == "not_a_member"
    p.add_member(conn, WS, member.principal_id, "member", actor={"kind": "system", "id": "t"})
    session = p.start_session(conn, WS, assertion("mia"))
    with second_connection(conn) as hold:
        # The session is being written while the removal comes: the removal waits, then
        # revokes it, so a later rejoin does not bring it back.
        p.start_session(hold, WS, assertion("mia"))
        removed = blocked_while(
            hold, lambda: p.remove_member(conn, owner, None, member.principal_id)
        )
        assert removed().sessions_revoked == 2
    p.add_member(conn, WS, member.principal_id, "member", actor={"kind": "system", "id": "t"})
    assert p.authenticate_session(conn, session.token) is None
    live = conn.execute(
        "SELECT count(*) FROM sortyard.principal_session WHERE revoked_at IS NULL"
    ).fetchone()
    assert live == (0,)


@requires_postgres
def test_one_code_grants_one_membership_and_the_inviter_s_loss_waits(
    conn: psycopg.Connection[Any],
) -> None:
    owner = owner_of(conn)
    invite = p.create_invite(conn, owner, None, "member")
    with second_connection(conn) as hold:
        p.accept_invite(hold, WS, invite.code, assertion("mia"))
        second = blocked_while(
            hold, lambda: p.accept_invite(conn, WS, invite.code, assertion("max"))
        )
        assert isinstance(second(), ApiError) and second().reason_code == "invite_used"
    assert conn.execute("SELECT count(*) FROM sortyard.workspace_member").fetchone() == (2,)
    # A demotion of the inviter waits for a redemption the inviter's role still allows.
    admin = join(conn, owner, "ada", "admin")
    pending = p.create_invite(conn, admin, None, "admin")
    with second_connection(conn) as hold:
        p.accept_invite(hold, WS, pending.code, assertion("abe"))
        demoted = blocked_while(
            hold, lambda: p.change_role(conn, owner, None, admin.principal_id, "member")
        )
        assert demoted().role == "member"
    # And a redemption after the demotion is refused.
    p.change_role(conn, owner, None, admin.principal_id, "admin")
    late = p.create_invite(conn, admin, None, "admin")
    with second_connection(conn) as hold:
        p.change_role(hold, owner, None, admin.principal_id, "viewer")
        redeemed = blocked_while(
            hold, lambda: p.accept_invite(conn, WS, late.code, assertion("al"))
        )
        assert isinstance(redeemed(), ApiError) and redeemed().reason_code == "role"


@requires_postgres
def test_an_invite_expires_by_the_wall_clock_not_the_transaction_s_start(
    conn: psycopg.Connection[Any],
) -> None:
    owner = owner_of(conn)
    invite = p.create_invite(conn, owner, None, "viewer", ttl=dt.timedelta(seconds=1))
    with second_connection(conn) as late:
        # Its transaction started before the deadline (second_connection began it).
        time.sleep(1.5)
        with refused("invite_expired"):
            p.accept_invite(late, WS, invite.code, assertion("late"))


@requires_postgres
def test_a_session_expires_by_the_wall_clock_not_the_transaction_s_start(
    conn: psycopg.Connection[Any],
) -> None:
    owner = owner_of(conn)
    member = join(conn, owner, "mia", "member")
    # Room for a slow runner: both checks before the deadline must land inside the ttl.
    session = p.start_session(conn, WS, assertion("mia"), ttl=dt.timedelta(seconds=3))
    assert p.authenticate_session(conn, session.token) == member
    with second_connection(conn) as late:
        # Its transaction started before the deadline (second_connection began it).
        assert p.authenticate_session(late, session.token) == member
        time.sleep(max(0.0, (session.expires_at - dt.datetime.now(dt.UTC)).total_seconds()) + 0.5)
        assert p.authenticate_session(late, session.token) is None


@requires_postgres
def test_an_invite_that_expires_while_its_redemption_waits_is_refused(
    conn: psycopg.Connection[Any],
) -> None:
    owner = owner_of(conn)
    invite = p.create_invite(conn, owner, None, "viewer", ttl=dt.timedelta(seconds=1))
    with second_connection(conn) as hold:
        # The inviter's membership is held, unchanged, past the deadline.
        hold.execute(
            "SELECT 1 FROM sortyard.workspace_member WHERE principal_id = %s FOR UPDATE",
            [owner.principal_id],
        )
        redeemed = blocked_while(
            hold, lambda: p.accept_invite(conn, WS, invite.code, assertion("late")), wait=1.5
        )
        assert isinstance(redeemed(), ApiError) and redeemed().reason_code == "invite_expired"
    assert conn.execute("SELECT count(*) FROM sortyard.workspace_member").fetchone() == (1,)


@requires_postgres
def test_an_assertion_that_expires_while_its_redemption_waits_is_refused(
    conn: psycopg.Connection[Any],
) -> None:
    owner = owner_of(conn)
    invite = p.create_invite(conn, owner, None, "viewer")
    signed_in = assertion("late")
    short = dataclasses.replace(
        signed_in, expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(seconds=1)
    )
    with second_connection(conn) as hold:
        # The inviter's membership is held, unchanged, past the assertion's deadline; the
        # invite itself stays live.
        hold.execute(
            "SELECT 1 FROM sortyard.workspace_member WHERE principal_id = %s FOR UPDATE",
            [owner.principal_id],
        )
        # Core's own check at the start is judged at the sign-in's moment (``now``), so a slow
        # runner between here and the call cannot refuse it before it waits; the check after
        # the wait reads the wall clock, at least 1.5s on, past the 1s deadline.
        redeemed = blocked_while(
            hold,
            lambda: p.accept_invite(conn, WS, invite.code, short, now=short.issued_at),
            wait=1.5,
        )
        refusal = redeemed()
        assert isinstance(refusal, ApiError) and refusal.reason_code == "expired"
        assert refusal.status == 401
    assert conn.execute("SELECT count(*) FROM sortyard.workspace_member").fetchone() == (1,)
    # Nothing was used up: the invite is still redeemable by a live sign-in.
    p.accept_invite(conn, WS, invite.code, signed_in)


@requires_postgres
def test_a_session_that_expires_while_its_check_waits_is_refused(
    conn: psycopg.Connection[Any],
) -> None:
    owner = owner_of(conn)
    join(conn, owner, "mia", "member")
    session = p.start_session(conn, WS, assertion("mia"), ttl=dt.timedelta(seconds=1))
    with second_connection(conn) as hold:
        # The session row is held, unchanged, past the deadline.
        hold.execute(
            "SELECT 1 FROM sortyard.principal_session WHERE id = %s FOR UPDATE", [session.id]
        )
        checked = blocked_while(hold, lambda: p.authenticate_session(conn, session.token), 1.5)
        assert checked() is None


@requires_postgres
def test_an_assertion_that_expires_while_its_session_waits_starts_none(
    conn: psycopg.Connection[Any],
) -> None:
    owner = owner_of(conn)
    mia = join(conn, owner, "mia", "member")
    signed_in = assertion("mia")
    short = dataclasses.replace(
        signed_in, expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(seconds=1)
    )
    with second_connection(conn) as hold:
        # The member's row is held, unchanged, past the assertion's deadline.
        hold.execute(
            "SELECT 1 FROM sortyard.workspace_member WHERE principal_id = %s FOR UPDATE",
            [mia.principal_id],
        )
        started = blocked_while(
            hold, lambda: p.start_session(conn, WS, short, now=short.issued_at), wait=1.5
        )
        refusal = started()
        assert isinstance(refusal, ApiError) and refusal.reason_code == "expired"
    assert conn.execute("SELECT count(*) FROM sortyard.principal_session").fetchone() == (0,)


@requires_postgres
def test_two_windows_extending_one_session_at_once_wait_for_each_other(
    conn: psycopg.Connection[Any],
) -> None:
    owner = owner_of(conn)
    mia = join(conn, owner, "mia", "member")
    session = p.start_session(conn, WS, assertion("mia"), ttl=dt.timedelta(hours=1))
    with second_connection(conn) as other:
        first = p.extend_session(other, session.token, mia.principal_id)
        assert first is not None
        extended = blocked_while(
            other, lambda: p.extend_session(conn, session.token, mia.principal_id)
        )
        second = extended()
    assert isinstance(second, p.Session), second
    assert second.expires_at >= first.expires_at > session.expires_at


def repeatable_read(conn: psycopg.Connection[Any]) -> psycopg.Connection[Any]:
    """A Repeatable Read connection whose transaction, and so its snapshot, has begun."""
    held = psycopg.connect(psycopg.conninfo.make_conninfo(dbname=conn.info.dbname))
    held.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
    held.execute("SELECT 1")
    return held


@requires_postgres
def test_a_stale_snapshot_never_authenticates_a_signed_out_or_removed_session(
    conn: psycopg.Connection[Any],
) -> None:
    owner = owner_of(conn)
    member = join(conn, owner, "mia", "member")
    signed_out = p.start_session(conn, WS, assertion("mia"))
    with repeatable_read(conn) as stale:
        assert p.revoke_session(conn, signed_out.token)
        with pytest.raises(psycopg.errors.SerializationFailure):
            p.authenticate_session(stale, signed_out.token)
    removed = p.start_session(conn, WS, assertion("mia"))
    with repeatable_read(conn) as stale:
        p.remove_member(conn, owner, None, member.principal_id)
        with pytest.raises(psycopg.errors.SerializationFailure):
            p.authenticate_session(stale, removed.token)
    assert p.authenticate_session(conn, removed.token) is None


@requires_postgres
def test_a_removal_begun_before_an_issuance_never_misses_it(
    conn: psycopg.Connection[Any],
) -> None:
    owner = owner_of(conn)
    member = join(conn, owner, "mia", "member")
    with repeatable_read(conn) as early:
        # Issued after the removal's snapshot was taken: the removal could not see it to revoke
        # it, so it fails to serialize instead of removing the member.
        session = p.start_session(conn, WS, assertion("mia"))
        twin = p.create_identity(conn, member, "twin", "mia-twin", {p.VIEW})
        with pytest.raises(psycopg.errors.SerializationFailure):
            p.remove_member(early, owner, None, member.principal_id)
    removal = p.remove_member(conn, owner, None, member.principal_id)
    assert (removal.sessions_revoked, removal.identities_revoked) == (1, 1)
    p.add_member(conn, WS, member.principal_id, "member", actor={"kind": "system", "id": "t"})
    assert p.authenticate_session(conn, session.token) is None
    stored = p.get_identity(conn, WS, twin.id)
    assert stored is not None and stored.revoked_at is not None


# --- step-up (sy-step-up-signin; SY-DEC-042 (4).5) -----------------------------------------


def stepping(subject: str, at: dt.datetime | None, source: str | None) -> Assertion:
    found = assertion(subject)
    return dataclasses.replace(
        found,
        second_factor=dataclasses.replace(found.second_factor, at=at, at_source=source),  # type: ignore[arg-type]
    )


@requires_postgres
def test_case_10_a_session_records_its_factor_time_and_source(
    conn: psycopg.Connection[Any],
) -> None:
    owner = owner_of(conn)
    join(conn, owner, "mia", "member")
    at = dt.datetime.now(dt.UTC).replace(microsecond=0)
    fresh = p.start_session(conn, WS, stepping("mia", at, "factor"))
    assert (fresh.second_factor_at, fresh.second_factor_at_source) == (at, "factor")
    live = p.live_session(conn, fresh.token)
    assert live is not None
    assert (live.second_factor_at, live.second_factor_at_source) == (at, "factor")
    issued = p.start_session(conn, WS, stepping("mia", at, "issued_at"))
    found = p.live_session(conn, issued.token)
    assert found is not None and found.second_factor_at_source == "issued_at"
    # A waived session (I114) records no source, and never passes a step-up check.
    waived = dataclasses.replace(
        assertion("mia", factor=False),
        second_factor=SecondFactor(False, None, at, "claim", waived="I114", at_source="factor"),
    )
    bare = p.start_session(conn, WS, waived, waiver="I114")
    row = conn.execute(
        "SELECT second_factor_at, second_factor_at_source FROM sortyard.principal_session"
        " WHERE id = %s",
        [bare.id],
    ).fetchone()
    assert row == (None, None)
    held = p.live_session(conn, bare.token)
    assert held is not None and held.second_factor_at_source is None
    with refused("step_up_required"):
        stepup.check(held, FakeProvider(), STEP_UP_AGE, dt.datetime.now(dt.UTC))


STEP_UP_AGE = dt.timedelta(seconds=300)


@requires_postgres
def test_case_8_stepup_check_on_a_live_session(conn: psycopg.Connection[Any]) -> None:
    owner = owner_of(conn)
    join(conn, owner, "mia", "member")
    now = dt.datetime.now(dt.UTC)
    adapter = FakeProvider()

    def live(at: dt.datetime | None, source: str | None) -> p.Session:
        started = p.start_session(conn, WS, stepping("mia", at, source))
        found = p.live_session(conn, started.token)
        assert found is not None
        return found

    fresh = live(now - dt.timedelta(seconds=30), "factor")
    stepup.check(fresh, adapter, STEP_UP_AGE, now)
    for stale in (
        live(now - dt.timedelta(seconds=301), "factor"),
        live(now - dt.timedelta(seconds=30), "auth_time"),
        live(now - dt.timedelta(seconds=30), "issued_at"),
        live(now - dt.timedelta(seconds=30), None),
    ):
        with refused("step_up_required"):
            stepup.check(stale, adapter, STEP_UP_AGE, now)
    # A session row from before migration 0048: both null.
    old = p.start_session(conn, WS, assertion("mia"))
    conn.execute(
        "UPDATE sortyard.principal_session SET second_factor_at = NULL,"
        " second_factor_at_source = NULL WHERE id = %s",
        [old.id],
    )
    before = p.live_session(conn, old.token)
    assert before is not None and before.second_factor_at is None
    with refused("step_up_required"):
        stepup.check(before, adapter, STEP_UP_AGE, now)
    try:
        stepup.check(before, adapter, STEP_UP_AGE, now)
    except ApiError as error:
        assert error.status == 401
    # An adapter with no step-up rule: 403 whatever the session holds.
    for session in (fresh, before):
        try:
            stepup.check(session, FakeProvider(step_up=False), STEP_UP_AGE, now)
        except ApiError as error:
            assert (error.status, error.reason_code) == (403, "step_up_unavailable")
        else:
            raise AssertionError("step-up passed with no step-up rule")


def test_the_step_up_age_is_configured_in_seconds() -> None:
    assert stepup.max_age_from_env({}) == STEP_UP_AGE
    assert stepup.max_age_from_env({stepup.MAX_AGE_ENV: "120"}) == dt.timedelta(seconds=120)
    for bad in ("0", "-5", "five", "1.5"):
        with pytest.raises(ValueError):
            stepup.max_age_from_env({stepup.MAX_AGE_ENV: bad})


@requires_postgres
def test_a_future_factor_keeps_the_issuer_s_time_and_is_never_fresh(
    conn: psycopg.Connection[Any],
) -> None:
    """future-factor-passes-freshness: the issuer's factor time is never replaced by the
    database's clock, and one later than it by any amount (a second here; no skew) is never
    step-up evidence: refused at acceptance (`accept_step_up`), at persistence (`start_session`
    records no source, `record_step_up` writes nothing) and in `stepup.check`."""
    owner = owner_of(conn)
    join(conn, owner, "mia", "member")
    now = dt.datetime.now(dt.UTC)
    adapter = FakeProvider()
    # stepup.check: a factor at now passes; one a second (or an hour) later does not.
    near = p.Session("ses_x", owner, now, "", now, "factor")
    stepup.check(near, adapter, STEP_UP_AGE, now)
    for ahead in (now + dt.timedelta(seconds=1), now + dt.timedelta(hours=1)):
        with refused("step_up_required"):
            stepup.check(
                dataclasses.replace(near, second_factor_at=ahead), adapter, STEP_UP_AGE, now
            )
    # accept_step_up refuses a factor a second ahead of its clock.
    soon = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=1)
    with pytest.raises(AuthRefused) as caught:
        auth_session.accept_step_up(
            stepping("mia", soon, "factor"),
            Reauth(STEP_UP_AGE, now),
            soon - dt.timedelta(seconds=1),
        )
    assert caught.value.code == "step_up_refused"
    # A sign-in keeps the issuer's time, but records no source: never fresh, later either.
    soon = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=1)
    started = p.start_session(conn, WS, stepping("mia", soon, "factor"))
    assert (started.second_factor_at, started.second_factor_at_source) == (soon, None)
    live = p.live_session(conn, started.token)
    assert live is not None and (live.second_factor_at, live.second_factor_at_source) == (
        soon,
        None,
    )
    for later in (now, soon, soon + dt.timedelta(seconds=1)):
        with refused("step_up_required"):
            stepup.check(live, adapter, STEP_UP_AGE, later)
    # A step-up carrying a factor a second ahead of the database's clock writes nothing.
    pid = started.member.principal_id
    soon = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=1)
    assert (
        p.record_step_up(conn, started.id, pid, stepping("mia", soon, "factor"), STEP_UP_AGE)
        is None
    )
    after = p.live_session(conn, started.token)
    assert after is not None and after.second_factor_at_source is None
    # A factor already past is kept as the issuer gave it (not the database's clock).
    past = dt.datetime.now(dt.UTC) - dt.timedelta(milliseconds=1500)
    kept = p.start_session(conn, WS, stepping("mia", past, "factor"))
    assert (kept.second_factor_at, kept.second_factor_at_source) == (past, "factor")
    stepped_up = p.record_step_up(
        conn, kept.id, kept.member.principal_id, stepping("mia", past, "factor"), STEP_UP_AGE
    )
    assert stepped_up is not None
    assert (stepped_up.second_factor_at, stepped_up.second_factor_at_source) == (past, "factor")


@requires_postgres
def test_a_step_up_aged_out_by_the_write_is_not_recorded(conn: psycopg.Connection[Any]) -> None:
    """The factor's age is checked again under the session's row lock, at the write: one
    older than max_age by then is not written."""
    owner = owner_of(conn)
    join(conn, owner, "mia", "member")
    now = dt.datetime.now(dt.UTC)
    started = p.start_session(
        conn, WS, stepping("mia", now - dt.timedelta(seconds=60), "auth_time")
    )
    pid = started.member.principal_id
    # Fresh when the callback accepted it (accept_step_up at an earlier now), aged out since.
    aged = now - dt.timedelta(seconds=2)
    assert (
        p.record_step_up(
            conn, started.id, pid, stepping("mia", aged, "factor"), dt.timedelta(seconds=1)
        )
        is None
    )
    live = p.live_session(conn, started.token)
    assert live is not None and live.second_factor_at_source == "auth_time"
    recorded = p.record_step_up(conn, started.id, pid, stepping("mia", aged, "factor"), STEP_UP_AGE)
    assert recorded is not None and recorded.second_factor_at == aged


@requires_postgres
def test_an_older_step_up_never_replaces_a_newer_factor(conn: psycopg.Connection[Any]) -> None:
    owner = owner_of(conn)
    join(conn, owner, "mia", "member")
    now = dt.datetime.now(dt.UTC)
    started = p.start_session(
        conn, WS, stepping("mia", now - dt.timedelta(seconds=60), "auth_time")
    )
    pid = started.member.principal_id
    newer, older = now - dt.timedelta(seconds=5), now - dt.timedelta(seconds=20)
    first = p.record_step_up(conn, started.id, pid, stepping("mia", newer, "factor"), STEP_UP_AGE)
    assert first is not None and first.second_factor_at == newer
    late = p.record_step_up(conn, started.id, pid, stepping("mia", older, "factor"), STEP_UP_AGE)
    assert late is not None
    assert (late.second_factor_at, late.second_factor_at_source) == (newer, "factor")
    live = p.live_session(conn, started.token)
    assert live is not None and live.second_factor_at == newer


@requires_postgres
def test_a_waived_session_is_never_stepped_up(conn: psycopg.Connection[Any]) -> None:
    owner = owner_of(conn)
    join(conn, owner, "mia", "member")
    now = dt.datetime.now(dt.UTC)
    waived = dataclasses.replace(
        assertion("mia", factor=False),
        second_factor=SecondFactor(False, None, now, "claim", waived="I114"),
    )
    bare = p.start_session(conn, WS, waived, waiver="I114")
    fresh = stepping("mia", now, "factor")
    assert p.record_step_up(conn, bare.id, bare.member.principal_id, fresh, STEP_UP_AGE) is None
    row = conn.execute(
        "SELECT second_factor_asserted, second_factor_at, second_factor_at_source"
        " FROM sortyard.principal_session WHERE id = %s",
        [bare.id],
    ).fetchone()
    assert row == (False, None, None)
    # Even a row written past this rule reads as holding no factor evidence.
    conn.execute(
        "UPDATE sortyard.principal_session SET second_factor_at = %s,"
        " second_factor_at_source = 'factor' WHERE id = %s",
        [now, bare.id],
    )
    for found in (p.live_session(conn, bare.token), p.session_by_id(conn, bare.id)):
        assert found is not None
        assert (found.second_factor_at, found.second_factor_at_source) == (None, None)
        with refused("step_up_required"):
            stepup.check(found, FakeProvider(), STEP_UP_AGE, now)


# --- the members through the API (sy-api-members-v2) ---------------------------------------
#
# CASES 1 to 3: a signed-in person lists the workspace's members, and an admin changes a
# member's role or removes a member, through the real API service over HTTP on a migrated
# Postgres; the rules are the store's (change_role, remove_member) and every change is audited.


@pytest.fixture(scope="module")
def members_api() -> Iterator[Any]:
    from tests.api_harness import running_api

    yield from running_api()


def _sign_in(api: Any, subject: str, role: str, project: str | None = None) -> tuple[str, str]:
    """A member of the API's workspace signed in with a second factor: (principal, token)."""
    from tests.api_harness import WS as API_WS

    with api.db() as c:
        pid = p.ensure_principal(c, "https://idp.test/", subject)
        p.add_member(
            c, API_WS, pid, role, actor={"kind": "system", "id": "boot"}, project_scope=project
        )
        return pid, p.start_session(c, API_WS, assertion(subject)).token


def _members_path(principal_id: str = "") -> str:
    from tests.api_harness import WS as API_WS

    return f"/v1/workspaces/{API_WS}/members" + (f"/{principal_id}" if principal_id else "")


def _audit(api: Any, principal_id: str) -> list[dict[str, Any]]:
    with api.db() as c:
        rows = c.execute(
            "SELECT doc FROM sortyard.audit_log WHERE doc->'object'->>'kind' = 'workspace_member'"
            " AND doc->'object'->>'id' = %s ORDER BY doc->>'ts'",
            [principal_id],
        ).fetchall()
    return [r[0] for r in rows]


@pytest.fixture(scope="module")
def people(members_api: Any) -> dict[str, tuple[str, str]]:
    """The workspace's one owner, an admin, a member, a viewer and a project-confined member."""
    return {
        "owner": _sign_in(members_api, "m-owner", "owner"),
        "admin": _sign_in(members_api, "m-admin", "admin"),
        "member": _sign_in(members_api, "m-member", "member"),
        "viewer": _sign_in(members_api, "m-viewer", "viewer"),
        "scoped": _sign_in(members_api, "m-scoped", "member", "proj-a"),
    }


@requires_postgres
def test_case_1_admin_operator_and_viewer_list_the_members(
    members_api: Any, people: dict[str, tuple[str, str]]
) -> None:
    from tests.api_harness import WS as API_WS

    expected = {
        people["owner"][0]: ("owner", None),
        people["admin"][0]: ("admin", None),
        people["member"][0]: ("member", None),
        people["viewer"][0]: ("viewer", None),
        people["scoped"][0]: ("member", "proj-a"),
    }
    # An owner answers role admin, a member operator, a viewer viewer.
    for who, token_role in (("admin", "admin"), ("member", "operator"), ("viewer", "viewer")):
        token = people[who][1]
        assert members_api.call("GET", "/v1/session", token=token).body["role"] == token_role
        r = members_api.call("GET", _members_path(), token=token)
        assert r.status == 200, (who, r.body)
        listed = {
            m["principal_id"]: (m["role"], m["project_scope"])
            for m in r.body["items"]
            if m["principal_id"] in expected
        }
        assert listed == expected, who
        assert all(m["workspace_id"] == API_WS for m in r.body["items"])
    assert members_api.call("GET", _members_path()).status == 401


@requires_postgres
def test_case_2_an_admin_changes_a_role_and_removes_a_member(
    members_api: Any, people: dict[str, tuple[str, str]]
) -> None:
    admin = people["admin"][1]
    changed, changed_token = _sign_in(members_api, "m-changed", "member")
    removed, removed_token = _sign_in(members_api, "m-removed", "viewer")
    session = members_api.call("GET", "/v1/session", token=changed_token)
    assert session.body["role"] == "operator"
    assert members_api.call("GET", _members_path(), token=removed_token).status == 200

    r = members_api.call("PATCH", _members_path(changed), body={"role": "viewer"}, token=admin)
    assert r.status == 200, r.body
    assert r.body == {
        "workspace_id": r.body["workspace_id"],
        "principal_id": changed,
        "role": "viewer",
        "project_scope": None,
    }
    # The changed member's next request is served under the new role.
    assert members_api.call("GET", "/v1/session", token=changed_token).body["role"] == "viewer"
    entries = _audit(members_api, changed)
    assert [(e["action"], e["before"]["role"], e["after"]["role"]) for e in entries[-1:]] == [
        ("update", "member", "viewer")
    ]
    assert entries[-1]["actor"]["id"] == people["admin"][0]

    r = members_api.call("DELETE", _members_path(removed), token=admin)
    assert r.status == 204, r.body
    # The removed member's next request is refused.
    assert members_api.call("GET", _members_path(), token=removed_token).status == 401
    assert members_api.call("GET", "/v1/session", token=removed_token).status == 401
    entries = _audit(members_api, removed)
    assert [(e["action"], e["before"]["role"], e["after"]) for e in entries[-1:]] == [
        ("delete", "viewer", None)
    ]
    listed = members_api.call("GET", _members_path(), token=admin).body["items"]
    assert removed not in {m["principal_id"] for m in listed}
    assert {m["principal_id"]: m["role"] for m in listed}[changed] == "viewer"


@requires_postgres
def test_case_3_a_refused_change_answers_its_reason_and_changes_nothing(
    members_api: Any, people: dict[str, tuple[str, str]]
) -> None:
    owner_id, owner = people["owner"]
    admin_id, admin = people["admin"]
    target, _ = _sign_in(members_api, "m-target", "member")

    def state() -> tuple[Any, ...]:
        listed = members_api.call("GET", _members_path(), token=admin).body["items"]
        audits = tuple(len(_audit(members_api, pid)) for pid in (owner_id, admin_id, target))
        return tuple(sorted((m["principal_id"], m["role"]) for m in listed)), audits

    with members_api.db() as c:
        owners = c.execute(
            "SELECT count(*) FROM sortyard.workspace_member WHERE role = 'owner'"
            " AND workspace_id = %s",
            [_members_path().split("/")[3]],
        ).fetchone()
    assert owners == (1,)
    before = state()
    refusals = [
        # Above the caller's own role: an admin moves no one to or from admin or owner.
        (admin, "PATCH", owner_id, {"role": "viewer"}, 403, "above_changer"),
        (admin, "PATCH", target, {"role": "admin"}, 403, "above_changer"),
        (admin, "PATCH", target, {"role": "owner"}, 403, "above_changer"),
        (admin, "DELETE", owner_id, None, 403, "above_changer"),
        # The last owner is kept.
        (owner, "PATCH", owner_id, {"role": "admin"}, 409, "last_owner"),
        (owner, "DELETE", owner_id, None, 409, "last_owner"),
    ]
    for token, method, pid, body, status, reason in refusals:
        r = members_api.call(method, _members_path(pid), body=body, token=token)
        assert (r.status, r.body.get("reason_code")) == (status, reason), (method, pid, r.body)
        assert r.body.get("detail"), r.body
    # A non-admin is refused before anything is read.
    for who in ("member", "viewer"):
        token = people[who][1]
        r = members_api.call("PATCH", _members_path(target), body={"role": "viewer"}, token=token)
        assert r.status == 403, (who, r.body)
        assert members_api.call("DELETE", _members_path(target), token=token).status == 403
    assert state() == before


@requires_postgres
def test_a_removal_and_a_session_check_take_their_locks_in_one_order(
    conn: psycopg.Connection[Any],
) -> None:
    """A session check overlapping the member's removal waits for it and then finds the
    session gone; neither deadlocks the other (membership is locked before session by both)."""
    owner = owner_of(conn)
    member = join(conn, owner, "mia", "member")
    session = p.start_session(conn, WS, assertion("mia"))
    with second_connection(conn) as hold:
        # The removal's first step: the target's membership locked (`_target`).
        hold.execute(
            "SELECT 1 FROM sortyard.workspace_member"
            " WHERE workspace_id = %s AND principal_id = %s FOR UPDATE",
            [WS, member.principal_id],
        )
        outcome: list[Any] = []

        def check() -> None:
            try:
                outcome.append(p.live_session(conn, session.token))
            except Exception as error:  # a deadlock, if any, is what this test catches
                outcome.append(error)

        thread = threading.Thread(target=check)
        thread.start()
        thread.join(0.5)
        assert thread.is_alive(), outcome
        # The check now waits on the membership; the removal goes on to revoke the session.
        p.remove_member(hold, owner, None, member.principal_id)
        hold.commit()
        thread.join(10)
        assert not thread.is_alive()
    assert outcome == [None]
    assert p.live_session(conn, session.token) is None


@requires_postgres
def test_member_writes_take_a_persons_own_session_only(
    members_api: Any, people: dict[str, tuple[str, str]]
) -> None:
    """A break-glass operator token is refused a change (403 `session_required`) even when the
    id in its actor field is a workspace member's (here an admin's, `op-admin`); nothing
    changes. It still lists the members."""
    from tests.api_harness import WS as API_WS

    with members_api.db() as c:
        c.execute(
            "INSERT INTO sortyard.principal (id, issuer, subject) VALUES (%s, %s, %s)",
            ["op-admin", "https://idp.test/", "op-admin"],
        )
        p.add_member(c, API_WS, "op-admin", "admin", actor={"kind": "system", "id": "boot"})
    target, target_token = _sign_in(members_api, "m-glass-target", "member")
    before = len(_audit(members_api, target))
    for method, body in (("PATCH", {"role": "viewer"}), ("DELETE", None)):
        r = members_api.call(method, _members_path(target), body=body, role="admin")
        assert (r.status, r.body.get("reason_code")) == (403, "session_required"), r.body
    assert members_api.call("GET", _members_path(), role="admin").status == 200
    assert members_api.call("GET", "/v1/session", token=target_token).body["role"] == "operator"
    assert len(_audit(members_api, target)) == before


@requires_postgres
def test_an_unsupported_role_is_refused_422_as_the_contract_declares(
    members_api: Any, people: dict[str, tuple[str, str]]
) -> None:
    import json
    import pathlib

    target, _ = _sign_in(members_api, "m-unsupported", "member")
    r = members_api.call(
        "PATCH", _members_path(target), body={"role": "boss"}, token=people["admin"][1]
    )
    assert r.status == 422, r.body
    spec = json.loads((pathlib.Path(__file__).parents[1] / "spec/openapi.json").read_text())
    patch = spec["paths"]["/v1/workspaces/{workspace_id}/members/{principal_id}"]["patch"]
    assert str(r.status) in patch["responses"]
