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


# --- a provider the deployment runs on the lane's secret (sy-review-login-after-restart) ------

SECRETS_ONLY = 'secrets = ["MODEL_API_KEY"]\n'
#: Why a run on the workspace's credential has its Job made on the lane's secret, as it says.
NO_KINDS = "the deployment's codex template lists no stored credential kinds"


def _codex_template(w: Any, codex: str, secrets: str = "") -> None:
    """The deployment's templates: claude builds on the stored Claude credentials, codex
    reviews on what `codex` (lines of its template) says; `secrets`: its secret mappings."""
    import json

    from tests.worker_harness import agent_command

    build = agent_command(w.root, "commit:feature.txt", "build")
    review = agent_command(w.root, "review", "review")
    config = w.root / "worker.toml"
    config.write_text(
        config.read_text()
        + f"[providers.claude]\nargv = {json.dumps(build)}\n"
        + 'credentials = ["byos/claude", "byok/anthropic"]\n'
        + f"[providers.codex]\nargv = {json.dumps(review)}\n{codex}"
        + (f"[secrets]\n{secrets}" if secrets else "")
    )
    w.env["SORTYARD_CREDENTIAL_WORKSPACE"] = WS


Made = dict[str, list[dict[str, Any]]]


def _review_jobs_made(w: Any, items: list[str]) -> Made:
    """Each item's review Jobs as the cluster was asked to make them, kept as they are made: a
    later stage of the item may collect and delete one before a test looks."""
    from sortyard.lane.jobs import ITEM_LABEL
    from sortyard.lane.worker import STAGE_LABEL, item_label

    made: Made = {item: [] for item in items}
    by_label = {item_label(WS, item): item for item in items}
    create = w.cluster._create

    def creating(resource: str, body: dict[str, Any]) -> Any:
        status, answer = create(resource, body)
        labels = body["metadata"].get("labels") or {}
        if resource == "job" and status == 201 and labels.get(STAGE_LABEL) == "review":
            made[by_label[labels[ITEM_LABEL]]].append(answer)
        return status, answer

    w.cluster._create = creating
    return made


def _reviewed(
    tmp_path: Any,
    codex: str,
    items: list[str],
    check: Any,
    *,
    prepare: Any = None,
    during: Any = None,
    secrets: str = "",
    table: str | None = None,
) -> None:
    """Items admitted by no person of the workspace (an operator token). While its first build
    is running, alice restarts each one but `UNTOUCHED` (on a `table` of the test's own, she
    admits them instead); `prepare(w, folk)` then sets what the
    case needs, and the builds run. Once every item had its first review Job made, or left its
    first review without one, `during(w, folk, turns)` acts with those Jobs still held
    (`turns(done, what)` runs the service on), and `check(w, folk, made)` reads what came of
    it, `made` being the review Jobs each item was given (`_review_jobs_made`)."""
    import asyncio

    from tests.runtime_harness import Service, drive, world

    async def run() -> None:
        async with world(tmp_path, adopted=table, stored=True) as w:
            _codex_template(w, codex, secrets)
            folk = _people(w, ("olivia", "owner"), ("alice", "member"))
            owner = folk["olivia"][1]
            _shared(w, owner, "claude", "subscription", "team")
            _shared(w, owner, "codex", "subscription", "team")
            made = _review_jobs_made(w, items)
            w.held.update([*items, *(f"{item}:review" for item in items)])
            for item in items:
                if table is not None:
                    _admit(w, folk["alice"][1], item)
                    continue
                got = w.admit(item)
                assert got.status == 201, got.body

            def builds(item: str) -> int:
                return w.path(item).count("building")

            def looked(item: str) -> bool:
                path = w.path(item)
                return bool(made[item]) or ("reviewing" in path and path[-1] != "reviewing")

            service = Service(w)
            try:
                await drive(w, service, lambda: all(map(builds, items)), "first builds")
                asked = [i for i in items if i != "UNTOUCHED" and table is None]
                for item in asked:
                    body = {"answer": "restart", "reason": "start it again"}
                    got = _as(w, folk["alice"][1], "POST", f"/items/{item}/requests", body)
                    assert got.status == 202, got.body
                await drive(w, service, lambda: all(builds(i) > 1 for i in asked), "restarted")
                if prepare is not None:
                    prepare(w, folk)
                w.held.difference_update(items)
                await drive(w, service, lambda: all(map(looked, items)), "the first reviews")
                if during is not None:
                    assert all(made.values()), f"an item was given no review Job: {w.states()}"
                    await during(w, folk, functools.partial(drive, w, service, deadline=60))
                # Whatever the launch of a review writes after its Job is made is written.
                await service.run_pass()
            finally:
                await service.kill()
            check(w, folk, made)

    asyncio.run(run())


