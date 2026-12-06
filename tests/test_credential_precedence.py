"""Acceptance (SY-DEC-028 build entry 4, sy-credential-precedence): workspace-shared and personal
credentials, and the credential each stage run resolves to.

Each step of the order (stage pin, item pin, personal, workspace, none); the stage pin beats the
item pin; an unusable pin stops the stage with its reason and never falls through; no fall
through to another principal's credential or another workspace's; a review resolves
independently of its build; the `credential_kind` cases; automatic transitions inherit the
stored binding; the credential rows of the (2).4 table (set, rotate, remove).

The first half is `resolve` alone and needs nothing; the second runs the store operations on a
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

from sortyard import credential_precedence as cp
from sortyard import principals as p
from sortyard.api.store import ApiError
from sortyard.credential_precedence import Binding, Credential, Setting, resolve
from sortyard.principals import ActingIdentity, Member
from sortyard.secrets.slots import NAME, is_personal, personal_name
from sortyard.services.credential_pool import StoreCredentialPool
from tests.pg import migrated_database, requires_postgres

WS, OTHER_WS = "ws-a", "ws-b"
ALICE, BOB = "principal-alice", "principal-bob"
NOW = dt.datetime(2026, 12, 6, 12, 0, tzinfo=dt.UTC)


def cred(
    cid: str,
    *,
    scope: str = "workspace",
    owner: str | None = None,
    provider: str = "claude",
    kind: str = "subscription",
    ws: str = WS,
    name: str | None = None,
    revoked: bool = False,
    expires: dt.datetime | None = None,
) -> Credential:
    return Credential(
        cid,
        ws,
        scope,
        owner if scope == "personal" else None,
        provider,
        kind,
        name or cid.rpartition("/")[2],
        expires,
        NOW if revoked else None,
    )


def mine(cid: str, owner: str = ALICE, **kw: Any) -> Credential:
    return cred(cid, scope="personal", owner=owner, **kw)


ALICE_SUB = mine("byos/claude/p-alice-sub")
ALICE_KEY = mine("byok/anthropic/p-alice-key", kind="key")
BOB_SUB = mine("byos/claude/p-bob-sub", owner=BOB)
TEAM_SUB = cred("byos/claude/team")
TEAM_KEY = cred("byok/anthropic/team", kind="key")
TEAM_CODEX = cred("byos/codex/team", provider="codex")
ELSEWHERE = cred("byos/claude/elsewhere", ws=OTHER_WS)
EVERY = [ALICE_SUB, ALICE_KEY, BOB_SUB, TEAM_SUB, TEAM_KEY, TEAM_CODEX, ELSEWHERE]


def member(role: str = "member", pid: str = ALICE) -> Member:
    return Member(pid, WS, role)


def run(
    *,
    stage: str = "build",
    provider: str = "claude",
    principal: str = ALICE,
    role: str = "member",
    identity: ActingIdentity | None = None,
    credentials: list[Credential] | None = None,
    stage_setting: Setting = cp.UNSET,
    item_setting: Setting = cp.UNSET,
) -> cp.Resolution:
    return resolve(
        stage=stage,
        provider=provider,
        binding=Binding(WS, principal, None if identity is None else identity.id),
        member=member(role, principal),
        identity=identity,
        credentials=EVERY if credentials is None else credentials,
        stage_setting=stage_setting,
        item_setting=item_setting,
        now=NOW,
    )


def pin(cid: str) -> Setting:
    return Setting(credential_pin=cid)


def kind(value: str | None) -> Setting:
    return Setting(credential_kind=value)


# --- each step of the order ---------------------------------------------------------------


def test_each_step_of_the_order() -> None:
    # (a) the stage pin, (b) the item pin.
    got = run(stage_setting=pin(TEAM_KEY.id))
    assert (got.step, got.credential, got.starts) == ("stage_pin", TEAM_KEY, True)
    got = run(item_setting=pin(TEAM_KEY.id))
    assert (got.step, got.credential) == ("item_pin", TEAM_KEY)
    # (c) the bound principal's personal credential.
    got = run()
    assert (got.step, got.credential, got.scope) == ("personal", ALICE_SUB, "personal")
    # (d) the workspace's shared credential, when the principal has none of its own.
    got = run(credentials=[BOB_SUB, TEAM_SUB, TEAM_KEY])
    assert (got.step, got.credential, got.scope) == ("workspace", TEAM_SUB, "workspace")
    # (e) none: the stage does not start, and says what it lacks.
    got = run(credentials=[TEAM_CODEX])
    assert (got.step, got.credential, got.starts, got.reason) == (
        "none",
        None,
        False,
        "no_credential",
    )
    assert "claude" in got.detail


def test_view_uses_no_credential() -> None:
    for setting in (cp.UNSET, pin(TEAM_SUB.id), pin("byos/claude/gone")):
        got = run(stage="view", stage_setting=setting, item_setting=setting)
        assert (got.step, got.credential, got.reason, got.starts) == ("none", None, None, True)
    # Even with no credential at all, and for a viewer.
    assert run(stage="view", credentials=[], role="viewer").starts


def test_the_stage_pin_beats_the_item_pin_and_they_are_never_merged() -> None:
    got = run(stage_setting=pin(TEAM_KEY.id), item_setting=pin(TEAM_SUB.id))
    assert (got.step, got.credential) == ("stage_pin", TEAM_KEY)
    # An unusable stage pin stops the stage: the usable item pin is not tried.
    got = run(stage_setting=pin("byos/claude/gone"), item_setting=pin(TEAM_SUB.id))
    assert (got.step, got.reason, got.credential) == ("stage_pin", "pin_missing", None)
    # A kind set on the stage, with the pin on the item: the pin still decides.
    got = run(stage_setting=Setting(credential_kind="key"), item_setting=pin(TEAM_SUB.id))
    assert (got.step, got.credential) == ("item_pin", TEAM_SUB)


# --- an unusable pin never falls through --------------------------------------------------

NARROWED = ActingIdentity("twin", WS, ALICE, "twin", "twin", frozenset({p.VIEW}))
REVOKED_ID = ActingIdentity("old", WS, ALICE, "twin", "old", frozenset({p.START_STAGE}), NOW)

UNUSABLE = [
    ("missing", {}, "byos/claude/gone", "pin_missing"),
    ("revoked", {}, "byos/claude/revoked", "pin_revoked"),
    ("expired", {}, "byos/claude/expired", "pin_expired"),
    ("another provider", {}, TEAM_CODEX.id, "pin_wrong_provider"),
    ("another principal's", {}, BOB_SUB.id, "pin_unauthorized"),
    ("another workspace's", {}, ELSEWHERE.id, "pin_unauthorized"),
    ("a viewer's run", {"role": "viewer"}, TEAM_SUB.id, "pin_unauthorized"),
    ("a narrowed identity", {"identity": NARROWED}, ALICE_SUB.id, "pin_unauthorized"),
    ("a revoked identity", {"identity": REVOKED_ID}, ALICE_SUB.id, "pin_unauthorized"),
]


@pytest.mark.parametrize(("why", "kw", "cid", "reason"), UNUSABLE, ids=[u[0] for u in UNUSABLE])
@pytest.mark.parametrize("where", ["stage", "item"])
def test_an_unusable_pin_stops_the_stage_with_its_reason(
    why: str, kw: dict[str, Any], cid: str, reason: str, where: str
) -> None:
    extra = [
        cred("byos/claude/revoked", revoked=True),
        cred("byos/claude/expired", expires=NOW - dt.timedelta(seconds=1)),
    ]
    setting: dict[str, Any] = {f"{where}_setting": pin(cid)}
    got = run(credentials=[*EVERY, *extra], **kw, **setting)
    # Usable personal and workspace credentials are there, and are not used.
    assert (got.step, got.reason, got.credential, got.starts) == (
        f"{where}_pin",
        reason,
        None,
        False,
    ), got.detail


def test_a_pin_to_ones_own_personal_credential_is_valid_for_ones_own_runs() -> None:
    assert run(stage_setting=pin(ALICE_SUB.id)).credential == ALICE_SUB
    assert run(stage_setting=pin(ALICE_SUB.id), principal=BOB).reason == "pin_unauthorized"
    # An expiry still ahead does not stop it.
    later = cred("byos/claude/later", expires=NOW + dt.timedelta(days=1))
    assert run(stage_setting=pin(later.id), credentials=[later]).credential == later


# --- no fall through to another principal or workspace ------------------------------------


def test_no_fall_through_to_another_principals_credential_or_workspace() -> None:
    # Bob's personal subscription and another workspace's are all there is for claude.
    got = run(credentials=[BOB_SUB, ELSEWHERE, TEAM_CODEX])
    assert (got.step, got.reason, got.credential) == ("none", "no_credential", None)
    # Bob's run takes Bob's own, never Alice's.
    assert run(principal=BOB).credential == BOB_SUB
    assert run(principal=BOB, credentials=[ALICE_SUB, ALICE_KEY, TEAM_KEY]).credential == TEAM_KEY
    # Nor to another provider's credential.
    assert run(provider="codex", credentials=[ALICE_SUB, TEAM_SUB]).reason == "no_credential"
    # Revoked or expired credentials are skipped, not used.
    old = [mine("byos/claude/p-old", revoked=True), cred("byos/claude/x", expires=NOW)]
    assert run(credentials=[*old, TEAM_KEY]).credential == TEAM_KEY


def test_a_principal_who_may_not_start_a_stage_resolves_to_none() -> None:
    cases: list[dict[str, Any]] = [{"role": "viewer"}, {"identity": NARROWED}]
    for kw in cases:
        got = run(**kw)
        assert (got.step, got.reason, got.credential) == ("none", "not_permitted", None)
    # An identity that holds stage.start uses its principal's personal credential.
    twin = ActingIdentity("twin", WS, ALICE, "twin", "twin", frozenset({p.START_STAGE}))
    assert run(identity=twin).credential == ALICE_SUB


# --- credential_kind ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stage", "item", "expected"),
    [
        (None, None, "prefer_subscription"),
        (None, "key", "key"),
        ("subscription", "key", "subscription"),
        ("key", None, "key"),
        ("prefer_subscription", "key", "prefer_subscription"),
        (None, "prefer_subscription", "prefer_subscription"),
    ],
)
def test_credential_kind_resolves_by_specificity(
    stage: str | None, item: str | None, expected: str
) -> None:
    assert cp.effective_kind(kind(stage), kind(item)) == expected


def test_credential_kind_selects_within_each_scope() -> None:
    # key: the personal key, though a personal subscription is there.
    assert run(item_setting=kind("key")).credential == ALICE_KEY
    # subscription on the stage beats key on the item.
    assert run(stage_setting=kind("subscription"), item_setting=kind("key")).credential == (
        ALICE_SUB
    )
    # prefer_subscription: a subscription if there is one, else a key, within the scope: the
    # personal key is used before the workspace's subscription.
    assert run(credentials=[ALICE_KEY, TEAM_SUB]).credential == ALICE_KEY
    assert run(credentials=[TEAM_KEY, TEAM_SUB]).credential == TEAM_SUB
    assert run(credentials=[TEAM_KEY]).credential == TEAM_KEY
    # subscription only: no personal subscription, so the workspace's; none at all, so none.
    only = kind("subscription")
    assert run(stage_setting=only, credentials=[ALICE_KEY, TEAM_SUB]).credential == TEAM_SUB
    got = run(stage_setting=kind("subscription"), credentials=[ALICE_KEY, TEAM_KEY])
    assert (got.reason, got.detail) == ("no_credential", "no subscription credential for claude")
    # A pin overrides the kind entirely.
    assert run(stage_setting=Setting(TEAM_KEY.id, "subscription")).credential == TEAM_KEY


def test_among_several_matching_names_the_store_default_rule_picks() -> None:
    a, b = cred("byos/claude/alpha"), cred("byos/claude/beta")
    default = cred("byos/claude/default")
    assert run(credentials=[b, a]).credential == a
    assert run(credentials=[b, a, default]).credential == default


# --- personal store names -----------------------------------------------------------------


def test_a_personal_credential_has_a_reserved_store_name() -> None:
    name = personal_name(ALICE, "mine")
    assert is_personal(name) and NAME.fullmatch(name)
    assert personal_name(BOB, "mine") != name
    assert not is_personal("team") and not is_personal("p-team")
    with pytest.raises(ValueError):
        personal_name(ALICE, "x" * 30)


class _Listing:
    def __init__(self, names: list[str]) -> None:
        self.names = names

    def list(self, kind: str) -> list[dict[str, Any]]:
        return [{"name": n, "set": True, "updated_at": "t"} for n in self.names]


def test_the_unbound_pool_never_runs_a_job_on_a_personal_credential() -> None:
    def no_db() -> Any:
        raise AssertionError("nothing to look up")

    pool = StoreCredentialPool(_Listing([personal_name(ALICE, "mine")]), no_db)  # type: ignore[arg-type]
    assert pool.usable(["byok/anthropic"]) == ([], None)


# --- the store: rights, bindings, recording -----------------------------------------------

INSTALLATION = {
    "id": "inst-test",
    "cluster": {"name": "kind"},
    "namespaces": {"control_plane": "sortyard", "workers": "sortyard-jobs"},
    "storage": {"storage_class": "standard"},
    "ingress": {"host": "sortyard.invalid"},
    "auth_provider": {"kind": "oidc", "issuer": "https://auth.invalid/", "client_id": "c"},
}
SYSTEM = {"kind": "system", "id": "test"}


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


def join(conn: psycopg.Connection[Any], subject: str, role: str, ws: str = WS) -> Member:
    pid = p.ensure_principal(conn, "https://idp.test/", subject)
    return p.add_member(conn, ws, pid, role, actor=SYSTEM)


class FakeSecrets:
    def __init__(self) -> None:
        self.values: dict[str, dict[str, bytes]] = {}

    def put(self, slot: str, files: dict[str, bytes], revision: str | None = None) -> Any:
        self.values[slot] = files
        return {"set": True}

    def remove(self, slot: str) -> None:
        self.values.pop(slot, None)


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


TOKEN = {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat-test"}


@requires_postgres
def test_the_credential_rows_of_the_permissions_table(conn: psycopg.Connection[Any]) -> None:
    roles = {r: join(conn, r, r) for r in p.ROLES}
    secrets = FakeSecrets()
    # Workspace-shared: set, rotate and remove are an owner's or admin's.
    for role, actor in roles.items():
        allowed = role in ("owner", "admin")
        name = f"shared-{role}"
        if allowed:
            made, added = cp.set_credential(
                conn,
                actor,
                None,
                scope="workspace",
                provider="claude",
                kind="subscription",
                name=name,
                files=TOKEN,
                secrets=secrets,  # type: ignore[arg-type]
            )
            assert (made.id, made.scope, added) == (f"byos/claude/{name}", "workspace", True)
            again, added = cp.set_credential(
                conn,
                actor,
                None,
                scope="workspace",
                provider="claude",
                kind="subscription",
                name=name,
            )
            assert (again.id, added) == (made.id, False)  # rotated
            cp.remove_credential(conn, actor, None, made.id, secrets=secrets)  # type: ignore[arg-type]
        else:
            with refused("role"):
                cp.set_credential(
                    conn,
                    actor,
                    None,
                    scope="workspace",
                    provider="claude",
                    kind="subscription",
                    name=name,
                )
    assert secrets.values == {}
    # Own personal: set, rotate, remove by owner, admin and role=member; not a viewer.
    personal: dict[str, Credential] = {}
    for role, actor in roles.items():
        if role == "viewer":
            with refused("role"):
                cp.set_credential(
                    conn, actor, None, scope="personal", provider="codex", kind="key", name="mine"
                )
            continue
        made, added = cp.set_credential(
            conn,
            actor,
            None,
            scope="personal",
            provider="claude",
            kind="key",
            name="mine",
            files={"ANTHROPIC_API_KEY": "sk-test"},
            secrets=secrets,  # type: ignore[arg-type]
        )
        assert (made.scope, made.owner_id, added) == ("personal", actor.principal_id, True)
        assert is_personal(made.id.rpartition("/")[2]) and made.id in secrets.values
        assert not cp.set_credential(
            conn, actor, None, scope="personal", provider="claude", kind="key", name="mine"
        )[1]
        personal[role] = made
    # Another principal's personal credential: nobody acts on it, whatever their role.
    for role, actor in roles.items():
        for owner_role, theirs in personal.items():
            if owner_role == role:
                continue
            with refused("role" if role == "viewer" else "not_owner"):
                cp.remove_credential(conn, actor, None, theirs.id)
            with refused("role" if role == "viewer" else "not_owner"):
                cp.set_credential(
                    conn,
                    actor,
                    None,
                    scope="personal",
                    provider="claude",
                    kind="key",
                    name="mine",
                    owner_id=theirs.owner_id,
                )
    # An acting identity narrows: without the right it may not write its principal's own.
    twin = p.create_identity(conn, roles["member"], "twin", "twin", [p.VIEW])
    with refused("narrowed"):
        cp.remove_credential(conn, roles["member"], twin, personal["member"].id)
    cp.remove_credential(conn, roles["member"], None, personal["member"].id)
    # A credential of another workspace is not found from here.
    other = join(conn, "olga", "owner", OTHER_WS)
    with refused("not_found"):
        cp.remove_credential(conn, other, None, personal["owner"].id)
    # Each write left its paper trail; no value is in it.
    trail = conn.execute(
        "SELECT doc::text FROM sortyard.audit_log WHERE doc->'object'->>'kind' = 'model_credential'"
    ).fetchall()
    assert trail and not any("sk-" in r[0] for r in trail)


def _seed(conn: psycopg.Connection[Any]) -> tuple[Member, Member, Member]:
    owner = join(conn, "olivia", "owner")
    alice = join(conn, "alice", "member")
    bob = join(conn, "bob", "member")
    w = functools.partial(cp.set_credential, conn, owner, None, scope="workspace")
    w(provider="claude", kind="subscription", name="team")
    w(provider="codex", kind="subscription", name="team")
    cp.set_credential(
        conn, alice, None, scope="personal", provider="claude", kind="subscription", name="mine"
    )
    cp.set_credential(conn, bob, None, scope="personal", provider="codex", kind="key", name="mine")
    return owner, alice, bob


def _recorded(conn: psycopg.Connection[Any], run_id: str) -> tuple[Any, ...]:
    row = conn.execute(
        "SELECT principal_id, acting_identity_id, bound_by, inherited_from, provider,"
        " credential_id, credential_scope, credential_step, credential_reason"
        " FROM sortyard.run_binding WHERE id = %s",
        [run_id],
    ).fetchone()
    assert row is not None
    return tuple(row)


@requires_postgres
def test_review_resolves_independently_of_build(conn: psycopg.Connection[Any]) -> None:
    _, alice, bob = _seed(conn)
    alice_sub = f"byos/claude/{personal_name(alice.principal_id, 'mine')}"
    bob_key = f"byok/openai/{personal_name(bob.principal_id, 'mine')}"
    # The build is Alice's, on claude: her personal subscription.
    build = cp.bind_run(
        conn,
        workspace_id=WS,
        item_id="it-1",
        stage="build",
        principal_id=alice.principal_id,
        action="start",
    )
    got = cp.resolve_run(conn, build.id)
    assert (got.step, got.credential_id) == ("personal", alice_sub)
    assert _recorded(conn, build.id)[4:] == ("claude", alice_sub, "personal", "personal", None)
    # The review that follows inherits Alice's binding, and resolves on its own provider
    # (codex by default): Alice has no codex credential, so the workspace's.
    review = cp.inherit_run(conn, build.id, stage="review")
    got = cp.resolve_run(conn, review.id)
    assert (got.step, got.credential_id, got.scope) == ("workspace", "byos/codex/team", "workspace")
    # A review Bob starts is bound to Bob and uses his own credential, not the builder's.
    by_bob = cp.bind_run(
        conn,
        workspace_id=WS,
        item_id="it-1",
        stage="review",
        principal_id=bob.principal_id,
        action="review_start",
    )
    got = cp.resolve_run(conn, by_bob.id)
    assert (got.step, got.credential_id, got.scope) == ("personal", bob_key, "personal")
    # A stage pin on review changes the review, never the build.
    cp.put_setting(conn, WS, "stage", "review", Setting(credential_pin=alice_sub), actor=SYSTEM)
    assert cp.resolve_run(conn, review.id).reason == "pin_wrong_provider"
    # Bob's review: the pin is personal to Alice, which is named before its provider.
    assert cp.resolve_run(conn, by_bob.id).reason == "pin_unauthorized"
    assert cp.resolve_run(conn, build.id).credential_id == alice_sub
    # A stage configured to run review on claude: Alice's pin is hers, Bob may not use it.
    conn.execute(
        "INSERT INTO sortyard.provider_config (workspace_id, stage, provider, model, updated_by)"
        " VALUES (%s, 'review', 'claude', 'opus', %s)",
        [WS, Jsonb(SYSTEM)],
    )
    assert cp.resolve_run(conn, review.id).credential_id == alice_sub
    assert cp.resolve_run(conn, by_bob.id).reason == "pin_unauthorized"
    assert _recorded(conn, by_bob.id)[5:] == (None, None, "stage_pin", "pin_unauthorized")


@requires_postgres
def test_automatic_transitions_inherit_the_stored_binding(conn: psycopg.Connection[Any]) -> None:
    _, alice, bob = _seed(conn)
    twin = p.create_identity(conn, alice, "twin", "twin", [p.START_STAGE, p.VIEW])
    build = cp.bind_run(
        conn,
        workspace_id=WS,
        item_id="it-2",
        stage="build",
        principal_id=alice.principal_id,
        acting_identity_id=twin.id,
        action="start",
    )
    fix = cp.inherit_run(conn, build.id, stage="fix")
    retry = cp.inherit_run(conn, fix.id, stage="build")
    for r in (fix, retry):
        assert r.binding == build.binding and r.item_id == "it-2"
        stored = _recorded(conn, r.id)
        assert stored[:3] == (alice.principal_id, twin.id, "inherit")
        # The twin acts for Alice: her personal credential.
        assert cp.resolve_run(conn, r.id).scope == "personal"
    assert _recorded(conn, retry.id)[3] == fix.id
    # An unrelated item action by Bob does not rebind it: the stored binding stays Alice's.
    cp.put_setting(conn, WS, "item", "it-2", Setting(credential_kind="key"), actor=SYSTEM)
    assert cp.get_run(conn, retry.id).binding.principal_id == alice.principal_id  # type: ignore[union-attr]
    # A retry by Bob binds to Bob and uses his credentials (none for claude of his own).
    again = cp.bind_run(
        conn,
        workspace_id=WS,
        item_id="it-2",
        stage="build",
        principal_id=bob.principal_id,
        action="retry",
    )
    got = cp.resolve_run(conn, again.id)
    # Item kind `key`: Bob has no claude key and neither has the workspace.
    assert (got.step, got.reason) == ("none", "no_credential")
    assert _recorded(conn, again.id)[5:] == (None, None, "none", "no_credential")
    # Resolved, not enforced: revoking the twin holds nothing, the run resolves to none.
    p.revoke_identity(conn, alice, twin.id)
    assert cp.resolve_run(conn, retry.id).reason == "not_permitted"
    with refused("invalid"):
        cp.bind_run(
            conn,
            workspace_id=WS,
            item_id="it-2",
            stage="build",
            principal_id=bob.principal_id,
            action="resume",
        )


@requires_postgres
def test_removal_revokes_personal_credentials_and_pins_to_them_stop(
    conn: psycopg.Connection[Any],
) -> None:
    owner, alice, _ = _seed(conn)
    alice_sub = f"byos/claude/{personal_name(alice.principal_id, 'mine')}"
    cp.put_setting(conn, WS, "item", "it-3", Setting(credential_pin=alice_sub), actor=SYSTEM)
    build = cp.bind_run(
        conn,
        workspace_id=WS,
        item_id="it-3",
        stage="build",
        principal_id=alice.principal_id,
        action="start",
    )
    assert cp.resolve_run(conn, build.id).step == "item_pin"
    p.remove_member(conn, owner, None, alice.principal_id)
    gone = cp.get_credential(conn, alice_sub)
    assert gone is not None and gone.revoked_at is not None
    # Alice is no longer a member: her pin is not hers to use; and once she is back, revoked.
    assert cp.resolve_run(conn, build.id).reason == "pin_unauthorized"
    p.add_member(conn, WS, alice.principal_id, "member", actor=SYSTEM)
    assert cp.resolve_run(conn, build.id).reason == "pin_revoked"
    # A removed credential is a missing pin; the setting unset falls back to the order.
    cp.remove_credential(conn, owner, None, "byos/claude/team")
    cp.put_setting(
        conn, WS, "item", "it-3", Setting(credential_pin="byos/claude/team"), actor=SYSTEM
    )
    assert cp.resolve_run(conn, build.id).reason == "pin_missing"
    cp.put_setting(conn, WS, "item", "it-3", cp.UNSET, actor=SYSTEM)
    assert cp.resolve_run(conn, build.id).reason == "no_credential"


@requires_postgres
def test_a_pin_to_another_workspaces_credential_is_unauthorized(
    conn: psycopg.Connection[Any],
) -> None:
    _, alice, _ = _seed(conn)
    olga = join(conn, "olga", "owner", OTHER_WS)
    theirs, _ = cp.set_credential(
        conn, olga, None, scope="workspace", provider="claude", kind="key", name="theirs"
    )
    # Alice may be a member there too; the pin is still not of this run's workspace.
    p.add_member(conn, OTHER_WS, alice.principal_id, "admin", actor=SYSTEM)
    cp.put_setting(conn, WS, "stage", "build", Setting(credential_pin=theirs.id), actor=SYSTEM)
    build = cp.bind_run(
        conn,
        workspace_id=WS,
        item_id="it-4",
        stage="build",
        principal_id=alice.principal_id,
        action="start",
    )
    got = cp.resolve_run(conn, build.id)
    assert (got.step, got.reason, got.credential) == ("stage_pin", "pin_unauthorized", None)
    # Unpinned, another workspace's credential is never reached.
    cp.put_setting(conn, WS, "stage", "build", Setting(credential_kind="key"), actor=SYSTEM)
    assert cp.resolve_run(conn, build.id).reason == "no_credential"


class _Store:
    def __init__(self, names: dict[str, list[str]]) -> None:
        self.names = names

    def list(self, kind: str) -> list[dict[str, Any]]:
        return [{"name": n, "set": True} for n in self.names.get(kind, [])]


@requires_postgres
def test_the_stores_shared_credentials_are_synced_to_the_registry(
    conn: psycopg.Connection[Any],
) -> None:
    """A sign-in writes to the store, not the registry: `sync_shared` registers what the store
    holds for the workspace, never a personal store name, and drops what it no longer holds."""
    _, alice, _ = _seed(conn)
    alice_sub = f"byos/claude/{personal_name(alice.principal_id, 'mine')}"
    held = _Store(
        {
            "byos/claude": ["signed-in", personal_name(alice.principal_id, "mine")],
            "byok/openai": ["default"],
        }
    )
    found = cp.sync_shared(conn, WS, held)  # type: ignore[arg-type]
    assert sorted(found) == ["byok/openai/default", "byos/claude/signed-in"]
    by_id = {c.id: c for c in cp.credentials(conn, WS)}
    shared = {i for i, c in by_id.items() if c.scope == "workspace"}
    assert shared == {"byok/openai/default", "byos/claude/signed-in"}
    assert (by_id["byok/openai/default"].provider, by_id["byok/openai/default"].kind) == (
        "codex",
        "key",
    )
    # The shared credentials _seed registered and the store does not hold are dropped; the
    # personal ones stay.
    assert "byos/claude/team" not in by_id and alice_sub in by_id
    assert by_id[alice_sub].scope == "personal"
    # Another workspace's registered slot is not taken over.
    olga = join(conn, "olga", "owner", OTHER_WS)
    cp.set_credential(
        conn, olga, None, scope="workspace", provider="claude", kind="key", name="elsewhere"
    )
    with refused("credential_slot"):
        cp.sync_shared(conn, WS, _Store({"byok/anthropic": ["elsewhere"]}))  # type: ignore[arg-type]
