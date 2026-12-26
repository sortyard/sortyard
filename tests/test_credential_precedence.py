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

import contextlib
import dataclasses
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
from sortyard.secrets.slots import NAME, is_reserved, keys_of, personal_name
from sortyard.services.credential_pool import StoreCredentialPool
from tests.fences import Memory, MemoryValues, rising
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
    assert got.reason == "no_credential"
    assert got.detail == (
        "the build stage lacks a claude credential: no subscription credential for claude"
        " is the bound principal's or the workspace's"
    )
    # A pin overrides the kind entirely.
    assert run(stage_setting=Setting(TEAM_KEY.id, "subscription")).credential == TEAM_KEY


def test_among_several_matching_names_the_store_default_rule_picks() -> None:
    a, b = cred("byos/claude/alpha"), cred("byos/claude/beta")
    default = cred("byos/claude/default")
    assert run(credentials=[b, a]).credential == a
    assert run(credentials=[b, a, default]).credential == default


# --- personal store names -----------------------------------------------------------------


def test_a_personal_credential_has_a_reserved_store_name() -> None:
    name = personal_name(WS, ALICE, "mine")
    assert is_reserved(name) and NAME.fullmatch(name)
    assert personal_name(WS, BOB, "mine") != name
    # One principal's personal name differs from workspace to workspace.
    assert personal_name(OTHER_WS, ALICE, "mine") != name
    assert not is_reserved("team") and not is_reserved("p-team")
    with pytest.raises(ValueError):
        personal_name(WS, ALICE, "x" * 30)


class _Listing:
    def __init__(self, names: list[str]) -> None:
        self.names = names

    def list(self, kind: str) -> list[dict[str, Any]]:
        # Each listed with the value object its slot points at (R3), as `Slots.list` gives it.
        return [
            {"name": n, "set": True, "updated_at": "t", "generation": f"sortyard-credential-v-{n}"}
            for n in self.names
        ]


class _Registry:
    """A connection answering the registry's personal slots (and no capacity marks)."""

    def __init__(self, personal: list[str]) -> None:
        self.personal = personal

    def __enter__(self) -> _Registry:
        return self

    def __exit__(self, *_: Any) -> None:
        return None

    def transaction(self) -> contextlib.nullcontext[None]:
        return contextlib.nullcontext()

    def execute(self, sql: str, params: Any = None) -> Any:
        # No record of an earlier write (the audit log) names any slot.
        personal = "model_credential" in sql and "audit_log" not in sql
        rows = [(s,) for s in self.personal] if personal else []
        return type("Rows", (), {"fetchall": lambda _self: rows})()


def test_the_unbound_pool_never_runs_a_job_on_a_personal_credential() -> None:
    mine = personal_name(WS, ALICE, "mine")
    # A shared credential stored under a name of the reserved shape before the reservation
    # (the registry does not say it is personal) stays in the pool: a Job on it runs only on the
    # write it was chosen on (its seal), so a personal value stored under that name after the
    # shared one is removed is never run on (test_a_job_never_runs_on_a_write_made_after_it).
    legacy = "p-0123abcd-team"
    pool = StoreCredentialPool(
        _Listing([mine, legacy, "team"]),  # type: ignore[arg-type]
        lambda: _Registry([f"byok/anthropic/{mine}"]),  # type: ignore[arg-type,return-value]
    )
    assert [u["slot"] for u in pool.usable(["byok/anthropic"])[0]] == [
        f"byok/anthropic/{legacy}",
        "byok/anthropic/team",
    ]


def test_the_preflight_asks_the_pool_for_the_items_own_workspace() -> None:
    """The secret probe names the item's workspace to the pool: a credential of the credential
    workspace neither passes nor is named in the probe output of another workspace's item."""
    from dataclasses import replace
    from unittest.mock import MagicMock

    from sortyard.kernel.capabilities import KINDS, Need
    from sortyard.kernel.preflight import Preflight, ProbeResult, TaskNeeds
    from sortyard.lane import worker
    from tests.gap_registry import InMemoryGapRegistry
    from tests.worker_harness import LANE

    asked: list[Any] = []
    slot = "byok/anthropic/team"

    class Pool:
        def usable(self, kinds: Any, workspace: Any = None) -> Any:
            asked.append(workspace)
            mine = workspace == WS and "byok/anthropic" in kinds
            return ([{"slot": slot}] if mine else []), None

        def exhaust(self, slot: str, marker: str, until: str) -> None:
            raise AssertionError("not marked by a probe")

    jobs = MagicMock(secret_minted=lambda name: None)
    config = worker.WorkerConfig(agents={"build": ["a"], "fix": ["a"], "review": ["a"]})
    made = worker.probes(jobs, config, Pool())
    lane = replace(LANE, secrets=("ANTHROPIC_API_KEY",), defaults=())
    every = {**dict.fromkeys(KINDS, lambda need, lane: ProbeResult(True, "ok")), **made}

    def check(tenant: str) -> Any:
        preflight = Preflight(
            lookup=lambda t, item: TaskNeeds(lane, ("secret:ANTHROPIC_API_KEY",)),
            probes=every,
            gaps=InMemoryGapRegistry(),
        )
        return preflight.check({"tenant": tenant, "item": "it-1", "dispatch": 1})

    ours = check(WS)
    assert ours["outcome"] == "ready" and slot in ours["detail"]["probes"][0]["output"]
    theirs = check(OTHER_WS)
    (probe,) = theirs["detail"]["probes"]
    assert not probe["passed"] and slot not in probe["output"] and "team" not in probe["output"]
    assert asked == [WS, OTHER_WS]
    # Called with no workspace (a plain Probe), no stored credential stands in.
    assert not made["secret"](Need("secret", "ANTHROPIC_API_KEY"), lane).passed
    assert asked == [WS, OTHER_WS]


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
        _DB.update(connect=opener, values=MemoryValues())
        with opener(autocommit=True) as c:
            c.execute("INSERT INTO sortyard.installation (doc) VALUES (%s)", [Jsonb(INSTALLATION)])
            for ws in (WS, OTHER_WS):
                doc = {"id": ws, "installation_id": "inst-test", "name": ws, "slug": ws}
                c.execute("INSERT INTO sortyard.workspace (doc) VALUES (%s)", [Jsonb(doc)])
            yield c


def join(conn: psycopg.Connection[Any], subject: str, role: str, ws: str = WS) -> Member:
    pid = p.ensure_principal(conn, "https://idp.test/", subject)
    return p.add_member(conn, ws, pid, role, actor=SYSTEM)


# The test database's connect and the values every `FakeSecrets` of one test shares (set by
# the `conn` fixture): a slot's value is its pointer in the database (R3).
_DB: dict[str, Any] = {}


class FakeSecrets(Memory):
    """The credentials over the test's database, their values in memory."""

    def __init__(self) -> None:
        super().__init__(_DB["connect"], _DB["values"])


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


def _listed_revision(
    conn: psycopg.Connection[Any],
    actor: Member,
    scope: str,
    provider: str,
    kind: str,
    name: str,
    kw: dict[str, Any],
) -> int | None:
    """The revision the listing gives for the slot a write would go to: None for one never
    written (or a write the checks refuse before it reaches the slot)."""
    from sortyard.secrets import revision

    owner = (kw.get("owner_id") or actor.principal_id) if scope == "personal" else None
    try:
        slot = cp.slot_of(scope, owner, provider, kind, name, actor.workspace_id)
    except (ApiError, ValueError):
        return None
    found = revision.current(conn, slot)
    return found.revision if found and (found.pointer or found.deleted) else None


def remove(
    conn: psycopg.Connection[Any],
    actor: Member,
    identity: ActingIdentity | None,
    cid: str,
    **kw: Any,
) -> Credential:
    """`remove_credential` giving the slot revision the remover read (R3), while it holds a
    value."""
    from sortyard.secrets import revision

    found = revision.current(conn, cid)
    held = found.revision if found is not None and found.pointer is not None else None
    return cp.remove_credential(conn, actor, identity, cid, revision=held, **kw)


def put(
    conn: psycopg.Connection[Any],
    actor: Member,
    *,
    scope: str,
    provider: str,
    kind: str,
    name: str,
    secrets: FakeSecrets | None = None,
    identity: ActingIdentity | None = None,
    **kw: Any,
) -> tuple[Credential, bool]:
    """`set_credential` with a value of the credential's own keys, giving the slot revision a
    writer would have read from the listing (R3) when the slot was written before."""
    store_kind = cp.STORE_KIND[(provider, kind)]
    if "revision" not in kw:
        kw["revision"] = _listed_revision(conn, actor, scope, provider, kind, name, kw)
    return cp.set_credential(
        conn,
        actor,
        identity,
        scope=scope,
        provider=provider,
        kind=kind,
        name=name,
        files={k: f"sk-test-{k}" for k in keys_of(store_kind)},
        secrets=secrets if secrets is not None else FakeSecrets(),
        **kw,
    )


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
                secrets=secrets,
            )
            assert (made.id, made.scope, added) == (f"byos/claude/{name}", "workspace", True)
            again, added = put(
                conn,
                actor,
                scope="workspace",
                provider="claude",
                kind="subscription",
                name=name,
                secrets=secrets,
            )
            assert (again.id, added) == (made.id, False)  # rotated
            remove(conn, actor, None, made.id, secrets=secrets)
        else:
            with refused("role"):
                put(
                    conn,
                    actor,
                    scope="workspace",
                    provider="claude",
                    kind="subscription",
                    name=name,
                    secrets=secrets,
                )
    assert secrets.values == {}
    # Own personal: set, rotate, remove by owner, admin and role=member; not a viewer.
    personal: dict[str, Credential] = {}
    for role, actor in roles.items():
        if role == "viewer":
            with refused("role"):
                put(conn, actor, scope="personal", provider="codex", kind="key", name="mine")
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
            secrets=secrets,
        )
        assert (made.scope, made.owner_id, added) == ("personal", actor.principal_id, True)
        assert is_reserved(made.id.rpartition("/")[2]) and made.id in secrets.values
        assert not put(
            conn,
            actor,
            scope="personal",
            provider="claude",
            kind="key",
            name="mine",
            secrets=secrets,
        )[1]
        personal[role] = made
    # Another principal's personal credential: nobody acts on it, whatever their role.
    for role, actor in roles.items():
        for owner_role, theirs in personal.items():
            if owner_role == role:
                continue
            with refused("role" if role == "viewer" else "not_owner"):
                remove(conn, actor, None, theirs.id, secrets=secrets)
            with refused("role" if role == "viewer" else "not_owner"):
                put(
                    conn,
                    actor,
                    scope="personal",
                    provider="claude",
                    kind="key",
                    name="mine",
                    owner_id=theirs.owner_id,
                )
    # An acting identity narrows: without the right it may not write its principal's own.
    twin = p.create_identity(conn, roles["member"], "twin", "twin", [p.VIEW])
    with refused("narrowed"):
        remove(conn, roles["member"], twin, personal["member"].id, secrets=secrets)
    remove(conn, roles["member"], None, personal["member"].id, secrets=secrets)
    # A credential of another workspace is not found from here.
    other = join(conn, "olga", "owner", OTHER_WS)
    with refused("not_found"):
        remove(conn, other, None, personal["owner"].id, secrets=secrets)
    # Each write left its paper trail; no value is in it.
    trail = conn.execute(
        "SELECT doc::text FROM sortyard.audit_log WHERE doc->'object'->>'kind' = 'model_credential'"
    ).fetchall()
    assert trail and not any("sk-" in r[0] for r in trail)