def _secrets_of(job: dict[str, Any]) -> dict[str, tuple[str, str]]:
    """Every Secret an agent of the Job reads its environment from, by variable; it imports none
    whole and mounts no stored credential."""
    pod = job["spec"]["template"]["spec"]
    (agent,) = [c for c in pod["containers"] if c["name"] == "agent"]
    assert "envFrom" not in agent
    assert "credential" not in {v["name"] for v in pod["volumes"]}
    refs = {e["name"]: (e.get("valueFrom") or {}).get("secretKeyRef") for e in agent["env"]}
    return {name: (ref["name"], ref["key"]) for name, ref in refs.items() if ref}


def _stopped_without_a_review_job(w: Any, folk: People, made: Made, step: str) -> None:
    """The item's review was given no Job at all, not one that never started: its stay ended
    unrunnable, and its run says what it resolved to and nothing of the lane's secret, as the
    API serves both."""
    assert made == {"STOPS": []}
    token = folk["alice"][1]
    run = _first(w, token, "STOPS", "reviewing")
    assert (run["credential_step"], run["credential_reason"]) == (step, None)
    got = _as(w, token, "GET", "/items/STOPS/timeline")
    assert got.status == 200, got.body
    left = next(e for e in got.body["items"] if e["transition"]["from"] == "reviewing")
    assert (left["facts"]["cause"], left["facts"]["outcome"]) == ("outcome", "unrunnable")
    log = _as(w, token, "GET", f"/items/STOPS/log?dispatch={_review_stay(w, token)['dispatch']}")
    assert "lane's secret" not in str(log.body)
    # The words of the stop are withheld from every item read (a `finding` no CI adapter wrote:
    # audit S1), so that they are today's is read from the stay's record.
    with w.connect() as conn:
        said = conn.execute(
            "SELECT detail ->> 'finding' FROM sortyard.item_run WHERE item_id = 'STOPS'"
            " AND from_state = 'reviewing' ORDER BY sequence LIMIT 1"
        ).fetchone()
    assert said is not None and said[0] == (
        "no review Job: the review stage run resolved to a byos/codex credential, and"
        " kernel.worker.providers.codex runs on none of that kind"
    )


def _review_stay(w: Any, token: str, item: str = "STOPS") -> dict[str, Any]:
    got = _as(w, token, "GET", f"/items/{item}/runs")
    assert got.status == 200, got.body
    stays: list[dict[str, Any]] = [r for r in got.body["items"] if r["state"] == "reviewing"]
    return stays[0]


@requires_postgres
def test_an_item_a_member_restarted_is_reviewed_on_the_lanes_secret_as_an_untouched_one(
    tmp_path: Any,
) -> None:
    """CASE 1: the codex template lists only secrets and the workspace stores a codex
    credential. The item alice restarted before its first review gets its review Job on the
    lane's secret, as the item nobody touched does, and its run and its log say so. The lane and
    the template also name other model credentials (another provider's, an alias, a whole-Secret
    import): the Job is given the one credential and none of those (R1), and keeps the lane
    secret that is no model credential."""
    others = {
        "ANTHROPIC_API_KEY": ("anthropic", "api-key"),
        "HELPER": ("deployment-shared", "OPENAI_API_KEY"),
    }
    kept = {"DEPLOY_TOKEN": ("deploy-token", "token")}
    codex = 'secrets = ["MODEL_API_KEY", "HELPER"]\nenv-from = ["model-imports"]\n'
    mapped = "".join(
        f'{name} = {{ secret = "{secret}", key = "{key}" }}\n'
        for name, (secret, key) in {**others, **kept}.items()
    )

    def prepare(w: Any, folk: People) -> None:
        for secret, key in [*others.values(), *kept.values()]:
            w.cluster.add_secret(secret, {key: "a-lane-value"})
        w.cluster.add_secret("model-imports", {"CODEX_API_KEY": "an-imported-key"})

    def check(w: Any, folk: People, made: Made) -> None:
        (restarted,), (untouched,) = made["RESTARTED"], made["UNTOUCHED"]
        lane = {"MODEL_API_KEY": ("model-api-key", "MODEL_API_KEY")}
        assert _secrets_of(restarted) == {**lane, **kept}
        unbound = untouched["spec"]["template"]["spec"]["containers"][0]["env"]
        assert [e for e in unbound if e["name"] == "MODEL_API_KEY"] == [
            e
            for e in restarted["spec"]["template"]["spec"]["containers"][0]["env"]
            if e["name"] == "MODEL_API_KEY"
        ]
        token = folk["alice"][1]
        (run,) = _runs(w, token, "RESTARTED", "reviewing")
        assert _resolved(run) == ("byos/codex/team", "workspace", "workspace")
        assert run["credential_reason"] == f"lane_secret ({NO_KINDS})"
        assert run["credential_detail"] is None  # nothing stopped it
        assert _runs(w, token, "UNTOUCHED", "reviewing") == []  # no person took it: none bound
        said = f"this review runs on the lane's secret, as {NO_KINDS}"
        for item, times in (("RESTARTED", 1), ("UNTOUCHED", 0)):
            dispatch = _review_stay(w, token, item)["dispatch"]
            log = _as(w, token, "GET", f"/items/{item}/log?dispatch={dispatch}")
            assert log.status == 200, log.body
            assert [line["text"] for line in log.body["lines"]].count(said) == times, item

    async def during(w: Any, folk: People, turns: Any) -> None:
        w.held.clear()

        def ran() -> bool:
            return {b["item"] for b in w.ran if b["mode"] == "review"} == {"RESTARTED", "UNTOUCHED"}

        await turns(ran, "both reviews")

    lane = "".join(f'\n[[secrets]]\nname = "{name}"\n' for name in ("ANTHROPIC_API_KEY", *kept))
    with pytest.MonkeyPatch.context() as patch:
        from tests import runtime_harness

        patch.setattr(runtime_harness, "LANE", runtime_harness.LANE + lane)
        items = ["RESTARTED", "UNTOUCHED"]
        _reviewed(tmp_path, codex, items, check, prepare=prepare, during=during, secrets=mapped)


@requires_postgres
def test_a_review_resumed_on_the_lanes_secret_still_says_so(tmp_path: Any) -> None:
    """CASE 1, resumed: while the review Job of alice's item runs, she stores a personal
    codex credential and a request that changes nothing is made, so the same review goes on as a
    new stay of the same dispatch. Its one Job still runs on the lane's secret, and both stays'
    runs say so."""

    async def during(w: Any, folk: People, turns: Any) -> None:
        alice, token = folk["alice"]
        await turns(
            lambda: _first(w, token, "RESUMED", "reviewing")["credential_reason"] is not None,
            "the run's reason",
        )
        _personal(w, alice, token, "codex", "subscription")
        body = {"answer": "resume", "reason": "carry on"}
        got = w.api.ws("POST", "/items/RESUMED/requests", "operator", body)
        assert got.status == 202, got.body
        await turns(lambda: len(_runs(w, token, "RESUMED", "reviewing")) > 1, "the resumed stay")

    def check(w: Any, folk: People, made: Made) -> None:
        token = folk["alice"][1]
        assert len(made["RESUMED"]) == 1
        first, again = _runs(w, token, "RESUMED", "reviewing")
        assert first["credential_reason"] == f"lane_secret ({NO_KINDS})"
        assert again == first
        assert _resolved(again) == ("byos/codex/team", "workspace", "workspace")

    from tests.runtime_harness import VERIFY_TABLE  # its decision takes `resume`

    _reviewed(tmp_path, SECRETS_ONLY, ["RESUMED"], check, during=during, table=VERIFY_TABLE)


@requires_postgres
@pytest.mark.parametrize("by", ["personal", "stage_pin", "item_pin"])
def test_a_personal_or_pinned_credential_the_template_does_not_list_still_stops(
    tmp_path: Any, by: str
) -> None:
    """CASE 2: the same template, the review resolved to alice's personal credential, or to the
    workspace's by a stage or an item pin: no review Job, with the reason it has today."""

    def prepare(w: Any, folk: People) -> None:
        alice, token = folk["alice"]
        if by == "personal":
            _personal(w, alice, token, "codex", "subscription")
        elif by == "stage_pin":
            _setting(w, folk["olivia"][1], "/credential-settings/review", "byos/codex/team")
        else:
            _setting(w, token, "/items/STOPS/credential-settings", "byos/codex/team")

    def check(w: Any, folk: People, made: Made) -> None:
        _stopped_without_a_review_job(w, folk, made, by)

    _reviewed(tmp_path, SECRETS_ONLY, ["STOPS"], check, prepare=prepare)