def _seed(conn: psycopg.Connection[Any]) -> tuple[Member, Member, Member]:
    owner = join(conn, "olivia", "owner")
    alice = join(conn, "alice", "member")
    bob = join(conn, "bob", "member")
    w = functools.partial(put, conn, owner, scope="workspace")
    w(provider="claude", kind="subscription", name="team")
    w(provider="codex", kind="subscription", name="team")
    put(conn, alice, scope="personal", provider="claude", kind="subscription", name="mine")
    put(conn, bob, scope="personal", provider="codex", kind="key", name="mine")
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
    alice_sub = f"byos/claude/{personal_name(WS, alice.principal_id, 'mine')}"
    bob_key = f"byok/openai/{personal_name(WS, bob.principal_id, 'mine')}"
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
def test_a_provider_with_declared_secrets_and_no_stored_kind_resolves_to_no_credential(
    conn: psycopg.Connection[Any],
) -> None:
    """sy-changed-item-is-reviewed: a run on a provider in `declared` starts on none, whether a
    shared, a personal or no credential is stored; a pin, and a principal who may not start the
    stage, decide as they did; a provider not in `declared` is resolved as ever."""
    _, alice, bob = _seed(conn)

    def review(who: Member) -> cp.Run:
        return cp.bind_run(
            conn,
            workspace_id=WS,
            item_id="it-1",
            stage="review",
            principal_id=who.principal_id,
            action="review_start",
        )

    by_alice, by_bob = review(alice), review(bob)
    for run_ in (by_alice, by_bob):  # the shared subscription; Bob's personal key
        assert cp.resolve_run(conn, run_.id, declared=["claude"]).credential_id is not None
        got = cp.resolve_run(conn, run_.id, declared=["codex"])
        assert got.starts and got.credential_id is None
        assert _recorded(conn, run_.id)[4:] == ("codex", None, None, "none", None)
        assert "declared secrets" in cp.run_record(run_, got)["credential_detail"]
    # Only a key will do, and Alice has none, nor has the workspace.
    cp.put_setting(conn, WS, "item", "it-1", Setting(credential_kind="key"), actor=SYSTEM)
    assert cp.resolve_run(conn, by_alice.id).reason == "no_credential"
    assert cp.resolve_run(conn, by_alice.id, declared=["codex"]).starts
    # A pin never falls through, to the declared secrets either.
    cp.put_setting(conn, WS, "item", "it-1", Setting(credential_pin="byok/openai/x"), actor=SYSTEM)
    assert cp.resolve_run(conn, by_alice.id, declared=["codex"]).reason == "pin_missing"
    cp.put_setting(conn, WS, "item", "it-1", Setting(), actor=SYSTEM)
    by_viewer = review(join(conn, "vera", "viewer"))
    assert cp.resolve_run(conn, by_viewer.id, declared=["codex"]).reason == "not_permitted"


def test_a_run_on_declared_secrets_makes_no_job_on_a_provider_that_runs_on_stored_ones() -> None:
    """The stage's provider changed after its run resolved to declared secrets: no Job is made
    on a stored credential the run was not resolved to; on the provider it was, one is."""
    from sortyard.lane import worker

    run_ = {"credential_id": None, "credential_step": "none", "credential_reason": None}
    run_["provider"] = "codex"
    launcher = worker.Launcher.__new__(worker.Launcher)
    launcher._resolved = lambda *stay: run_
    launcher._jobs = {}  # type: ignore[assignment]
    launcher._config = worker.WorkerConfig(
        agents={},
        providers={
            "codex": worker.Provider(["codex"], ["CODEX_AUTH_JSON"]),
            "claude": worker.Provider(["claude"], ["TOKEN"], credentials=["byos/claude"]),
        },
    )
    for provider in ("codex", "claude"):
        made = {"provider": provider, "secrets": ["CODEX_AUTH_JSON"]}
        launcher._pinned = {"job": made}
        launcher._credentials = None
        if provider == "codex":
            got = launcher._on_run(WS, "it-1", "reviewing", 1, "job")
            assert got == {**made, "declared": "CODEX_AUTH_JSON"}
        else:
            with pytest.raises(LookupError, match="provider changed since"):
                launcher._on_run(WS, "it-1", "reviewing", 1, "job")
    # Its own provider, configured since to run on stored credentials: none was resolved.
    run_["provider"] = "claude"
    with pytest.raises(LookupError, match="configuration changed since"):
        launcher._on_run(WS, "it-1", "reviewing", 1, "job")


@pytest.mark.parametrize(
    ("provider", "secrets", "one"),
    [
        ("codex", ["OPENAI_API_KEY", "CODEX_AUTH_JSON"], "OPENAI_API_KEY"),  # the first listed
        ("codex", ["ANTHROPIC_API_KEY", "CODEX_AUTH_JSON"], "CODEX_AUTH_JSON"),
        ("codex", ["MODEL_API_KEY"], "MODEL_API_KEY"),
        ("codex", ["TRACE", "LLM_KEY"], "LLM_KEY"),  # an alias, by what it reads
        ("codex", ["ANTHROPIC_API_KEY", "CLAUDE_ALIAS"], None),  # another harness's alone
        ("claude", ["CODEX_AUTH_JSON", "CODEX_ACCESS_TOKEN"], None),
        ("codex", ["TRACE"], None),
        ("codex", [], None),
        # A setting is no credential, whatever provider it names, nor one an alias reads.
        ("codex", ["OPENAI_BASE_URL"], None),
        ("codex", ["OPENAI_ORG_ID"], None),
        ("codex", ["GATEWAY"], None),
        ("codex", ["LLM_REGION"], None),
        ("claude", ["ANTHROPIC_TRACE_LEVEL", "ANTHROPIC_MODEL"], None),
        ("claude", ["CLAUDE_CODE_MAX_OUTPUT_TOKENS"], None),
        ("claude", ["CLAUDE_CODE_API_KEY_HELPER_TTL_MS"], None),
        ("codex", ["OPENAI_ORG_ID", "LLM_KEY"], "LLM_KEY"),  # and never hides the credential
        ("codex", ["OPENAI_PROJECT_KEY"], "OPENAI_PROJECT_KEY"),
    ],
)
def test_the_one_declared_model_credential_of_a_template(
    provider: str, secrets: list[str], one: str | None
) -> None:
    """R1: which of a template's secrets a run on its provider's declared secrets is given. A
    template that declares none, or only imports a whole Secret, does not run on them."""
    from sortyard.lane import worker

    config = worker.WorkerConfig(
        agents={},
        providers={provider: worker.Provider(["agent"], secrets, env_from=["everything"])},
        secrets={
            "LLM_KEY": ("models", "api-key"),
            "CLAUDE_ALIAS": ("shared", "ANTHROPIC_API_KEY"),
            "TRACE": ("trace-settings", "level"),
            "GATEWAY": ("openai-base-url", "OPENAI_BASE_URL"),
            "LLM_REGION": ("models", "region"),
        },
    )
    assert worker.declared_credential(config, provider, secrets) == one
    assert worker.runs_on_declared(config, provider) == (one is not None)


LOGIN = ("worker-login", "data")


@pytest.mark.parametrize(
    ("provider", "declares", "mapped", "one"),
    [
        # Another provider's login under a neutral alias, and under this provider's own name.
        ("claude", "LOGIN_DATA", {"CODEX_AUTH_JSON": LOGIN, "LOGIN_DATA": LOGIN}, False),
        ("claude", "LOGIN_DATA", {"CODEX_ACCESS_TOKEN": LOGIN, "LOGIN_DATA": LOGIN}, False),
        ("claude", "LOGIN_DATA", {"OPENAI_API_KEY": LOGIN, "LOGIN_DATA": LOGIN}, False),
        ("codex", "LOGIN_DATA", {"CLAUDE_CODE_OAUTH_TOKEN": LOGIN, "LOGIN_DATA": LOGIN}, False),
        ("codex", "LOGIN_DATA", {"ANTHROPIC_AUTH_TOKEN": LOGIN, "LOGIN_DATA": LOGIN}, False),
        ("claude", "ANTHROPIC_API_KEY", {"CODEX_AUTH_JSON": LOGIN, "ANTHROPIC_API_KEY": LOGIN}, 0),
        ("claude", "MODEL_API_KEY", {"MODEL_API_KEY": ("codex-auth-json", "CODEX_AUTH_JSON")}, 0),
        # The default place of another provider's credential, mapped by nothing but the alias.
        ("claude", "LOGIN_DATA", {"LOGIN_DATA": ("codex-auth-json", "CODEX_AUTH_JSON")}, False),
        # Named for the other provider by its Secret, its key or another alias only.
        ("claude", "LLM_KEY", {"LLM_KEY": ("openai", "api-key")}, False),
        ("claude", "LLM_KEY", {"LLM_KEY": ("models", "codex")}, False),
        ("claude", "LLM_KEY", {"LLM_KEY": ("models", "k"), "CODEX_KEY": ("models", "k")}, False),
        # An endpoint is no credential, wherever it is read from.
        ("claude", "ANTHROPIC_BASE_URL", {"ANTHROPIC_BASE_URL": ("models", "url")}, False),
        # A setting's variable gives no credential, whatever its Secret and key are called.
        ("codex", "OPENAI_ORG_ID", {"OPENAI_ORG_ID": ("acme", "key")}, False),
        ("codex", "OPENAI_ORG_ID", {"OPENAI_ORG_ID": ("openai", "api-key")}, False),
        ("codex", "OPENAI_ORG_ID", {"OPENAI_ORG_ID": ("models", "token")}, False),
        ("codex", "OPENAI_ORG_ID", {"OPENAI_ORG_ID": ("shared", "OPENAI_API_KEY")}, False),
        ("codex", "OPENAI_ORG_ID", {"OPENAI_ORG_ID": LOGIN, "CODEX_AUTH_JSON": LOGIN}, False),
        ("claude", "ANTHROPIC_MODEL", {"ANTHROPIC_MODEL": ("models", "key")}, False),
        # Nor does another name of a setting's, by its Secret, its key or another alias; nor one
        # that nothing says is a credential.
        ("codex", "LLM", {"LLM": ("openai-org-id", "key")}, False),
        ("codex", "LLM_KEY", {"LLM_KEY": ("openai-org-id", "key")}, False),
        ("codex", "LLM_KEY", {"LLM_KEY": ("openai", "org-id")}, False),
        ("codex", "LLM", {"LLM": ("models", "key"), "OPENAI_ORG_ID": ("models", "key")}, False),
        ("codex", "OPENAI_SEAT", {"OPENAI_SEAT": ("openai", "key")}, False),
        # A key in a Secret called for where it is kept still is one.
        ("codex", "LLM_KEY", {"LLM_KEY": ("openai", "key")}, True),
        ("codex", "LLM_KEY", {"LLM_KEY": ("openai-gateway", "key")}, True),
        ("codex", "LLM", {"LLM": ("openai-project", "api-key")}, True),
        # This provider's own, under an alias; and a key the deployment gives both.
        ("codex", "LOGIN_DATA", {"CODEX_AUTH_JSON": LOGIN, "LOGIN_DATA": LOGIN}, True),
        ("claude", "LLM_KEY", {"LLM_KEY": ("models", "anthropic")}, True),
        (
            "claude",
            "ANTHROPIC_API_KEY",
            {"ANTHROPIC_API_KEY": ("models", "k"), "OPENAI_API_KEY": ("models", "k")},
            True,
        ),
    ],
)
def test_a_declared_secret_is_judged_by_what_it_reads_not_by_its_name(
    provider: str, declares: str, mapped: dict[str, tuple[str, str]], one: bool
) -> None:
    """R1: a template never runs on another provider's credential, whatever alias it declares."""
    from sortyard.lane import worker

    config = worker.WorkerConfig(
        agents={}, providers={provider: worker.Provider(["agent"], [declares])}, secrets=mapped
    )
    assert worker.declared_credential(config, provider, [declares]) == (declares if one else None)
    assert worker.runs_on_declared(config, provider) == bool(one)