@requires_postgres
def test_a_template_that_lists_other_kinds_still_stops(tmp_path: Any) -> None:
    """CASE 3: the codex template lists byok/openai, not the byos/codex the run resolved to:
    no review Job, with the reason it has today."""

    def check(w: Any, folk: People, made: Made) -> None:
        _stopped_without_a_review_job(w, folk, made, "workspace")

    _reviewed(tmp_path, SECRETS_ONLY + 'credentials = ["byok/openai"]\n', ["STOPS"], check)


def _launched(
    template: dict[str, Any],
    lane_secrets: tuple[str, ...],
    mapped: dict[str, tuple[str, str]] | None = None,
    step: str = "workspace",
    scope: str = "workspace",
    prepare: Any = None,
) -> tuple[Any, list[dict[str, Any]]]:
    """What the launcher answers a review whose run resolved to a stored codex credential, on a
    deployment whose Jobs cannot read the credential store, and the Jobs it made;
    `prepare(cluster, launcher)` acts before the launch."""
    import dataclasses

    from sortyard.lane.worker import Provider, WorkerConfig
    from tests import test_lane_worker as lw

    codex = Provider.parse({"argv": ["codex", "review"], **template})
    config = WorkerConfig(agents=lw.AGENTS, providers={"codex": codex}, secrets=mapped or {})
    run = {
        "credential_id": "byos/codex/team",
        "credential_step": step,
        "credential_scope": scope,
        "credential_reason": None,
        "principal_id": "p-1",
    }
    with lw.world(config) as w:
        w.stored["review"] = ("codex", "gpt-x", None)
        launcher: Any = w.launcher()
        launcher._resolved = lambda *stay: run
        work = w.lookup(lw.TENANT, "ITEM-1")
        lane = dataclasses.replace(work.lane, secrets=lane_secrets)
        launcher._lookup = lambda *item: dataclasses.replace(work, lane=lane)
        if prepare is not None:
            prepare(w.cluster, launcher)
        reply = launcher.launch(lw.call("ITEM-1", "reviewing", 1))
        return reply, [w.cluster.get("job", name) for name in w.cluster.names("job")]


@pytest.mark.parametrize(
    ("listed", "lane", "chosen"),
    [
        # The provider's own variable before MODEL_API_KEY, whatever the lane names besides.
        (["MODEL_API_KEY", "CODEX_AUTH_JSON"], ("CLAUDE_CODE_OAUTH_TOKEN",), "CODEX_AUTH_JSON"),
        # Two of its own: the first the template lists.
        (["OPENAI_API_KEY", "CODEX_AUTH_JSON"], ("MODEL_API_KEY",), "OPENAI_API_KEY"),
        # The template's before the lane's; the lane's when the template names none.
        (["MODEL_API_KEY"], ("CODEX_AUTH_JSON",), "MODEL_API_KEY"),
        ([], ("ANTHROPIC_API_KEY", "CODEX_AUTH_JSON"), "CODEX_AUTH_JSON"),
        # Only a variable of another name that reads a model credential.
        (["REVIEW_LOGIN"], ("ANTHROPIC_API_KEY",), "REVIEW_LOGIN"),
    ],
)
def test_a_job_on_the_lanes_secret_is_given_exactly_one_model_credential(
    listed: list[str], lane: tuple[str, ...], chosen: str
) -> None:
    """R1: of all the lane and the template name, the final Job reads one model credential."""
    mapped = {"REVIEW_LOGIN": ("models", "login")}
    template = {"secrets": listed, "env-from": ["model-imports"]}
    reply, jobs = _launched(template, lane, mapped)
    assert reply is None
    (job,) = jobs
    assert list(_secrets_of(job)) == [chosen]


@pytest.mark.parametrize("lane", [(), ("ANTHROPIC_API_KEY", "DEPLOY_TOKEN")])
def test_with_no_lane_credential_for_the_provider_no_job_is_made(lane: tuple[str, ...]) -> None:
    """R1: a template that names none (a whole-Secret import is none: its keys are unknown) and
    a lane with none for the provider: no Job, never one on another provider's credential."""
    reply, jobs = _launched({"secrets": [], "env-from": ["model-imports"]}, lane)
    assert jobs == []
    assert reply["outcome"] == "unrunnable"
    assert reply["detail"]["finding"] == (
        "no review Job: it would run on the lane's secret, and neither"
        " kernel.worker.providers.codex nor the lane gives it one model credential to run on"
    )


@pytest.mark.parametrize("held", ["labelled", "named", "unreadable", "no-label-check"])
@pytest.mark.parametrize(
    ("listed", "lane", "variable"),
    [
        (["CODEX_AUTH_JSON", "MODEL_API_KEY"], (), "CODEX_AUTH_JSON"),  # the provider's own
        (["MODEL_API_KEY"], ("CODEX_AUTH_JSON",), "MODEL_API_KEY"),
        (["REVIEW_LOGIN"], ("MODEL_API_KEY",), "REVIEW_LOGIN"),  # an alias
        ([], ("OPENAI_API_KEY",), "OPENAI_API_KEY"),  # the lane's
    ],
)
def test_a_lane_credential_that_reads_the_credential_store_makes_no_job(
    listed: list[str], lane: tuple[str, ...], variable: str, held: str
) -> None:
    """R1: the variable chosen as the lane's credential is mapped to a Secret of the credential
    store (by its label, or by its name), or to one not known to be none (its labels cannot be
    read, or nothing here can read any): no Job, whichever way it was chosen, and none on
    another credential the lane or the template names."""
    from sortyard.lane.jobs import CREDENTIAL_LABEL

    # A key and Secret that name a model credential, so that the alias is one to choose.
    secret = "sortyard-credential-byos-codex" if held == "named" else "codex-login"

    def prepare(cluster: Any, launcher: Any) -> None:
        cluster.add_secret(secret, {"login": "a-stored-login"})
        if held == "labelled":
            labels = {CREDENTIAL_LABEL: "true"}
            cluster.objects[("secret", secret)]["metadata"]["labels"] = labels
        elif held == "unreadable":
            read = launcher._jobs.secret_labels

            def labels_of(name: str) -> Any:
                if name == secret:
                    raise RuntimeError("forbidden")
                return read(name)

            launcher._jobs.secret_labels = labels_of
        elif held == "no-label-check":
            launcher._jobs.secret_labels = None

    mapped = {variable: (secret, "login")}
    reply, jobs = _launched({"secrets": listed}, lane, mapped, prepare=prepare)
    assert jobs == []
    assert reply["outcome"] == "unrunnable"
    said = reply["detail"]["finding"]
    assert said.startswith("no review Job: it would run on the lane's secret, and"), said
    if held != "no-label-check":
        assert f"{variable} reads a Secret of the credential store" in said


def test_the_manifest_gives_the_lane_credential_only_from_a_secret_known_to_be_no_stored_one() -> (
    None
):
    """R1, on the manifest itself: the chosen variable is given when its Secret's labels are
    read and are no credential's, and left off when they are, or cannot be read."""
    from sortyard.lane.worker import (
        ON_LANE_SECRET,
        STAGE_LABEL,
        WorkerConfig,
        label_check,
        manifest,
        model_bindings,
    )
    from tests import test_lane_worker as lw

    lane: Any = vars(lw)["LANE"]
    config = WorkerConfig(agents=lw.AGENTS, secrets={"CODEX_AUTH_JSON": ("shared", "login")})
    chosen = {
        "provider": "codex",
        "agent": ["codex"],
        "secrets": ["CODEX_AUTH_JSON"],
        ON_LANE_SECRET: NO_KINDS,
    }

    def forbidden(name: str) -> Any:
        raise RuntimeError("forbidden")

    def given(clean: Any) -> list[str]:
        labels = {STAGE_LABEL: "review"}
        return model_bindings(manifest("j", lane, config, 60, labels, chosen, clean), config)

    assert given(label_check({"shared": {"team": "a"}}.get)) == ["CODEX_AUTH_JSON"]
    assert given(label_check({"shared": {"sortyard.io/credential": "true"}}.get)) == []
    assert given(label_check(forbidden)) == []
    assert given(None) == []


@pytest.mark.parametrize(
    ("step", "scope", "kinds"),
    [
        ("personal", "personal", []),
        ("stage_pin", "workspace", []),
        ("item_pin", "workspace", []),
        ("workspace", "workspace", ["byok/openai"]),
    ],
)
def test_a_run_that_needs_a_store_jobs_cannot_read_says_so_before_its_template_is_rendered(
    step: str, scope: str, kinds: list[str]
) -> None:
    """A template that renders no command, on a deployment whose Jobs cannot read the credential
    store: a run that is not the lane's secret's stops for want of the store, as it always did."""
    template = {"argv": ["{effort}"], "secrets": ["MODEL_API_KEY"], "credentials": kinds}
    reply, jobs = _launched(template, (), step=step, scope=scope)
    assert jobs == []
    assert reply["outcome"] == "unrunnable"
    assert reply["detail"]["finding"] == (
        "no review Job: the review stage run resolved to a stored credential, and Jobs here"
        " cannot be given one (the kernel's credential store is not one Jobs read): it would run"
        " on the lane's secrets instead"
    )