@pytest.mark.parametrize(
    ("declares", "mapped", "kept"),
    [
        ("LOGIN_DATA", {"CLAUDE_CODE_OAUTH_TOKEN": LOGIN, "LOGIN_DATA": LOGIN}, False),
        ("MODEL_API_KEY", {"CLAUDE_CODE_OAUTH_TOKEN": LOGIN, "MODEL_API_KEY": LOGIN}, False),
        ("ANTHROPIC_API_KEY", {"CLAUDE_CODE_OAUTH_TOKEN": LOGIN, "ANTHROPIC_API_KEY": LOGIN}, 0),
        ("LOGIN_DATA", {"LOGIN_DATA": ("shared", "CLAUDE_CODE_OAUTH_TOKEN")}, False),
        ("CLAUDE_CODE_OAUTH_TOKEN", {}, False),
        ("LOGIN_DATA", {"LOGIN_DATA": ("claude-login", "data")}, False),  # not known to be a key
        ("ANTHROPIC_API_KEY", {}, True),
        ("LLM", {"LLM": ("models", "api-key")}, True),
        ("LLM", {"LLM": ("models", "k"), "MODEL_API_KEY": ("models", "k")}, True),
    ],
)
def test_a_declared_subscription_never_goes_through_the_lanes_gateway(
    declares: str, mapped: dict[str, tuple[str, str]], kept: bool
) -> None:
    """R1: the endpoint variables, the lane's plain one and the template's Secret-backed one,
    stay only beside an API key; a subscription's login under any alias gets neither."""
    from sortyard.lane import worker
    from tests.worker_harness import LANE

    secrets = [declares, "ANTHROPIC_BEDROCK_BASE_URL"]
    config = worker.WorkerConfig(
        agents={},
        providers={"claude": worker.Provider(["claude"], secrets)},
        secrets={**mapped, "ANTHROPIC_BEDROCK_BASE_URL": ("gateway-settings", "url")},
    )
    one = worker.declared_credential(config, "claude", secrets)
    assert one == declares
    chosen = {"provider": "claude", "agent": ["claude"], "secrets": secrets, "declared": one}
    lane = dataclasses.replace(LANE, env={"ANTHROPIC_BASE_URL": "https://gateway.test"})
    clean = worker.label_check(lambda secret: {})
    job = worker.manifest("job", lane, config, 600, {}, chosen, clean)
    (agent,) = [
        c for c in job["spec"]["template"]["spec"]["containers"] if c["name"] == worker.AGENT
    ]
    given = {e["name"] for e in agent["env"]}
    assert worker.model_bindings(job, config) == [declares]
    ends = {"ANTHROPIC_BASE_URL", "ANTHROPIC_BEDROCK_BASE_URL"}
    assert given & ends == (ends if kept else set())


@pytest.mark.parametrize("label", ["none", "credential", "unreadable"])
def test_a_job_on_a_declared_credential_is_given_that_one_alone(label: str) -> None:
    """R1: a Job on its provider's declared login: no other model credential, no endpoint
    variable beside a subscription, and no value of the credential store under its name."""
    from sortyard.lane import worker
    from tests.worker_harness import LANE

    config = worker.WorkerConfig(agents={}, providers={"codex": worker.Provider(["codex"])})

    def labels(secret: str) -> dict[str, str]:
        if secret == "codex-auth-json" and label == "unreadable":
            raise OSError("no answer")
        held = secret == "codex-auth-json" and label == "credential"
        return {"sortyard.io/credential": "true"} if held else {}

    chosen = {
        "provider": "codex",
        "agent": ["codex"],
        "secrets": ["CODEX_AUTH_JSON", "OPENAI_API_KEY"],
        "env_from": ["everything"],
        "declared": "CODEX_AUTH_JSON",
    }
    lane = dataclasses.replace(LANE, env={"OPENAI_BASE_URL": "https://gateway.test"})
    job = worker.manifest("job", lane, config, 600, {}, chosen, worker.label_check(labels))
    agent = next(
        c for c in job["spec"]["template"]["spec"]["containers"] if c["name"] == worker.AGENT
    )
    assert worker.model_bindings(job, config) == (["CODEX_AUTH_JSON"] if label == "none" else [])
    assert "envFrom" not in agent
    assert "OPENAI_BASE_URL" not in {e["name"] for e in agent["env"]}


@requires_postgres
def test_a_pin_of_a_kind_the_template_does_not_list_is_recorded_unresolved(
    conn: psycopg.Connection[Any],
) -> None:
    """sy-changed-item-is-reviewed: with the configured kinds known, a usable pin of another
    kind stops the run with its reason; one of a listed kind is used; an unusable one keeps its
    own reason."""
    _, alice, _ = _seed(conn)
    run_ = cp.bind_run(
        conn,
        workspace_id=WS,
        item_id="it-1",
        stage="review",
        principal_id=alice.principal_id,
        action="review_start",
    )
    pin = cp.resolve_run(conn, run_.id).credential_id
    assert pin is not None and pin.startswith("byos/codex/")
    for target, key in (("item", "it-1"), ("stage", "review")):
        cp.put_setting(conn, WS, target, key, Setting(credential_pin=pin), actor=SYSTEM)
        for kinds in ({"codex": list[str]()}, {"codex": ["byok/openai"]}):
            got = cp.resolve_run(conn, run_.id, declared=["codex"], kinds=kinds)
            assert (got.credential_id, got.reason) == (None, "pin_unsupported")
            assert _recorded(conn, run_.id)[5:] == (None, None, f"{target}_pin", "pin_unsupported")
        # A listed kind; and a provider with no template, which there is nothing to judge by.
        for kinds in ({"codex": ["byos/codex"]}, {}):
            assert cp.resolve_run(conn, run_.id, kinds=kinds).credential_id == pin
    cp.put_setting(conn, WS, "stage", "review", Setting(credential_pin="byos/x/y"), actor=SYSTEM)
    assert cp.resolve_run(conn, run_.id, kinds={"codex": []}).reason == "pin_missing"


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
    alice_sub = f"byos/claude/{personal_name(WS, alice.principal_id, 'mine')}"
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
    # Revoked, whether she is a member or back again.
    assert cp.resolve_run(conn, build.id).reason == "pin_revoked"
    p.add_member(conn, WS, alice.principal_id, "member", actor=SYSTEM)
    assert cp.resolve_run(conn, build.id).reason == "pin_revoked"
    # A removed credential is a missing pin; the setting unset falls back to the order.
    remove(conn, owner, None, "byos/claude/team", secrets=FakeSecrets())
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
    theirs, _ = put(conn, olga, scope="workspace", provider="claude", kind="key", name="theirs")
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
    alice_sub = f"byos/claude/{personal_name(WS, alice.principal_id, 'mine')}"
    held = _Store(
        {
            "byos/claude": ["signed-in", personal_name(WS, alice.principal_id, "mine")],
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
    put(conn, olga, scope="workspace", provider="claude", kind="key", name="elsewhere")
    assert cp.sync_shared(conn, WS, _Store({"byok/anthropic": ["elsewhere"]})) == []  # type: ignore[arg-type]
    assert cp.get_credential(conn, "byok/anthropic/elsewhere").workspace_id == OTHER_WS  # type: ignore[union-attr]


# --- the fixes of the review of this entry ------------------------------------------------


@requires_postgres
def test_a_slot_is_never_shared_and_a_personal_name_is_per_workspace(
    conn: psycopg.Connection[Any],
) -> None:
    """A principal keeps the same personal name in two workspaces (one store: two slots); a
    slot held by another credential (an 8-hex collision, another workspace's, or a value the
    store holds outside the registry) is refused, never written over."""
    alice = join(conn, "alice", "member")
    there = p.add_member(conn, OTHER_WS, alice.principal_id, "member", actor=SYSTEM)
    secrets = FakeSecrets()
    here_one, _ = put(
        conn, alice, scope="personal", provider="claude", kind="key", name="mine", secrets=secrets
    )
    there_one, _ = put(
        conn, there, scope="personal", provider="claude", kind="key", name="mine", secrets=secrets
    )
    assert here_one.id != there_one.id and {here_one.id, there_one.id} <= set(secrets.values)
    # Bob's slot, as an 8-hex collision would make it, held by Alice's credential: refused.
    bob = join(conn, "bob", "member")
    bobs = f"byok/anthropic/{personal_name(WS, bob.principal_id, 'mine')}"
    conn.execute(
        "UPDATE sortyard.model_credential SET id = %s, slot = %s WHERE id = %s",
        [bobs, bobs, here_one.id],
    )
    before = dict(secrets.values)
    with refused("credential_slot"):
        put(
            conn, bob, scope="personal", provider="claude", kind="key", name="mine", secrets=secrets
        )
    assert secrets.values == before
    # A value the store holds at a personal slot outside the registry is not taken over.
    stray = FakeSecrets()
    stray.put(
        f"byok/openai/{personal_name(WS, bob.principal_id, 'mine')}", {"OPENAI_API_KEY": b"y"}
    )
    with refused("credential_slot"):
        put(conn, bob, scope="personal", provider="codex", kind="key", name="mine", secrets=stray)


@requires_postgres
def test_no_credential_is_registered_without_its_value(conn: psycopg.Connection[Any]) -> None:
    alice = join(conn, "alice", "member")
    for files in ({}, {"ANTHROPIC_API_KEY": ""}, {"OTHER": "x"}):
        with refused("invalid"):
            cp.set_credential(
                conn,
                alice,
                None,
                scope="personal",
                provider="claude",
                kind="key",
                name="mine",
                files=files,
                secrets=FakeSecrets(),
            )
    assert cp.credentials(conn, WS) == []


def test_a_registered_credential_with_no_stored_value_is_not_used() -> None:
    held = {c.id for c in EVERY} - {ALICE_SUB.id}
    got = resolve(
        stage="build",
        provider="claude",
        binding=Binding(WS, ALICE),
        member=member(),
        identity=None,
        credentials=EVERY,
        stage_setting=pin(ALICE_SUB.id),
        now=NOW,
        stored=held,
    )
    assert (got.step, got.reason) == ("stage_pin", "pin_missing")
    got = resolve(
        stage="build",
        provider="claude",
        binding=Binding(WS, ALICE),
        member=member(),
        identity=None,
        credentials=EVERY,
        now=NOW,
        stored=held,
    )
    assert (got.step, got.credential_id) == ("personal", ALICE_KEY.id)


def test_a_project_scoped_member_resolves_on_an_item_of_its_project() -> None:
    scoped = Member(ALICE, WS, "member", "proj-a")

    def of(project: str | None, setting: Setting = cp.UNSET) -> cp.Resolution:
        return resolve(
            stage="build",
            provider="claude",
            binding=Binding(WS, ALICE),
            member=scoped,
            identity=None,
            credentials=EVERY,
            stage_setting=setting,
            now=NOW,
            project_id=project,
        )

    assert (of("proj-a").step, of("proj-a").credential_id) == ("personal", ALICE_SUB.id)
    assert of("proj-a", pin(TEAM_KEY.id)).credential_id == TEAM_KEY.id
    assert of("proj-b").reason == "not_permitted"
    assert of("proj-b", pin(TEAM_KEY.id)).reason == "pin_unauthorized"


def _admitted(conn: psycopg.Connection[Any], item: str, by: Member, project: str) -> None:
    from sortyard.api import store

    conn.execute(
        "INSERT INTO sortyard.item (workspace_id, id, project_id, title, risk_tier)"
        " VALUES (%s, %s, %s, 't', 'medium')",
        [WS, item, project],
    )
    actor = {"kind": "operator", "id": by.principal_id}
    store.audit(conn, WS, actor, "create", "item", item, None, {"id": item})


@requires_postgres
def test_the_lane_runtime_binds_and_resolves_each_model_stage_run(
    conn: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The production run path: each transition into building, fixing or reviewing binds its
    run (the admitter's start, then inherited, or a person's granted request) and resolves it;
    the transition records the binding and the credential's id and scope."""
    from unittest.mock import MagicMock

    from sortyard.lane import runtime

    _, alice, bob = _seed(conn)
    scoped = join(conn, "sam", "member")
    conn.execute(
        "UPDATE sortyard.workspace_member SET project_scope = 'proj-a' WHERE principal_id = %s",
        [scoped.principal_id],
    )
    _admitted(conn, "it-run", alice, "proj-a")
    _admitted(conn, "it-scoped", scoped, "proj-a")
    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr(
        runtime,
        "Ledger",
        lambda connect: MagicMock(record=lambda t, run=None, then=None: recorded.append(dict(t))),
    )
    connect = functools.partial(psycopg.connect, dbname=conn.info.dbname, autocommit=True)
    built = runtime.build(
        connect=connect,
        lanes={},
        github=MagicMock(),
        jobs=MagicMock(),
        config=MagicMock(providers=None),
        probes={"runner-pool": MagicMock()},
        choose=MagicMock(),
        stage_run=cp.stage_runs(connect),
    )

    def enter(state: str, dispatch: int, item: str = "it-run", **move: Any) -> dict[str, Any]:
        built.record(
            {
                "tenant": WS,
                "item": item,
                "state": state,
                "state_kind": "work",
                "owner": "executor",
                "dispatch": dispatch,
                "resumed": False,
                "detail": {},
                **move,
            }
        )
        return dict(recorded[-1]["detail"]["stage_run"])

    alice_sub = f"byos/claude/{personal_name(WS, alice.principal_id, 'mine')}"
    build = enter("building", 5)
    assert (build["principal_id"], build["bound_by"]) == (alice.principal_id, "start")
    assert (build["credential_id"], build["credential_scope"]) == (alice_sub, "personal")
    assert enter("building", 5) == build  # recorded again (a retried step): the same run
    review = enter("reviewing", 7)
    assert (review["bound_by"], review["inherited_from"]) == ("inherit", build["id"])
    assert (review["credential_id"], review["credential_scope"]) == ("byos/codex/team", "workspace")
    # A fix Bob asked for and the decision granted: bound to Bob (fix runs on claude, and
    # Bob's own credential is a codex key: the workspace's).
    asked = {"id": "req-1", "answer": "fix", "by": {"kind": "operator", "id": bob.principal_id}}
    granted = {"question": {"request": asked}, "answer": "fix", "source": "policy"}
    fix = enter("fixing", 9, decision=granted)
    assert (fix["principal_id"], fix["bound_by"]) == (bob.principal_id, "fix")
    assert (fix["credential_id"], fix["credential_scope"]) == ("byos/claude/team", "workspace")
    # A request the decision did not grant binds nothing: the next run inherits Bob's fix.
    refused_ = {"question": {"request": {**asked, "id": "req-2"}}, "answer": "escalate"}
    again = enter("building", 11, decision=refused_)
    assert (again["bound_by"], again["inherited_from"]) == ("inherit", fix["id"])
    rows = conn.execute(
        "SELECT count(*) FROM sortyard.run_binding WHERE item_id = 'it-run'"
    ).fetchone()
    assert rows is not None and rows[0] == 4
    # A project-scoped member who admitted an item of its project resolves on it.
    mine = enter("building", 5, item="it-scoped")
    assert (mine["credential_step"], mine["credential_reason"]) == ("workspace", None)
    # An item admitted by no principal of the workspace: no binding, the transition as it was.
    conn.execute(
        "INSERT INTO sortyard.item (workspace_id, id, project_id, title, risk_tier)"
        " VALUES (%s, 'it-legacy', 'proj-a', 't', 'medium')",
        [WS],
    )
    built.record(
        {
            "tenant": WS,
            "item": "it-legacy",
            "state": "building",
            "state_kind": "work",
            "owner": "executor",
            "dispatch": 3,
            "resumed": False,
            "detail": {},
        }
    )
    assert "stage_run" not in recorded[-1]["detail"]


# --- the fixes of the second review of this entry -----------------------------------------


class _WatchedSecrets(FakeSecrets):
    """A store whose write of a value looks, from another connection (the kernel's pool,
    `sync_shared`), at what the registry has committed for the slot written."""

    def __init__(self, dsn: str, fail: bool = False) -> None:
        super().__init__()
        self.dsn, self.fail = dsn, fail
        self.seen: list[tuple[Any, ...] | None] = []
        values, watch = self.store, self

        class Watched:
            def __getattr__(self, attr: str) -> Any:
                return getattr(values, attr)

            def create(self, ref: str, slot: str, files: Any) -> None:
                with psycopg.connect(watch.dsn) as other:
                    row = other.execute(
                        "SELECT scope, pending FROM sortyard.model_credential WHERE id = %s",
                        [slot],
                    ).fetchone()
                watch.seen.append(None if row is None else tuple(row))
                if watch.fail:
                    raise RuntimeError("the store is down")
                values.create(ref, slot, files)

        self.store = Watched()


@requires_postgres
def test_a_personal_value_is_written_only_once_its_row_is_committed(
    conn: psycopg.Connection[Any],
) -> None:
    alice = join(conn, "alice", "member")
    slot = f"byos/claude/{personal_name(WS, alice.principal_id, 'mine')}"
    broken = _WatchedSecrets(conn.info.dsn, fail=True)
    with pytest.raises(RuntimeError):
        put(
            conn,
            alice,
            scope="personal",
            provider="claude",
            kind="subscription",
            name="mine",
            secrets=broken,
        )
    # Committed as personal before the write: nothing reading the store takes it for shared.
    assert broken.seen == [("personal", True)]
    # The failed write leaves it pending: still personal, never resolved, not in the audit.
    pending = cp.get_credential(conn, slot)
    assert pending is not None and pending.pending and slot in cp.personal_slots(conn)
    got = resolve(
        stage="build",
        provider="claude",
        binding=Binding(WS, alice.principal_id),
        member=alice,
        identity=None,
        credentials=[pending],
        stage_setting=pin(slot),
    )
    assert got.reason == "pin_missing"
    got = resolve(
        stage="build",
        provider="claude",
        binding=Binding(WS, alice.principal_id),
        member=alice,
        identity=None,
        credentials=[pending],
    )
    assert got.reason == "no_credential"
    trail = conn.execute(
        "SELECT count(*) FROM sortyard.audit_log WHERE doc->'object'->>'id' = %s", [slot]
    ).fetchone()
    assert trail is not None and trail[0] == 0
    # A retry writes it and makes it usable, recorded as added.
    watched = _WatchedSecrets(conn.info.dsn)
    made, added = put(
        conn,
        alice,
        scope="personal",
        provider="claude",
        kind="subscription",
        name="mine",
        secrets=watched,
    )
    assert added and not made.pending and slot in watched.values
    assert watched.seen == [("personal", True)]
    # Rotation writes under the committed, usable row.
    _, added = put(
        conn,
        alice,
        scope="personal",
        provider="claude",
        kind="subscription",
        name="mine",
        secrets=watched,
    )
    assert not added and watched.seen[-1] == ("personal", False)
    # Inside a caller's transaction it refuses: its first commit would be the caller's.
    with conn.transaction(), pytest.raises(RuntimeError):
        put(conn, alice, scope="personal", provider="claude", kind="key", name="mine")


@requires_postgres
def test_removing_a_credential_removes_its_value_or_nothing(
    conn: psycopg.Connection[Any],
) -> None:
    alice = join(conn, "alice", "member")
    secrets = FakeSecrets()
    made, _ = put(
        conn, alice, scope="personal", provider="claude", kind="key", name="mine", secrets=secrets
    )
    with pytest.raises(TypeError):  # no store: no removal that would leave the value behind
        cp.remove_credential(conn, alice, None, made.id)  # type: ignore[call-arg]

    # The removal's compare-and-set refused (the slot found held by another workspace): the
    # row stays with the value, in the one transaction (R3).
    conn.execute(
        "UPDATE sortyard.credential_slot SET workspace_id = %s, revision = revision + 1"
        " WHERE slot = %s",
        [OTHER_WS, made.id],
    )
    with pytest.raises(ApiError):
        remove(conn, alice, None, made.id, secrets=secrets)
    assert made.id in cp.personal_slots(conn) and made.id in secrets.values
    conn.execute(
        "UPDATE sortyard.credential_slot SET workspace_id = %s, revision = revision + 1"
        " WHERE slot = %s",
        [WS, made.id],
    )
    remove(conn, alice, None, made.id, secrets=secrets)
    assert made.id not in secrets.values and cp.get_credential(conn, made.id) is None


@requires_postgres
def test_a_shared_slot_of_another_workspace_is_not_this_ones(
    conn: psycopg.Connection[Any],
) -> None:
    olga = join(conn, "olga", "owner", OTHER_WS)
    theirs, _ = put(conn, olga, scope="workspace", provider="claude", kind="key", name="team")
    with refused("credential_slot"):
        cp.check_shared_slot(conn, WS, theirs.id, stored=True, revision=None)
    cp.check_shared_slot(conn, OTHER_WS, theirs.id, stored=True, revision=None)
    cp.check_shared_slot(conn, WS, "byok/anthropic/unregistered", stored=True, revision=None)


@requires_postgres
def test_the_pool_and_the_listings_keep_out_of_another_workspaces_slots(
    conn: psycopg.Connection[Any],
) -> None:
    """A backing store reused after the credential workspace changed: what the registry holds
    as another workspace's is foreign to this one, like a personal credential; neither the
    workspace's listings nor the kernel's unbound pool use it."""
    olga = join(conn, "olga", "owner", OTHER_WS)
    owner = join(conn, "owen", "owner")
    alice = join(conn, "alice", "member")
    theirs, _ = put(conn, olga, scope="workspace", provider="claude", kind="key", name="theirs")
    ours, _ = put(conn, owner, scope="workspace", provider="claude", kind="key", name="ours")
    mine, _ = put(conn, alice, scope="personal", provider="claude", kind="key", name="mine")
    assert cp.foreign_slots(conn, WS) == {theirs.id, mine.id}
    assert cp.foreign_slots(conn, OTHER_WS) == {ours.id, mine.id}
    assert cp.foreign_slots(conn, None) == {theirs.id, ours.id, mine.id}
    stored = [c.id.rpartition("/")[2] for c in (theirs, ours, mine)] + ["unregistered"]

    @contextlib.contextmanager
    def connect() -> Iterator[psycopg.Connection[Any]]:
        yield conn

    def pool(workspace: str | None, job: str | None = None) -> list[str]:
        made = StoreCredentialPool(
            _Listing(stored),  # type: ignore[arg-type]
            connect,  # type: ignore[arg-type]
            workspace=workspace,
        )
        return sorted(u["slot"] for u in made.usable(["byok/anthropic"], job)[0])

    assert pool(WS) == ["byok/anthropic/ours", "byok/anthropic/unregistered"]
    # A Job of the credential workspace runs on its credentials; a Job of another workspace
    # on none of the store's, whatever the registry says of them.
    assert pool(WS, WS) == ["byok/anthropic/ours", "byok/anthropic/unregistered"]
    assert pool(WS, OTHER_WS) == []
    assert pool(None) == ["byok/anthropic/unregistered"]
    # The registry follows the store for this workspace, and leaves another's alone.
    secrets = FakeSecrets()
    for name in stored:
        secrets.put(
            f"byok/anthropic/{name}",
            {"ANTHROPIC_API_KEY": b"x"},
            fence=rising(f"byok/anthropic/{name}"),
        )
    assert cp.sync_shared(conn, WS, secrets) == [ours.id, "byok/anthropic/unregistered"]
    assert cp.get_credential(conn, theirs.id).workspace_id == OTHER_WS  # type: ignore[union-attr]


# --- the fixes of the fourth review of this entry -----------------------------------------


def test_the_launcher_asks_the_pool_for_the_jobs_own_workspace() -> None:
    """The kernel's launcher names the Job's workspace to the pool, so a Job of a workspace
    other than the credential workspace never runs on the store's credentials."""
    from unittest.mock import MagicMock

    from sortyard.kernel.preflight import CAPACITY_NEED
    from sortyard.lane import worker

    asked: list[Any] = []

    class Pool:
        def usable(self, kinds: Any, workspace: Any = None) -> Any:
            asked.append(workspace)
            return [], None

        def exhaust(self, slot: str, marker: str, until: str) -> None:
            raise AssertionError("not marked here")

    launcher = worker.Launcher.__new__(worker.Launcher)
    launcher._credentials = Pool()
    launcher._config = MagicMock(providers={})
    assert launcher._credential("claude", ["byok/anthropic"], OTHER_WS) is None
    assert (
        worker.capacity_back(
            Pool(),
            {"need": CAPACITY_NEED, "kinds": ["byok/anthropic"]},
            OTHER_WS,
        )
        is False
    )
    assert asked == [OTHER_WS, OTHER_WS]


def test_an_items_reads_withhold_another_principals_personal_credential() -> None:
    from sortyard.api.handlers import _own_runs

    run = {
        "id": "run-1",
        "principal_id": ALICE,
        "credential_id": "byos/claude/p-0123abcd-mine",
        "credential_scope": "personal",
        "credential_step": "personal",
    }
    shared = {**run, "credential_id": "byos/claude/team", "credential_scope": "workspace"}
    detail = {"stage_run": run, "rounds": [{"stage_run": run}]}
    alice, bob = {"kind": "operator", "id": ALICE}, {"kind": "operator", "id": BOB}
    assert _own_runs(detail, alice) == detail
    for other in (bob, {"kind": "agent", "id": ALICE}, {"kind": "operator"}):
        hidden = _own_runs(detail, other)
        assert hidden["stage_run"]["credential_id"] is None
        assert hidden["rounds"][0]["stage_run"]["credential_id"] is None
        assert hidden["stage_run"]["credential_scope"] == "personal"
    assert _own_runs({"stage_run": shared}, bob) == {"stage_run": shared}


@requires_postgres
def test_a_credential_write_and_a_registry_read_never_interleave(
    conn: psycopg.Connection[Any],
) -> None:
    """Every credential write holds the registry lock shared until it commits; `sync_shared`,
    the listings and the kernel's pool hold it exclusively from before they read the store. So a
    removal cannot drop an ownership row between a listing's store read and its registry read,
    and a write cannot commit between `sync_shared`'s store read and its bulk delete."""
    alice = join(conn, "alice", "member")
    owner = join(conn, "owen", "owner")
    secrets = FakeSecrets()
    made, _ = put(
        conn, alice, scope="personal", provider="claude", kind="key", name="mine", secrets=secrets
    )
    dsn = psycopg.conninfo.make_conninfo(dbname=conn.info.dbname)

    def blocked(what: Any) -> bool:
        conn.execute("SET lock_timeout = '300ms'")
        try:
            what()
        except (psycopg.errors.LockNotAvailable, ApiError) as error:
            if isinstance(error, ApiError):
                raise
            return True
        finally:
            conn.execute("RESET lock_timeout")
        return False

    with psycopg.connect(dsn) as writer:  # a write in flight
        cp.lock_for_write(writer)
        assert blocked(lambda: cp.sync_shared(conn, WS, secrets))

        @contextlib.contextmanager
        def connect() -> Iterator[psycopg.Connection[Any]]:
            yield conn

        pool = StoreCredentialPool(secrets, connect, workspace=WS)  # type: ignore[arg-type]
        assert blocked(lambda: pool.usable(["byok/anthropic"], WS))
        writer.rollback()
    with psycopg.connect(dsn) as reader:  # a listing or a sync in flight
        cp.lock_for_read(reader)
        assert blocked(lambda: remove(conn, alice, None, made.id, secrets=secrets))
        assert blocked(
            lambda: put(conn, owner, scope="workspace", provider="claude", kind="key", name="team")
        )
        reader.rollback()
    assert made.id in secrets.values and cp.get_credential(conn, made.id) is not None
    remove(conn, alice, None, made.id, secrets=secrets)
    assert made.id not in secrets.values


# --- the fixes of the sixth review of this entry ------------------------------------------


@requires_postgres
def test_a_claude_sign_in_reserves_its_slot_for_its_workspace(
    conn: psycopg.Connection[Any],
) -> None:
    """A Claude sign-in's Job writes the store directly, after the flow started: the slot is
    reserved for the workspace when the flow starts, so no other workspace (a backing store
    reused after the credential workspace changed) takes it in between; the reservation is not
    usable, is kept while the flow is on record, and becomes the credential on completion."""
    owner = join(conn, "owen", "owner")
    slot = "byos/claude/signed"
    cp.reserve_shared(conn, WS, slot, FakeSecrets())
    held = cp.get_credential(conn, slot)
    assert held is not None and (held.workspace_id, held.scope, held.pending) == (
        WS,
        "workspace",
        True,
    )
    cp.reserve_shared(conn, WS, slot, FakeSecrets())  # again: kept as it is
    # Another workspace neither registers, reserves nor writes it, nor syncs it in.
    for check in (
        lambda: cp.register_shared(conn, OTHER_WS, slot),
        lambda: cp.reserve_shared(conn, OTHER_WS, slot, FakeSecrets()),
        lambda: cp.check_shared_slot(conn, OTHER_WS, slot, stored=False, revision=None),
    ):
        with refused("credential_slot"):
            check()
    secrets = FakeSecrets()
    secrets.put(slot, {"CLAUDE_CODE_OAUTH_TOKEN": b"theirs"}, fence=rising(slot))
    assert cp.sync_shared(conn, OTHER_WS, secrets) == []
    secrets.remove(slot)  # the store holds nothing there again
    # Not usable while pending: neither unpinned nor pinned.
    found = cp.credentials(conn, WS)
    bound = Binding(WS, owner.principal_id)
    got = resolve(
        stage="build",
        provider="claude",
        binding=bound,
        member=owner,
        identity=None,
        credentials=found,
    )
    assert got.reason == "no_credential"
    pinned = resolve(
        stage="build",
        provider="claude",
        binding=bound,
        member=owner,
        identity=None,
        credentials=found,
        stage_setting=pin(slot),
    )
    assert pinned.reason == "pin_missing"
    # Kept by this workspace's sync while its flow is on record, dropped after.
    conn.execute(
        "INSERT INTO sortyard.sign_in_flow (workspace_id, flow_id, provider, name, state,"
        " expires_at, created_by) VALUES (%s, 'claude-f', 'claude', 'signed', 'pending',"
        " now() + interval '15 minutes', %s)",
        [WS, Jsonb(SYSTEM)],
    )
    assert cp.sync_shared(conn, WS, FakeSecrets()) == []
    assert cp.get_credential(conn, slot) is not None
    conn.execute("DELETE FROM sortyard.sign_in_flow")
    cp.sync_shared(conn, WS, FakeSecrets())
    assert cp.get_credential(conn, slot) is None
    # Completed: registered, usable.
    cp.reserve_shared(conn, WS, slot, FakeSecrets())
    assert cp.register_shared(conn, WS, slot).pending is False


@requires_postgres
def test_a_refused_slot_never_tells_whose_it_is_or_whether_a_value_is_stored(
    conn: psycopg.Connection[Any],
) -> None:
    """The workspace's credential API and sign-ins refuse a personal credential's slot, another
    workspace's, and a new name of the personal shape with one answer, so a refusal tells
    neither whose a slot is nor whether a personal value is stored there."""
    alice = join(conn, "alice", "member")
    olga = join(conn, "olga", "owner", OTHER_WS)
    secrets = FakeSecrets()
    mine, _ = put(
        conn, alice, scope="personal", provider="claude", kind="key", name="mine", secrets=secrets
    )
    theirs, _ = put(conn, olga, scope="workspace", provider="claude", kind="key", name="team")
    empty = f"byok/anthropic/{personal_name(WS, alice.principal_id, 'other')}"
    answers = set()
    for slot, stored in ((mine.id, True), (mine.id, False), (theirs.id, True), (empty, False)):
        try:
            cp.check_shared_slot(conn, WS, slot, stored=stored, revision=None)
        except ApiError as error:
            answers.add((error.reason_code, error.detail.replace(repr(slot), "<slot>")))
        else:
            raise AssertionError(f"{slot} was not refused")
    assert len(answers) == 1, answers
    assert cp.foreign_slot(conn, WS, mine.id, None) == cp.NOT_SHARED.format(slot=mine.id)
    assert cp.foreign_slot(conn, WS, theirs.id, None) == cp.NOT_SHARED.format(slot=theirs.id)


# --- the fixes of the ninth review of this entry ------------------------------------------


@requires_postgres
def test_a_value_stored_before_the_registry_is_the_workspace_that_wrote_it(
    conn: psycopg.Connection[Any],
) -> None:
    """Migration 0029 starts with an empty registry. A value the store held before it is
    adopted by the credential workspace only when the newest record of it (the audit log, a
    sign-in flow) is that workspace's, or there is none: one another workspace's credential API
    wrote, the credential workspace since changed, is registered as that workspace's, and is
    neither listed, run on, reserved nor written over here, before the sync or after it."""
    from sortyard.api.store import audit

    join(conn, "olga", "owner", OTHER_WS)
    join(conn, "owen", "owner")

    def wrote(ws: str, slot: str, action: str = "create") -> None:
        audit(conn, ws, SYSTEM, action, "credential", slot, None, None)

    theirs, ours, plain, gone = (f"byok/anthropic/{n}" for n in ("theirs", "ours", "plain", "gone"))
    wrote(OTHER_WS, theirs)
    wrote(WS, ours)
    wrote(OTHER_WS, gone)
    wrote(OTHER_WS, gone, "delete")  # removed by them, then stored again unaudited
    signed = "byos/claude/signed"  # a sign-in of theirs whose records were never finished
    conn.execute(
        "INSERT INTO sortyard.sign_in_flow (workspace_id, flow_id, provider, name, state,"
        " expires_at, ended_at, created_by) VALUES (%s, 'f-legacy', 'claude', 'signed',"
        " 'expired', now(), now(), %s)",
        [OTHER_WS, Jsonb(SYSTEM)],
    )
    secrets = FakeSecrets()
    for slot in (theirs, ours, plain, gone):
        secrets.put(slot, {"ANTHROPIC_API_KEY": b"x"}, fence=rising(slot))
    # The store holds that sign-in's write: its revision is the flow's id.
    secrets.put(signed, {"CLAUDE_CODE_OAUTH_TOKEN": b"x"}, writer="f-legacy", fence=rising(signed))

    @contextlib.contextmanager
    def connect() -> Iterator[psycopg.Connection[Any]]:
        yield conn

    def pool() -> list[str]:
        names = [s.rpartition("/")[2] for s in (theirs, ours, plain, gone)]
        made = StoreCredentialPool(
            _Listing(names),  # type: ignore[arg-type]
            connect,  # type: ignore[arg-type]
            workspace=WS,
        )
        return sorted(u["slot"] for u in made.usable(["byok/anthropic"], WS)[0])

    # Before any sync: not run on, not this workspace's to write or reserve.
    assert pool() == sorted([ours, plain, gone])
    assert cp.foreign_slots(conn, WS, cp.stored_revisions(secrets)) == {theirs, signed}
    for slot in (theirs, signed):
        with refused("credential_slot"):
            cp.check_shared_slot(conn, WS, slot, stored=True, revision=secrets.revisions.get(slot))
    with refused("credential_slot"):
        cp.reserve_shared(conn, WS, signed, secrets)
    assert cp.get_credential(conn, signed) is None
    # The sync adopts what this workspace wrote (or what nothing says another did), and
    # registers the rest as the workspace's that wrote it.
    assert cp.sync_shared(conn, WS, secrets) == sorted([gone, ours, plain])
    for slot in (theirs, signed):
        found = cp.get_credential(conn, slot)
        assert found is not None and (found.workspace_id, found.scope) == (OTHER_WS, "workspace")
    assert pool() == sorted([ours, plain, gone])
    assert cp.foreign_slots(conn, WS) == {theirs, signed}
    # The workspace that wrote it adopts it in turn, with no record against it.
    assert cp.sync_shared(conn, OTHER_WS, secrets) == sorted([signed, theirs])


# --- the fixes of the tenth review of this entry ------------------------------------------


@requires_postgres
def test_a_sign_in_flow_that_wrote_nothing_does_not_take_a_value_stored_before_the_registry(
    conn: psycopg.Connection[Any],
) -> None:
    """A sign-in flow is a record of a write only when the store holds that flow's write (the
    store's revision of the slot is the flow's id). A newer flow of another workspace for the
    same name that wrote nothing (pending, expired, cancelled) or whose write was written over
    since does not take the value this workspace's credential API wrote: the sync adopts it as
    this workspace's, the listings and the pool keep it, and the other workspace may not
    reserve it."""
    from sortyard.api.store import audit

    join(conn, "olga", "owner", OTHER_WS)
    join(conn, "owen", "owner")
    slots = {state: f"byos/claude/ours-{state}" for state in ("pending", "expired", "failed")}
    over = "byos/claude/ours-over"  # their sign-in wrote it, then ours wrote over it
    secrets = FakeSecrets()
    for slot in [*slots.values(), over]:
        audit(conn, WS, SYSTEM, "create", "credential", slot, None, None)
        secrets.put(slot, {"CLAUDE_CODE_OAUTH_TOKEN": b"x"}, fence=rising(slot))
    # Then another workspace's sign-ins of the same names, newer than our write.
    later = "now() + interval '1 minute'"
    for state, slot in [*slots.items(), ("complete", over)]:
        ended = "NULL" if state == "pending" else later
        conn.execute(
            "INSERT INTO sortyard.sign_in_flow (workspace_id, flow_id, provider, name, state,"
            f" expires_at, created_at, ended_at, created_by) VALUES (%s, %s, 'claude', %s, %s,"
            f" {later}, {later}, {ended}, %s)",
            [OTHER_WS, f"theirs-{state}", slot.rpartition("/")[2], state, Jsonb(SYSTEM)],
        )
    ours = sorted([*slots.values(), over])
    # What the store lists of each (its write's revision, when one was named).
    stored = {f"byos/claude/{e['name']}": e for e in secrets.list("byos/claude")}
    assert cp.foreign_slots(conn, WS, stored) == frozenset()
    assert cp.foreign_slots(conn, OTHER_WS, stored) == set(ours)
    for slot in ours:
        cp.check_shared_slot(conn, WS, slot, stored=True, revision=stored[slot].get("revision"))
        with refused("credential_slot"):
            cp.reserve_shared(conn, OTHER_WS, slot, secrets)
    assert cp.sync_shared(conn, WS, secrets) == ours
    for slot in ours:
        found = cp.get_credential(conn, slot)
        assert found is not None and (found.workspace_id, found.scope) == (WS, "workspace")


@requires_postgres
def test_the_shared_setter_never_writes_over_a_value_another_workspace_stored_before(
    conn: psycopg.Connection[Any],
) -> None:
    """A value stored before the registry that another workspace last wrote (the record of
    its write) is that workspace's: `set_credential` refuses a shared write there, as it does
    one at a registered slot of another's, and the value is left as it was. One this workspace
    wrote, or that nothing says another did, is the workspace's to rotate."""
    from sortyard.api.store import audit

    owen = join(conn, "owen", "owner")
    join(conn, "olga", "owner", OTHER_WS)
    theirs, ours = "byok/anthropic/theirs", "byok/anthropic/ours"
    audit(conn, OTHER_WS, SYSTEM, "create", "credential", theirs, None, None)
    audit(conn, WS, SYSTEM, "create", "credential", ours, None, None)
    secrets = FakeSecrets()
    for slot in (theirs, ours):
        secrets.put(slot, {"ANTHROPIC_API_KEY": b"before"}, fence=rising(slot))
    with refused("credential_slot"):
        put(
            conn,
            owen,
            scope="workspace",
            provider="claude",
            kind="key",
            name="theirs",
            secrets=secrets,
        )
    assert secrets.values[theirs] == {"ANTHROPIC_API_KEY": b"before"}
    assert cp.get_credential(conn, theirs) is None
    made, _ = put(
        conn, owen, scope="workspace", provider="claude", kind="key", name="ours", secrets=secrets
    )
    assert (made.workspace_id, made.scope) == (WS, "workspace")
    assert secrets.values[ours] != {"ANTHROPIC_API_KEY": b"before"}


# --- the acceptance flows, through the API (sy-credential-precedence-4) --------------------
#
# One per CASE of the item's spec: people sign in (a session each), set credentials and pins
# through the API, admit an item, the kernel service runs its stages on the fakes (the strict
# GitHub, cluster and engine fakes of tests/runtime_harness.py), and the run is read back with
# GET /items/{id}/runs.


def _signed_in(w: Any, subject: str, role: str, ws: str = WS) -> tuple[str, str]:
    """A person of ``ws`` with ``role``, signed in: (principal id, session token)."""
    from tests.test_principals import assertion

    with w.connect() as conn:
        pid = p.ensure_principal(conn, "https://idp.test/", subject)
        p.add_member(conn, ws, pid, role, actor=SYSTEM)
        session = p.start_session(conn, ws, assertion(subject))
        conn.commit()
    return pid, session.token


def _as(w: Any, token: str, method: str, rest: str, body: Any = None, ws: str = WS) -> Any:
    return w.api.call(method, f"/v1/workspaces/{ws}{rest}", body=body, token=token)


def _removal(w: Any, token: str, path: str) -> str:
    """``path`` with the revision the listing gives its credential (R3): what a removal gives."""
    for k in _as(w, token, "GET", "/credentials").body["kinds"]:
        for c in k["credentials"]:
            if f"/credentials/{k['kind']}/{c['name']}" == path:
                return f"{path}?revision={c['revision']}"
    return path


def _key(provider: str, kind: str) -> dict[str, str]:
    store_kind = cp.STORE_KIND[(provider, kind)]
    return {k: f"sk-flow-{provider}-{kind}-secret" for k in keys_of(store_kind)}


def _shared(w: Any, token: str, provider: str, kind: str, name: str = "team") -> str:
    """A workspace-shared credential set through setCredential: its id."""
    source, store_provider = cp.STORE_KIND[(provider, kind)].split("/")
    got = _as(
        w,
        token,
        "PUT",
        f"/credentials/{source}/{store_provider}/{name}",
        {"files": _key(provider, kind)},
    )
    assert got.status in (200, 201), got.body
    return f"{source}/{store_provider}/{name}"


def _personal(w: Any, pid: str, token: str, provider: str, kind: str, name: str = "mine") -> str:
    """One's own personal credential set through setPersonalCredential: its id."""
    got = _as(
        w,
        token,
        "PUT",
        f"/principals/{pid}/credentials/{provider}/{kind}/{name}",
        {"files": _key(provider, kind)},
    )
    assert got.status in (200, 201), got.body
    assert "sk-flow" not in str(got.body)
    return str(got.body["id"])


def _setting(
    w: Any, token: str, rest: str, pin: str | None = None, kind: str | None = None
) -> None:
    got = _as(w, token, "PUT", rest, {"credential_pin": pin, "credential_kind": kind})
    assert got.status == 200, got.body


def _flow(
    tmp_path: Any,
    phases: list[Any],
    check: Any,
    *,
    until: tuple[str, ...] = ("building",),
    review: str = "review",
    jobs_store: bool = False,
    stored: bool = False,
) -> None:
    """A world; each of ``phases`` in turn is a person flow through the API (called with the
    world, it answers the items it admitted), after which the kernel service runs until each
    item admitted so far has entered every state of ``until`` (or ended); then
    ``check(w)``. The API's credential store and the Jobs' cluster are two fakes here, so the
    kernel resolves against the credential registry (SORTYARD_CREDENTIAL_STORE: not the
    kubernetes store), and a stage run resolved to a credential makes no Job (its Jobs could
    not be given it). With ``jobs_store`` the kernel uses the Jobs' cluster's store instead,
    which holds a value at each slot the registry holds (written there after each phase), and
    each stage's provider runs the scripted agent on its stored credential: each stage's Job
    runs, on its run's resolved credential.
    With ``stored`` they are one, as the chart deploys them: the kernel
    reads the kubernetes store the API writes, of the API's credential workspace, and the
    stages' providers run on its credentials (claude on a Claude subscription or key, codex on
    a Codex subscription or key), so each Job is made with the stored credential it runs on."""
    import asyncio

    from tests.runtime_harness import Service, drive, world

    async def run() -> None:
        actions = {"build": "commit:feature.txt", "fix": "commit:fix.txt", "review": review}
        async with world(tmp_path, adopted=None, actions=actions, stored=stored) as w:
            if stored:
                w.env["SORTYARD_CREDENTIAL_WORKSPACE"] = WS
                _providers(w, actions)
            elif jobs_store:
                _jobs_store(w, actions)
            else:
                w.env["SORTYARD_CREDENTIAL_STORE"] = "registry"
            items: list[str] = []

            def entered() -> bool:
                states = w.states()
                return all(
                    states.get(item) in ENDED or all(state in w.path(item) for state in until)
                    for item in items
                )

            service = Service(w)
            try:
                for phase in phases:
                    items += phase(w)
                    if jobs_store:
                        _mirror(w)
                    await drive(w, service, entered, f"{items} entered {until}")
            finally:
                await service.kill()
            check(w)
            if jobs_store:
                # The pool reads a byos/claude credential (kernel-side) to tell one of the
                # retired format (tests/test_lane_worker.py `_allow_claude_reads`).
                w.cluster.secret_data_reads = w.cluster.foreign_secret_reads = 0

    asyncio.run(run())


ENDED = {"merged", "escalated", "withdrawn"}

_DISPATCH = r"""
import json, os, sys
python, agent, seen, actions, stage = sys.argv[1:6]
os.execv(python, [python, agent, seen + "-" + stage, json.loads(actions)[stage]])
"""


def _jobs_store(w: Any, actions: dict[str, str]) -> None:
    """The kernel on the Jobs' cluster's credential store (the chart's Secrets), the
    credential workspace this one, and each provider a template running the scripted agent
    (``actions`` by stage) on its stored credentials."""
    import json
    import sys

    from tests.fake_jobs import add_credential_secrets
    from tests.worker_harness import agent_command

    add_credential_secrets(w.cluster)
    w.env["SORTYARD_CREDENTIAL_WORKSPACE"] = WS
    root = w.root
    agent = agent_command(root, "review")  # writes the scripted agent
    (root / "dispatch.py").write_text(_DISPATCH)
    argv = [sys.executable, str(root / "dispatch.py"), sys.executable, agent[1], agent[2]]
    argv += [json.dumps(actions), "{stage}"]
    templates = "".join(
        f"[providers.{provider}]\nargv = {json.dumps(argv)}\ncredentials = {json.dumps(kinds)}\n"
        f'[providers.{provider}.credential-paths]\n"byos/codex" = "/home/agent/.codex/auth.json"\n'
        for provider, kinds in (
            ("claude", ["byos/claude", "byok/anthropic"]),
            ("codex", ["byos/codex", "byok/openai"]),
        )
    )
    (root / "worker.toml").write_text(
        f'git-url = "{root.as_uri()}/{{repository}}.git"\n'
        f'[services]\ncluster-api = "{w.cluster.url}/healthz"\n[agents]\n' + templates
    )


def _mirror(w: Any) -> None:
    """The value object each slot the registry holds a written credential at points to (R3),
    made in the Jobs' cluster's store too (the API wrote it to a store of its own)."""
    from sortyard.secrets.kubernetes import KubernetesCredentialStore
    from tests.test_claude_signin import client

    store_ = KubernetesCredentialStore(client(w.cluster))
    with psycopg.connect(w.api.conninfo) as conn:
        pointed = conn.execute(
            "SELECT s.slot, s.pointer FROM sortyard.model_credential c"
            " JOIN sortyard.credential_slot s ON s.slot = c.slot"
            " WHERE NOT c.pending AND s.pointer IS NOT NULL"
        ).fetchall()
    answered = w.cluster.secret_data_answers  # the test's own writes, not the kernel's reads
    for slot, ref in pointed:
        (key,) = keys_of(slot.rpartition("/")[0])
        store_.create(ref, slot, {key: f"value-of-{slot}".encode()})
    w.cluster.secret_data_answers = answered


def _providers(w: Any, actions: dict[str, str]) -> None:
    """The deployment's provider templates, each the scripted agent of its stage (claude
    builds, codex reviews), on the stored credentials of its provider."""
    import json
    import tomllib

    from tests.worker_harness import agent_command

    config = w.root / "worker.toml"
    held = tomllib.loads(config.read_text())
    build = agent_command(w.root, actions["build"], "build")
    review = agent_command(w.root, actions["review"], "review")
    config.write_text(
        config.read_text()
        + "[providers.claude]\n"
        + f"argv = {json.dumps([*build, '--model', '{model}'])}\n"
        + 'credentials = ["byos/claude", "byok/anthropic"]\n'
        + "[providers.codex]\n"
        + f"argv = {json.dumps([*review, '-m', '{model}'])}\n"
        + 'credentials = ["byos/codex", "byok/openai"]\n'
        + 'credential-paths = { "byos/codex" = "/home/worker/.codex/auth.json" }\n'
    )
    assert "providers" not in held  # the world's own config names none


def _admit(w: Any, token: str, item: str) -> str:
    from tests.runtime_harness import REPO, spec

    body = {
        "id": item,
        "project_id": "proj-a",
        "title": f"Item {item}",
        "lane": "walwarden",
        "repository": REPO,
        "spec": spec(),
        "needs": ["secret:MODEL_API_KEY"],
    }
    got = _as(w, token, "POST", "/items", body)
    assert got.status == 201, got.body
    return item


def _runs(w: Any, token: str, item: str, state: str) -> list[dict[str, Any]]:
    """The recorded runs of ``item``'s stays in ``state`` (their `stage_run`), read by
    ``token``'s person through GET /items/{id}/runs."""
    got = _as(w, token, "GET", f"/items/{item}/runs")
    assert got.status == 200, got.body
    assert "sk-flow" not in str(got.body)  # no secret value is ever read back
    return [
        r["detail"]["stage_run"]
        for r in got.body["items"]
        if r["state"] == state and "stage_run" in (r.get("detail") or {})
    ]


def _first(w: Any, token: str, item: str, state: str = "building") -> dict[str, Any]:
    found = _runs(w, token, item, state)
    assert found, f"no {state} run recorded for {item}"
    return found[0]


def _resolved(run: dict[str, Any]) -> tuple[Any, ...]:
    return (run["credential_id"], run["credential_scope"], run["credential_step"])


People = dict[str, tuple[str, str]]


def _people(w: Any, *who: tuple[str, str]) -> People:
    return {subject: _signed_in(w, subject, role) for subject, role in who}


@requires_postgres
def test_case_1_pin_then_personal_then_shared_then_none_which_names_what_it_lacks(
    tmp_path: Any,
) -> None:
    """CASE 1: with neither pin a build runs on the bound principal's personal credential for
    the stage's provider, else the workspace's shared one, else none, and the run says what
    the stage lacks (provider and stage named); an item pin beats both, a stage pin beats
    all."""
    folk: People = {}

    def nothing(w: Any) -> list[str]:
        folk.update(_people(w, ("olivia", "owner"), ("alice", "member")))
        return [_admit(w, folk["alice"][1], "CP1-NONE")]

    def shared(w: Any) -> list[str]:
        _shared(w, folk["olivia"][1], "claude", "subscription", "team")
        return [_admit(w, folk["alice"][1], "CP1-SHARED")]

    def personal(w: Any) -> list[str]:
        alice, token = folk["alice"]
        folk["mine"] = (_personal(w, alice, token, "claude", "key"), "")
        return [_admit(w, token, "CP1-PERSONAL")]

    def item_pin(w: Any) -> list[str]:
        folk["other"] = (_shared(w, folk["olivia"][1], "claude", "key", "spare"), "")
        item = _admit(w, folk["alice"][1], "CP1-ITEM-PIN")
        _setting(w, folk["alice"][1], f"/items/{item}/credential-settings", folk["other"][0])
        return [item]

    def stage_pin(w: Any) -> list[str]:
        _setting(w, folk["olivia"][1], "/credential-settings/build", "byos/claude/team")
        return [_admit(w, folk["alice"][1], "CP1-STAGE-PIN")]

    def check(w: Any) -> None:
        token = folk["alice"][1]
        none = _first(w, token, "CP1-NONE")
        assert _resolved(none) == (None, None, "none")
        assert none["credential_reason"] == "no_credential"
        assert (none["stage"], none["provider"]) == ("build", "claude")
        assert "build stage" in none["credential_detail"]
        assert "claude credential" in none["credential_detail"]
        assert _resolved(_first(w, token, "CP1-SHARED")) == (
            "byos/claude/team",
            "workspace",
            "workspace",
        )
        mine = _first(w, token, "CP1-PERSONAL")
        assert _resolved(mine) == (folk["mine"][0], "personal", "personal")
        assert mine["principal_id"] == folk["alice"][0] and mine["bound_by"] == "start"
        pinned = _first(w, token, "CP1-ITEM-PIN")
        assert _resolved(pinned) == (folk["other"][0], "workspace", "item_pin")
        assert _resolved(_first(w, token, "CP1-STAGE-PIN")) == (
            "byos/claude/team",
            "workspace",
            "stage_pin",
        )

    _flow(tmp_path, [nothing, shared, personal, item_pin, stage_pin], check)


@requires_postgres
def test_case_2_a_stage_pin_beats_an_item_pin_never_merged(tmp_path: Any) -> None:
    """CASE 2: an item pinned to one credential, its stage to another: the stage pin is used,
    whole; the item pin is not merged into it (nor its kind)."""
    folk: People = {}

    def flow(w: Any) -> list[str]:
        folk.update(_people(w, ("olivia", "owner"), ("alice", "member")))
        owner = folk["olivia"][1]
        team = _shared(w, owner, "claude", "subscription", "team")
        spare = _shared(w, owner, "claude", "key", "spare")
        _setting(w, owner, "/credential-settings/build", team)
        item = _admit(w, folk["alice"][1], "CP2")
        _setting(w, folk["alice"][1], f"/items/{item}/credential-settings", spare, "key")
        return [item]

    def check(w: Any) -> None:
        run = _first(w, folk["alice"][1], "CP2")
        assert _resolved(run) == ("byos/claude/team", "workspace", "stage_pin")

    _flow(tmp_path, [flow], check)


@requires_postgres
def test_case_3_an_unusable_pin_stops_the_stage_with_its_reason_and_never_falls_through(
    tmp_path: Any,
) -> None:
    """CASE 3: an item pinned to a missing credential, a removed (revoked) member's, one of
    another provider, another principal's personal one: each run stops with its reason and
    uses no credential, though usable personal and shared ones are there."""
    folk: People = {}

    def flow(w: Any) -> list[str]:
        folk.update(_people(w, ("olivia", "owner"), ("alice", "member"), ("bob", "member")))
        owner, (alice, alice_t), (bob, bob_t) = folk["olivia"][1], folk["alice"], folk["bob"]
        _shared(w, owner, "claude", "subscription", "team")
        _personal(w, alice, alice_t, "claude", "subscription")
        codex = _shared(w, owner, "codex", "key", "team")
        bobs = _personal(w, bob, bob_t, "claude", "key")
        # A member removed: its personal credentials are revoked.
        carol, carol_t = _signed_in(w, "carol", "member")
        carols = _personal(w, carol, carol_t, "claude", "key")
        with w.connect() as conn:
            owner_member = p.member(conn, WS, folk["olivia"][0])
            assert owner_member is not None
            p.remove_member(conn, owner_member, None, carol)
            # Another workspace's credential (this installation's API keeps its store for this
            # workspace alone, so it is registered there directly).
            cp.register_shared(conn, OTHER_WS, "byos/claude/elsewhere")
            conn.commit()
        pins = {
            "CP3-MISSING": "byos/claude/never-set",
            "CP3-REVOKED": carols,
            "CP3-PROVIDER": codex,
            "CP3-THEIRS": bobs,
            "CP3-ELSEWHERE": "byos/claude/elsewhere",
        }
        for item, pin in pins.items():
            _admit(w, alice_t, item)
            _setting(w, alice_t, f"/items/{item}/credential-settings", pin)
        return list(pins)

    def check(w: Any) -> None:
        token = folk["alice"][1]
        reasons = {
            "CP3-MISSING": "pin_missing",
            "CP3-REVOKED": "pin_revoked",
            "CP3-PROVIDER": "pin_wrong_provider",
            "CP3-THEIRS": "pin_unauthorized",
            "CP3-ELSEWHERE": "pin_unauthorized",
        }
        for item, reason in reasons.items():
            run = _first(w, token, item)
            assert (run["credential_id"], run["credential_scope"]) == (None, None), item
            assert (run["credential_step"], run["credential_reason"]) == ("item_pin", reason)
            assert run["credential_detail"], item

    _flow(tmp_path, [flow], check)


@requires_postgres
def test_a_personal_pin_that_stops_a_stage_is_not_named_to_the_items_readers(
    tmp_path: Any,
) -> None:
    """Alice pins her own personal Codex key on her item; its build runs on Claude, so the pin
    stops it (pin_wrong_provider). Bob reads the item's runs: the reason is there, and what the
    run lacks, but not Alice's personal credential's id, which is hers alone; nor in Alice's
    read, which every reader of the item gets."""
    folk: People = {}

    def flow(w: Any) -> list[str]:
        folk.update(_people(w, ("olivia", "owner"), ("alice", "member"), ("bob", "member")))
        alice, alice_t = folk["alice"]
        folk["pin"] = (_personal(w, alice, alice_t, "codex", "key"), "")
        item = _admit(w, alice_t, "CP3-OWN")
        _setting(w, alice_t, f"/items/{item}/credential-settings", folk["pin"][0])
        return [item]

    def check(w: Any) -> None:
        pinned = folk["pin"][0]
        assert is_reserved(pinned.rpartition("/")[2])
        for subject in ("bob", "alice"):
            got = _as(w, folk[subject][1], "GET", "/items/CP3-OWN/runs")
            assert got.status == 200, got.body
            assert pinned not in str(got.body), subject
            assert pinned.rpartition("/")[2] not in str(got.body), subject
            run = _first(w, folk[subject][1], "CP3-OWN")
            assert (run["credential_id"], run["credential_scope"]) == (None, None)
            assert (run["credential_step"], run["credential_reason"]) == (
                "item_pin",
                "pin_wrong_provider",
            )
            assert "personal credential" in run["credential_detail"], run
            assert "claude" in run["credential_detail"], run

    _flow(tmp_path, [flow], check)


@requires_postgres
def test_case_4_no_fall_through_to_another_principals_or_workspaces_credential(
    tmp_path: Any,
) -> None:
    """CASE 4: Bob holds a personal Claude credential and another workspace a shared one;
    Alice's build, with neither her own nor this workspace's, uses none of them."""
    folk: People = {}

    def flow(w: Any) -> list[str]:
        folk.update(_people(w, ("olivia", "owner"), ("alice", "member"), ("bob", "member")))
        bob, bob_t = folk["bob"]
        _personal(w, bob, bob_t, "claude", "subscription")
        _personal(w, bob, bob_t, "claude", "key", "spare")
        with w.connect() as conn:
            cp.register_shared(conn, OTHER_WS, "byos/claude/elsewhere")
            conn.commit()
        return [_admit(w, folk["alice"][1], "CP4")]

    def check(w: Any) -> None:
        run = _first(w, folk["alice"][1], "CP4")
        assert _resolved(run) == (None, None, "none")
        assert run["credential_reason"] == "no_credential"
        assert run["principal_id"] == folk["alice"][0]

    _flow(tmp_path, [flow], check)


@requires_postgres
def test_case_5_credential_kind_by_specificity_and_prefer_subscription(tmp_path: Any) -> None:
    """CASE 5: the stage's kind if set, else the item's, else prefer_subscription, never merged;
    prefer_subscription takes a subscription in the scope if there is one, else a key; a pin
    overrides the kind."""
    folk: People = {}

    def unset(w: Any) -> list[str]:
        folk.update(_people(w, ("olivia", "owner"), ("alice", "member")))
        owner, alice_t = folk["olivia"][1], folk["alice"][1]
        _shared(w, owner, "claude", "subscription", "team")
        _shared(w, owner, "claude", "key", "team")
        items = [_admit(w, alice_t, "CP5-DEFAULT"), _admit(w, alice_t, "CP5-ITEM-KEY")]
        _setting(w, alice_t, "/items/CP5-ITEM-KEY/credential-settings", None, "key")
        return items

    def stage_kind(w: Any) -> list[str]:
        owner, alice_t = folk["olivia"][1], folk["alice"][1]
        _setting(w, owner, "/credential-settings/build", None, "subscription")
        item = _admit(w, alice_t, "CP5-STAGE-SUB")
        _setting(w, alice_t, f"/items/{item}/credential-settings", None, "key")
        pinned = _admit(w, alice_t, "CP5-PIN")
        _setting(w, alice_t, f"/items/{pinned}/credential-settings", "byok/anthropic/team")
        return [item, pinned]

    def only_key(w: Any) -> list[str]:
        owner, alice_t = folk["olivia"][1], folk["alice"][1]
        _setting(w, owner, "/credential-settings/build", None, None)
        gone = _as(w, owner, "DELETE", _removal(w, owner, "/credentials/byos/claude/team"))
        assert gone.status == 204, gone.body
        return [_admit(w, alice_t, "CP5-PREFER-KEY")]

    def check(w: Any) -> None:
        token = folk["alice"][1]
        sub = ("byos/claude/team", "workspace", "workspace")
        key = ("byok/anthropic/team", "workspace", "workspace")
        assert _resolved(_first(w, token, "CP5-DEFAULT")) == sub  # prefer_subscription
        assert _resolved(_first(w, token, "CP5-ITEM-KEY")) == key  # item key, stage unset
        assert _resolved(_first(w, token, "CP5-STAGE-SUB")) == sub  # item key, stage sub
        # The stage asks for a subscription; the item's pin to a key overrides the kind.
        assert _resolved(_first(w, token, "CP5-PIN")) == (
            "byok/anthropic/team",
            "workspace",
            "item_pin",
        )
        assert _resolved(_first(w, token, "CP5-PREFER-KEY")) == key  # no subscription: a key

    _flow(tmp_path, [unset, stage_kind, only_key], check)


@requires_postgres
def test_case_6_review_resolves_independently_of_build(tmp_path: Any) -> None:
    """CASE 6: review runs on Codex and the build on Claude: each run gets its provider's
    credential; with a review pin of its own, the review uses that, the build does not."""
    folk: People = {}

    def flow(w: Any) -> list[str]:
        folk.update(_people(w, ("olivia", "owner"), ("alice", "member")))
        owner, (alice, alice_t) = folk["olivia"][1], folk["alice"]
        config = {"provider": "codex", "model": "gpt-5", "effort": None}
        got = _as(w, owner, "PUT", "/provider-config/review", config)
        assert got.status == 200, got.body
        _shared(w, owner, "claude", "subscription", "team")
        _shared(w, owner, "codex", "subscription", "team")
        folk["review-pin"] = (_shared(w, owner, "codex", "key", "reviewer"), "")
        folk["mine"] = (_personal(w, alice, alice_t, "codex", "subscription"), "")
        first = _admit(w, alice_t, "CP6-PROVIDER")
        return [first]

    def pinned(w: Any) -> list[str]:
        owner, alice_t = folk["olivia"][1], folk["alice"][1]
        _setting(w, owner, "/credential-settings/review", folk["review-pin"][0])
        return [_admit(w, alice_t, "CP6-PIN")]

    def check(w: Any) -> None:
        token = folk["alice"][1]
        build, review = (
            _first(w, token, "CP6-PROVIDER"),
            _first(w, token, "CP6-PROVIDER", "reviewing"),
        )
        assert (build["provider"], review["provider"]) == ("claude", "codex")
        assert _resolved(build) == ("byos/claude/team", "workspace", "workspace")
        assert _resolved(review) == (folk["mine"][0], "personal", "personal")
        build, review = _first(w, token, "CP6-PIN"), _first(w, token, "CP6-PIN", "reviewing")
        assert _resolved(build) == ("byos/claude/team", "workspace", "workspace")
        assert _resolved(review) == (folk["review-pin"][0], "workspace", "stage_pin")

    _flow(tmp_path, [flow, pinned], check, until=("building", "reviewing"), jobs_store=True)


@requires_postgres
def test_case_7_rights_through_the_api_and_no_value_read_back(tmp_path: Any) -> None:
    """CASE 7: a workspace-shared credential is set, rotated and removed by an owner or an
    admin, refused (403) to role=member and a viewer; one's own personal credential by an
    owner, an admin or role=member, refused to a viewer; another principal's personal
    credential is refused to every role (read, rotate, remove; use: CASE 3's pin); no answer
    holds a value."""
    folk: People = {}
    roles = (("olivia", "owner"), ("adam", "admin"), ("alice", "member"), ("vic", "viewer"))

    def flow(w: Any) -> list[str]:
        folk.update(_people(w, *roles))
        files = {"files": _key("claude", "subscription")}
        # The workspace's shared credentials.
        _shared(w, folk["olivia"][1], "claude", "subscription", "kept")
        for subject, role in roles:
            token, path = folk[subject][1], f"/credentials/byos/claude/{subject}"
            kept = "/credentials/byos/claude/kept"
            if role in ("owner", "admin"):
                assert _as(w, token, "PUT", path, files).status == 201
                # A rotation gives the revision listed with the value it replaces (R3).
                (entry,) = [
                    c
                    for k in _as(w, token, "GET", "/credentials").body["kinds"]
                    for c in k["credentials"]
                    if f"{k['kind']}/{c['name']}" == path.removeprefix("/credentials/")
                ]
                rotated = {**files, "revision": entry["revision"]}
                assert _as(w, token, "PUT", path, rotated).status == 200  # rotated
                assert _as(w, token, "DELETE", _removal(w, token, path)).status == 204
            else:
                assert _as(w, token, "PUT", path, files).status == 403, role
                assert _as(w, token, "PUT", kept, files).status == 403, role
                assert _as(w, token, "DELETE", kept).status == 403, role
        # A subscription sign-in writes a shared credential too: role=member and a viewer are
        # refused each of its steps, an owner or admin is not (refused or not on its own terms).
        for subject, role in roles:
            token = folk[subject][1]
            for provider in ("claude", "codex"):
                start = f"/credentials/byos/{provider}/sign-in"
                steps = [
                    _as(w, token, "POST", start, {"name": f"signed-{subject}"}),
                    _as(w, token, "GET", f"{start}/{provider}-0"),
                    _as(w, token, "DELETE", f"{start}/{provider}-0"),
                ]
                if provider == "claude":
                    steps.append(_as(w, token, "POST", f"{start}/claude-0", {"code": "a-code"}))
                for got in steps:
                    if role in ("owner", "admin"):
                        assert got.status != 403, (role, provider, got.body)
                    else:
                        assert got.status == 403, (role, provider, got.status, got.body)
        # One's own personal credential.
        for subject, role in roles:
            pid, token = folk[subject]
            path = f"/principals/{pid}/credentials/claude/key/mine"
            body = {"files": _key("claude", "key")}
            if role == "viewer":
                assert _as(w, token, "PUT", path, body).status == 403
                continue
            assert _as(w, token, "PUT", path, body).status == 201, role
            listed = _as(w, token, "GET", f"/principals/{pid}/credentials")
            assert listed.status == 200, listed.body
            ((own,),) = [listed.body["items"]]
            assert (own["scope"], own["provider"], own["kind"]) == ("personal", "claude", "key")
            # A rotation gives the revision listed with the value it replaces (R3).
            rotated = {**body, "revision": own["revision"]}
            assert _as(w, token, "PUT", path, rotated).status == 200, role  # rotated
        # Another principal's: refused to every role, whatever it asks.
        for subject, _ in roles:
            token = folk[subject][1]
            for other, other_role in roles:
                if other == subject or other_role == "viewer":
                    continue
                theirs = folk[other][0]
                path = f"/principals/{theirs}/credentials/claude/key/mine"
                body = {"files": _key("claude", "key")}
                assert _as(w, token, "GET", f"/principals/{theirs}/credentials").status == 403
                assert _as(w, token, "PUT", path, body).status == 403
                assert _as(w, token, "DELETE", path).status == 403
        # Removed by its owner.
        pid, token = folk["alice"]
        (own,) = _as(w, token, "GET", f"/principals/{pid}/credentials").body["items"]
        mine = f"/principals/{pid}/credentials/claude/key/mine?revision={own['revision']}"
        assert _as(w, token, "DELETE", mine).status == 204
        assert _as(w, token, "GET", f"/principals/{pid}/credentials").body["items"] == []
        # No role reads a value back.
        for subject, _ in roles:
            listed = _as(w, folk[subject][1], "GET", "/credentials")
            assert listed.status == 200, listed.body
            assert "sk-flow" not in str(listed.body)
        return []

    _flow(tmp_path, [flow], lambda w: None)


@requires_postgres
def test_case_8_the_binding_is_stored_at_creation_and_inherited(tmp_path: Any) -> None:
    """CASE 8: Alice admits (starts) the item: its build run is bound to her (no acting
    identity); review after build and the fix the review's findings send it to inherit that
    whole binding, and
    Bob's unrelated action on the item does not rebind it. The resolved credential's id and
    scope are on each run (GET /items/{id}/runs)."""
    folk: People = {}

    def flow(w: Any) -> list[str]:
        folk.update(_people(w, ("olivia", "owner"), ("alice", "member"), ("bob", "member")))
        alice, alice_t = folk["alice"]
        _shared(w, folk["olivia"][1], "claude", "subscription", "team")
        _shared(w, folk["olivia"][1], "codex", "subscription", "team")  # review runs on Codex
        folk["mine"] = (_personal(w, alice, alice_t, "claude", "key"), "")
        item = _admit(w, alice_t, "CP8")
        # Bob's unrelated item action.
        _setting(w, folk["bob"][1], f"/items/{item}/credential-settings", None, None)
        return [item]

    def check(w: Any) -> None:
        alice, token = folk["alice"]
        build = _first(w, token, "CP8")
        assert (build["principal_id"], build["acting_identity_id"]) == (alice, None)
        assert (build["bound_by"], build["inherited_from"]) == ("start", None)
        assert _resolved(build) == (folk["mine"][0], "personal", "personal")
        later = _runs(w, token, "CP8", "reviewing") + _runs(w, token, "CP8", "fixing")
        assert {r["stage"] for r in later} >= {"review", "fix"}
        for run in later:
            assert (run["principal_id"], run["acting_identity_id"]) == (alice, None)
            assert run["bound_by"] == "inherit" and run["inherited_from"]
            expected = {"review": "byos/codex/team", "fix": folk["mine"][0]}[run["stage"]]
            assert run["credential_id"] == expected, run
        # Bob reads the item's runs: Alice's personal credential's id is not his to see.
        assert _first(w, folk["bob"][1], "CP8")["credential_id"] is None

    # The review finds something each time: the item gets its one fix round.
    _flow(
        tmp_path,
        [flow],
        check,
        until=("building", "reviewing", "fixing"),
        review="review-nitpick",
        jobs_store=True,
    )
