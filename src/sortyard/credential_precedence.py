"""Workspace-shared and personal model credentials, and which one a stage run uses
(SY-DEC-028 (3); build entry 4, sy-credential-precedence). Migration 0029.

**Credentials.** A BYOS subscription or a BYOK API key exists at two scopes: the workspace's
(shared) and one principal's (personal). `model_credential` is their registry, never a value:
the value is in the credential store (`sortyard.secrets`), at the credential's slot, and the
credential's id *is* that slot (`byos/claude/team`). A personal credential's store name is
`slots.personal_name` (`p-<8 hex of its workspace and owner>-<name>`), a shape a new shared
credential may not take; a slot is never shared by two credentials (a collision is refused,
never written over), and a personal credential needs a slot nothing is stored at yet. What is
personal is what this registry says, not the shape (`personal_slots`): a shared credential
stored under such a name before the reservation stays the workspace's. The workspace's
credential and subscription APIs neither list nor write a personal one or another workspace's
(`foreign_slots`), and refuse each with one answer (`NOT_SHARED`); the kernel's unbound
credential pool never runs a Job on either, nor a Job of another workspace than the store's on
any, and a Job runs only on the write it was chosen on (its seal: a Job refers to its Secret by
name, and another value may come to be stored under that name). A Claude sign-in reserves its
slot when it starts (`reserve_shared`), as a Codex sign-in does; the credential API commits a
new shared slot's row before it writes the value (`claim_shared`). Writes and these reads are
ordered by the registry lock (`REGISTRY_LOCK`). An item's reads show a run's personal
credential id to the principal it is bound to alone (`sortyard.api.handlers._own_runs`). Who
may set, rotate and remove one is `principals.can`'s (2).4 rows: a shared credential is an
owner's or admin's; a personal one its owner's alone, whatever their role short of viewer;
nobody acts on another principal's personal credential. Removing a member revokes their
personal credentials in the workspace (`principals.remove_member`).

**Settings.** `credential_pin` and `credential_kind`, per stage of a workspace and per item
(`credential_setting`), both nullable. The kind resolves by specificity, never merged: the
stage value if set, else the item value if set, else `prefer_subscription`.

**Precedence** for one provider and one stage (`resolve`; the first step that yields a usable
credential decides):

1. the stage pin; else 2. the item pin (never merged with the stage pin); else 3. the bound
principal's personal credential for the stage's provider; else 4. the workspace's shared one;
else 5. none: the stage does not start, and the reason names what it lacks.

In 3 and 4 the kind selects between subscription and key (`prefer_subscription`: a subscription
if one is there, else a key, within the scope); among several matching names the credential
store's `default_name` rule picks (the only one, else `default`, else the first by name). A pin
overrides the kind. **An unusable pin never falls through**: it stops the stage with its reason,

- ``pin_missing``: no credential has the id, or nothing is stored at its slot;
- ``pin_revoked``: it is revoked (its owner was removed);
- ``pin_expired``: it is past its expiry;
- ``pin_wrong_provider``: it is for another provider than the stage's;
- ``pin_unsupported``: it is of a store kind the deployment's template of the stage's provider
  does not list (`resolve_run`'s ``kinds``), so no Job of the stage could be given it;
- ``pin_unauthorized``: it is of another workspace, personal to another principal, or the bound
  principal (with its acting identity's narrowed rights) may not start a stage on the item
  (a project-scoped member: on an item of its project).

Steps 3 and 4 never reach another principal's personal credential or another workspace's.
*View* uses no model credential: it resolves to none and starts. Without a usable step the
reason is ``no_credential`` (nothing for the provider and kind) or ``not_permitted`` (the bound
principal may not start a stage, so it may use nothing).

**A provider that runs on no stored credential.** Where the deployment's template of the stage's
provider lists no stored credential kind but declares secrets of its own
(`sortyard.lane.worker.runs_on_declared`), steps 3 and 4 give the run none, and none is lacking:
it resolves to no credential and no reason (`DECLARED_DETAIL`), and its Job runs on those
declared secrets, on no other model credential (R1). A pin still decides (it never falls through),
and a principal who may not start the stage still stops it.

**Binding.** Each stage run is bound once, when it is created, to (acting identity or none,
principal) by the authorized action that made it (`bind_run`), or inherits the whole stored
binding of the run it follows (`inherit_run`: review after build, fix after a failed check, a
retry or resume the system makes). A retry by another principal is a new `bind_run`. The
binding is resolved, not enforced: nothing here holds or refuses a run (build entry 7 does).
`resolve_run` resolves a run by its own binding and its stage's provider and settings, so a
review resolves independently of its build, and records the credential's id and scope (never
its value), the step and the reason on the run.

**The run path** (`record_stage_run`, called by the lane runtime as it records each transition
into building, fixing or reviewing): the run of that stay is bound by the person's granted
request that sent the item there, else inherits the item's latest run, else is bound to the
principal who admitted the item (its `start`); then it is resolved, and the resolution goes on
the transition. A run whose action was taken by no principal of the workspace (a bearer token
of a role binding) gets no binding.

The workspace-shared registry follows the credential store: the credential API registers what
it writes, a subscription sign-in what it completes, and `sync_shared` (the API service at
start and each credential listing) what was stored before or around them.

Open points of the build entry, settled here for now: a run with no binding is not resolved
here; among several matching names the store's
`default_name` rule; the reason codes above (with ``pin_expired`` apart from ``pin_revoked``).
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import psycopg
import psycopg.pq
from psycopg.types.json import Jsonb

from sortyard import principals as p
from sortyard import providers
from sortyard.api import store
from sortyard.api.store import Conn
from sortyard.kernel import states
from sortyard.principals import ActingIdentity, Member, Resource, can
from sortyard.secrets import CredentialStoreError
from sortyard.secrets.revision import Slots as CredentialStore
from sortyard.secrets.slots import (
    NAME,
    default_name,
    is_reserved,
    keys_of,
    personal_name,
    withhold_personal,
)

WORKSPACE, PERSONAL = "workspace", "personal"
SCOPES = (WORKSPACE, PERSONAL)
SUBSCRIPTION, KEY, PREFER_SUBSCRIPTION = "subscription", "key", "prefer_subscription"
KINDS = (SUBSCRIPTION, KEY)
CREDENTIAL_KINDS = (SUBSCRIPTION, KEY, PREFER_SUBSCRIPTION)
STAGES = ("build", "fix", "review", "view")
#: The stages that run on a model credential; view uses none.
MODEL_STAGES = ("build", "fix", "review")
PROVIDERS = providers.HARNESSES
#: (provider, kind) -> the credential store kind that holds it.
#: Read from the one map (`sortyard.providers.KINDS`), under this module's kind names.
STORE_KIND: Mapping[tuple[str, str], str] = {
    (harness, {providers.SUBSCRIPTION: SUBSCRIPTION, providers.API_KEY: KEY}[kind]): store
    for harness, pairs in providers.KINDS.items()
    for kind, store in pairs
}
#: The actions that bind a run; an automatic transition inherits instead.
BINDING_ACTIONS = ("start", "fix", "retry", "review_start")

STAGE_PIN, ITEM_PIN, PERSONAL_STEP, WORKSPACE_STEP, NONE = (
    "stage_pin",
    "item_pin",
    "personal",
    "workspace",
    "none",
)
PIN_MISSING = "pin_missing"
PIN_REVOKED = "pin_revoked"
PIN_EXPIRED = "pin_expired"
PIN_WRONG_PROVIDER = "pin_wrong_provider"
PIN_UNAUTHORIZED = "pin_unauthorized"
PIN_UNSUPPORTED = "pin_unsupported"
NO_CREDENTIAL = "no_credential"
NOT_PERMITTED = "not_permitted"
AUDIT_KIND = "model_credential"
#: What a run that starts on its provider's own declared secrets says instead of a credential.
DECLARED_DETAIL = (
    "the {stage} stage runs on the {provider} provider's declared secrets: its configuration"
    " lists no stored credential kind"
)


# --- the model ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Credential:
    """A registered credential: its id (the store slot), scope, owner, provider and kind."""

    id: str
    workspace_id: str
    scope: str
    owner_id: str | None
    provider: str
    kind: str
    name: str
    expires_at: dt.datetime | None = None
    revoked_at: dt.datetime | None = None
    #: Registered, its value not written yet (a personal credential being added): not usable.
    pending: bool = False

    def body(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "workspace_id": self.workspace_id,
            "scope": self.scope,
            "owner_id": self.owner_id,
            "provider": self.provider,
            "kind": self.kind,
            "name": self.name,
            "expires_at": p._iso(self.expires_at),
            "revoked_at": p._iso(self.revoked_at),
        }


@dataclass(frozen=True)
class Setting:
    """A stage's or an item's credential settings; None is unset."""

    credential_pin: str | None = None
    credential_kind: str | None = None


UNSET = Setting()


@dataclass(frozen=True)
class Binding:
    """Who a run is bound to: the principal, and the acting identity it acts through, if any."""

    workspace_id: str
    principal_id: str
    acting_identity_id: str | None = None


@dataclass(frozen=True)
class Resolution:
    """What a stage run resolved to: a credential, or none with the reason; and which step."""

    step: str
    credential: Credential | None = None
    reason: str | None = None
    detail: str = ""
    #: The provider the stage runs on (none for view).
    provider: str | None = None

    @property
    def starts(self) -> bool:
        """Whether the stage may start: on a credential, or on none when it needs none."""
        return self.reason is None

    @property
    def credential_id(self) -> str | None:
        return None if self.credential is None else self.credential.id

    @property
    def scope(self) -> str | None:
        return None if self.credential is None else self.credential.scope


def effective_kind(stage: Setting, item: Setting) -> str:
    """`credential_kind` by specificity: the stage's if set, else the item's, else
    `prefer_subscription`. Never merged."""
    return stage.credential_kind or item.credential_kind or PREFER_SUBSCRIPTION


def _stop(step: str, reason: str, detail: str) -> Resolution:
    return Resolution(step, None, reason, detail)


def _pin(
    step: str,
    pin: str,
    *,
    provider: str,
    binding: Binding,
    member: Member | None,
    identity: ActingIdentity | None,
    lookup: Mapping[str, Credential],
    now: dt.datetime,
    project_id: str | None,
    stored: frozenset[str] | None,
) -> Resolution:
    found = lookup.get(pin)
    # The detail is read by anyone who reads the item: a personal credential's id stays out.
    shown = withhold_personal(repr(pin))
    if found is None:
        return _stop(step, PIN_MISSING, f"no credential {shown}")
    if found.workspace_id != binding.workspace_id:
        return _stop(step, PIN_UNAUTHORIZED, f"{shown} is another workspace's credential")
    # Revoked (its owner was removed from the workspace) whoever it was personal to: no one
    # may use it again, and the reason says so.
    if found.revoked_at is not None:
        return _stop(step, PIN_REVOKED, f"{shown} is revoked")
    if found.scope == PERSONAL and found.owner_id != binding.principal_id:
        return _stop(step, PIN_UNAUTHORIZED, f"{shown} is another principal's credential")
    allowed = _may_start(member, identity, binding, project_id)
    if not allowed:
        return _stop(
            step, PIN_UNAUTHORIZED, f"the bound principal may not use it: {allowed.detail}"
        )
    if found.pending or (stored is not None and found.id not in stored):
        return _stop(step, PIN_MISSING, f"nothing is stored for credential {shown}")
    if found.expires_at is not None and found.expires_at <= now:
        return _stop(step, PIN_EXPIRED, f"{shown} expired")
    if found.provider != provider:
        return _stop(
            step,
            PIN_WRONG_PROVIDER,
            f"{shown} is a {found.provider} credential; the stage runs on {provider}",
        )
    return Resolution(step, found)


def _may_start(
    member: Member | None,
    identity: ActingIdentity | None,
    binding: Binding,
    project_id: str | None,
) -> p.Decision:
    """Whether the bound principal may start a stage on the item (its project's, for a
    project-scoped member)."""
    resource = Resource(workspace_id=binding.workspace_id, project_id=project_id)
    return can(member, identity, p.START_STAGE, resource)


def _pick(candidates: list[Credential], kind: str) -> Credential | None:
    wanted = (SUBSCRIPTION, KEY) if kind == PREFER_SUBSCRIPTION else (kind,)
    for one in wanted:
        of_kind = {c.name: c for c in candidates if c.kind == one}
        name = default_name(of_kind)
        if name is not None:
            return of_kind[name]
    return None


def resolve(
    *,
    stage: str,
    provider: str,
    binding: Binding,
    member: Member | None,
    identity: ActingIdentity | None,
    credentials: Iterable[Credential],
    stage_setting: Setting = UNSET,
    item_setting: Setting = UNSET,
    now: dt.datetime | None = None,
    project_id: str | None = None,
    stored: Iterable[str] | None = None,
) -> Resolution:
    """The credential a stage run of ``binding`` uses, by SY-DEC-028 (3).3. ``credentials`` is
    every credential the lookup found (a pin's lookup is by id, whatever its workspace);
    ``member`` and ``identity`` are the bound principal's membership and acting identity as
    stored now (None: not a member; no identity); ``project_id`` the item's project.
    ``stored`` is the ids the credential store holds a value for: a registered credential
    with none is not usable (None: the store was not read, the registry is trusted)."""
    if stage not in STAGES:
        raise ValueError(f"no stage {stage!r}")
    if stage not in MODEL_STAGES:
        return Resolution(NONE)
    now = now or dt.datetime.now(dt.UTC)
    every = list(credentials)
    lookup = {c.id: c for c in every}
    held = None if stored is None else frozenset(stored)
    for step, setting in ((STAGE_PIN, stage_setting), (ITEM_PIN, item_setting)):
        if setting.credential_pin is not None:
            return _pin(
                step,
                setting.credential_pin,
                provider=provider,
                binding=binding,
                member=member,
                identity=identity,
                lookup=lookup,
                now=now,
                project_id=project_id,
                stored=held,
            )
    allowed = _may_start(member, identity, binding, project_id)
    if not allowed:
        return _stop(NONE, NOT_PERMITTED, f"the bound principal may use none: {allowed.detail}")
    kind = effective_kind(stage_setting, item_setting)

    def usable(c: Credential) -> bool:
        return (
            c.workspace_id == binding.workspace_id
            and c.provider == provider
            and not c.pending
            and c.revoked_at is None
            and (c.expires_at is None or c.expires_at > now)
            and (held is None or c.id in held)
        )

    own = [c for c in every if usable(c) and c.scope == PERSONAL]
    own = [c for c in own if c.owner_id == binding.principal_id]
    chosen = _pick(own, kind)
    if chosen is not None:
        return Resolution(PERSONAL_STEP, chosen)
    chosen = _pick([c for c in every if usable(c) and c.scope == WORKSPACE], kind)
    if chosen is not None:
        return Resolution(WORKSPACE_STEP, chosen)
    wanted = "subscription or key" if kind == PREFER_SUBSCRIPTION else kind
    return _stop(
        NONE,
        NO_CREDENTIAL,
        f"the {stage} stage lacks a {provider} credential: no {wanted} credential for"
        f" {provider} is the bound principal's or the workspace's",
    )


# --- the registry lock --------------------------------------------------------------------

#: The installation's credential store and the registry change together under this lock: a
#: write (of a value, or of a row saying whose a slot is) holds it shared until it commits, and
#: a read of the store that the registry then filters (a listing, `sync_shared`, the kernel's
#: pool) holds it exclusively from before the store is read until its own transaction ends, so
#: the registry it reads says whose each value it read is, and no write lands in between.
REGISTRY_LOCK = "credential-registry"


def lock_for_write(conn: Conn) -> None:
    """Take the registry lock shared, until the transaction ends (before any slot lock)."""
    conn.execute("SELECT pg_advisory_xact_lock_shared(hashtext(%s))", [REGISTRY_LOCK])


def lock_for_read(conn: Conn) -> None:
    """Take the registry lock exclusively, until the transaction ends: no credential write is
    in flight while it is held. Take it before reading the store."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [REGISTRY_LOCK])


# --- credentials: set, rotate, remove -----------------------------------------------------

_COLUMNS = (
    "id, workspace_id, scope, owner_id, provider, kind, name, expires_at, revoked_at, pending"
)


def _credential(row: Any) -> Credential:
    return Credential(*row)


def get_credential(conn: Conn, credential_id: str, *, lock: bool = False) -> Credential | None:
    """A credential by id, whatever its workspace (a pin's lookup)."""
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM sortyard.model_credential WHERE id = %s"
        + (" FOR UPDATE" if lock else ""),
        [credential_id],
    ).fetchone()
    return None if row is None else _credential(row)


def credentials(conn: Conn, workspace_id: str) -> list[Credential]:
    rows = conn.execute(
        f"SELECT {_COLUMNS} FROM sortyard.model_credential WHERE workspace_id = %s ORDER BY id",
        [workspace_id],
    ).fetchall()
    return [_credential(r) for r in rows]


def slot_of(
    scope: str, owner_id: str | None, provider: str, kind: str, name: str, workspace_id: str
) -> str:
    """The store slot, which is also the credential's id."""
    if (provider, kind) not in STORE_KIND:
        raise store.unprocessable(f"no {kind!r} credential for provider {provider!r}")
    if not NAME.fullmatch(name):
        raise store.unprocessable(
            f"credential name {name!r} must be 1-40 lower-case letters, digits or inner dashes"
        )
    if scope == PERSONAL:
        assert owner_id is not None
        try:
            stored = personal_name(workspace_id, owner_id, name)
        except ValueError as error:
            raise store.unprocessable(str(error)) from None
    elif scope == WORKSPACE:
        if is_reserved(name):
            raise store.unprocessable(f"{name!r} is a reserved (personal) credential name")
        stored = name
    else:
        raise store.unprocessable(f"no credential scope {scope!r}")
    return f"{STORE_KIND[(provider, kind)]}/{stored}"


def _write_right(scope: str, owner_id: str | None, workspace_id: str) -> tuple[str, Resource]:
    if scope == PERSONAL:
        return p.PERSONAL_CREDENTIAL_WRITE, Resource(
            "model_credential", workspace_id, owner_id=owner_id
        )
    return p.SHARED_CREDENTIAL_WRITE, Resource("model_credential", workspace_id)


def set_credential(
    conn: Conn,
    actor: Member,
    identity: ActingIdentity | None,
    *,
    scope: str,
    provider: str,
    kind: str,
    name: str,
    files: Mapping[str, str],
    secrets: CredentialStore,
    owner_id: str | None = None,
    expires_at: dt.datetime | None = None,
    connect: Callable[[], Any] | None = None,
    revision: int | None = None,
) -> tuple[Credential, bool]:
    """Add or rotate a credential: a shared one (an owner's or admin's) or a personal one (its
    owner's: ``owner_id``, default the actor). The value, required, goes to ``secrets`` only;
    the registry keeps its metadata. Answers the credential and whether it was added (False:
    rotated). A slot held by another credential (another workspace's or owner's, or a shared
    one stored there outside the registry) is refused, never written over.

    A value is written only while its registry row is committed and locked: what is personal
    is the registry's, so a personal value the store held before its row was visible would be
    taken for a shared one (the kernel's pool, `sync_shared`). A new personal credential is
    therefore first committed as ``pending`` (registered, not usable), then its value written
    and the row made usable in a second transaction; a failed write leaves it pending, its slot
    still personal, and a retry rotates it. It runs its own transactions: never call it inside
    one. ``revision``: the slot revision the writer read (R3), required when the slot holds a
    value or was removed (`sortyard.secrets.revision.write`)."""
    if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
        raise RuntimeError("set_credential commits as it goes: call it outside a transaction")
    with conn.transaction():
        lock_for_write(conn)
        actor, identity, owner, slot = _may_set(
            conn, actor, identity, scope, provider, kind, name, files, owner_id
        )
        before = _slot_held(conn, actor, scope, owner, slot, secrets)
        if before is None and scope == PERSONAL:  # committed before any value is written
            conn.execute(
                "INSERT INTO sortyard.model_credential (id, workspace_id, scope, owner_id,"
                " provider, kind, name, slot, expires_at, pending)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, true)",
                [slot, actor.workspace_id, scope, owner, provider, kind, name, slot, expires_at],
            )
    with conn.transaction():
        lock_for_write(conn)
        actor, identity, owner, slot = _may_set(
            conn, actor, identity, scope, provider, kind, name, files, owner_id
        )
        held = _slot_held(conn, actor, scope, owner, slot, secrets)
        if scope == PERSONAL and held is None:  # removed in between: nothing is written
            raise store.conflict(f"{slot!r} was removed while it was written", "credential_slot")
        row = conn.execute(
            "INSERT INTO sortyard.model_credential"
            " (id, workspace_id, scope, owner_id, provider, kind, name, slot, expires_at)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (id) DO UPDATE SET updated_at = now(), revoked_at = NULL,"
            " expires_at = EXCLUDED.expires_at, pending = false"
            f" RETURNING {_COLUMNS}",
            [slot, actor.workspace_id, scope, owner, provider, kind, name, slot, expires_at],
        ).fetchone()
        made = _credential(row)
        added = before is None or before.pending
        store.record(
            conn,
            actor.workspace_id,
            p._actor(actor.principal_id),
            AUDIT_KIND,
            slot,
            action="create" if added else "update",
            transition="credential.added" if added else "credential.rotated",
            before=None if added or before is None else before.body(),
            after=made.body(),
        )
        # Last, under the row's lock, as a compare-and-set on the slot's revision (R3): a failed
        # store write rolls this transaction back.
        _fenced_write(
            conn,
            secrets,
            actor.workspace_id,
            slot,
            {k: v.encode() for k, v in files.items()},
            held=revision,
            connect=connect,
        )
    return made, added


def _may_set(
    conn: Conn,
    actor: Member,
    identity: ActingIdentity | None,
    scope: str,
    provider: str,
    kind: str,
    name: str,
    files: Mapping[str, str],
    owner_id: str | None,
) -> tuple[Member, ActingIdentity | None, str | None, str]:
    """`set_credential`'s checks: the right, the slot and the value's keys."""
    actor = p._current(conn, actor)
    identity = p._stored_identity(conn, actor, identity)
    owner = (owner_id or actor.principal_id) if scope == PERSONAL else None
    right, resource = _write_right(scope, owner, actor.workspace_id)
    can(actor, identity, right, resource).require()
    slot = slot_of(scope, owner, provider, kind, name, actor.workspace_id)
    keys = keys_of(slot.rpartition("/")[0])
    if (
        not isinstance(files, Mapping)
        or set(files) != set(keys)
        or not all(isinstance(v, str) and v for v in files.values())
    ):
        raise store.unprocessable(f"files must carry exactly the keys {list(keys)}")
    return actor, identity, owner, slot


def _slot_held(
    conn: Conn,
    actor: Member,
    scope: str,
    owner: str | None,
    slot: str,
    secrets: CredentialStore,
) -> Credential | None:
    """The credential registered at ``slot``, locked; refused when it is another's, when a
    personal slot nothing is registered at holds a value stored outside the registry, or when a
    shared slot nothing is registered at was last written by another workspace (a value stored
    before the registry, migration 0029: `unregistered_foreign`), which is that workspace's."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"credential:{slot}"])
    # A shared row registered to another workspace than the one whose sign-in wrote the value
    # (the store's revision names its flow) is that workspace's first (`adopt_revisions`).
    adopt_revisions(conn, _listed(secrets, slot))
    before = get_credential(conn, slot, lock=True)
    if before is not None and (before.workspace_id, before.scope, before.owner_id) != (
        actor.workspace_id,
        scope,
        owner,
    ):
        raise store.conflict(f"{slot!r} is another credential's slot", "credential_slot")
    if (
        before is None
        and scope == WORKSPACE
        and unregistered_foreign(conn, actor.workspace_id, _listed(secrets, slot))
    ):
        raise store.conflict(f"{slot!r} is another credential's slot", "credential_slot")
    store_kind, _, stored_name = slot.rpartition("/")
    if before is None and scope == PERSONAL and _set_in(secrets, store_kind, stored_name):
        # Stored outside the registry: a shared credential under a name of this shape.
        raise store.conflict(f"{slot!r} holds another credential", "credential_slot")
    return before


def _listed(secrets: CredentialStore, slot: str) -> dict[str, Any]:
    """``slot`` with the store's entry of it (its write's `revision`), when one is set."""
    store_kind, _, name = slot.rpartition("/")
    found = [e for e in secrets.list(store_kind) if e.get("name") == name and e.get("set")]
    return {slot: found[0] if found else None}


def _set_in(secrets: CredentialStore, store_kind: str, name: str) -> bool:
    return any(e.get("name") == name and e.get("set") for e in secrets.list(store_kind))


@p._atomic
def remove_credential(
    conn: Conn,
    actor: Member,
    identity: ActingIdentity | None,
    credential_id: str,
    *,
    secrets: CredentialStore,
    connect: Callable[[], Any] | None = None,
    revision: int | None = None,
) -> Credential:
    """Remove a credential: a shared one is an owner's or admin's to remove, a personal one its
    owner's alone. A pin naming it is `pin_missing` from then on. Its value is removed from
    ``secrets`` (required) before the registry row goes: a personal value left in the store
    without its row would be taken for a shared credential (the kernel's pool, `sync_shared`).
    A failed removal rolls the row back; a failed commit leaves a row with no value, unusable.
    ``revision``: the slot revision the remover read (R3), required when the slot holds a
    value: the removal is a compare-and-set against it."""
    lock_for_write(conn)
    actor = p._current(conn, actor)
    identity = p._stored_identity(conn, actor, identity)
    found = get_credential(conn, credential_id, lock=True)
    if found is None or found.workspace_id != actor.workspace_id:
        raise store.not_found("model_credential", credential_id)
    right, resource = _write_right(found.scope, found.owner_id, actor.workspace_id)
    can(actor, identity, right, resource).require()
    conn.execute("DELETE FROM sortyard.model_credential WHERE id = %s", [credential_id])
    store.record(
        conn,
        actor.workspace_id,
        p._actor(actor.principal_id),
        AUDIT_KIND,
        credential_id,
        action="delete",
        transition="credential.removed",
        before=found.body(),
        after=None,
    )
    # Last, inside the transaction: the row (locked) is gone only once the value is. The
    # removal bumps the slot's revision and leaves a tombstone (R3).
    _fenced_write(
        conn, secrets, actor.workspace_id, credential_id, None, held=revision, connect=connect
    )
    return found


def _fenced_write(
    conn: Conn,
    secrets: CredentialStore,
    workspace_id: str,
    slot: str,
    files: Mapping[str, bytes] | None,
    *,
    held: int | None = None,
    connect: Callable[[], Any] | None = None,
) -> None:
    """A write of ``slot`` (None: its removal) as the one compare-and-set on its revision
    (`sortyard.secrets.revision.write`), in ``conn``'s transaction, so the slot moves with the
    registry row and its audit or not at all; the new value's record is committed first on a
    connection of its own (``connect``, else the store's), so an object a rollback leaves is
    collected. 409 when refused."""
    from sortyard.secrets import revision

    own = connect or getattr(secrets, "_connect", None)
    try:
        revision.write(conn, secrets.store, slot, workspace_id, held, files, connect=own)
    except revision.Refused as refused:
        raise store.conflict(str(refused), refused.code) from None


def revoke_personal(conn: Conn, workspace_id: str, principal_id: str) -> int:
    """Revoke a removed member's personal credentials in the workspace (principals.remove_member
    calls it in its own transaction). Answers how many."""
    return conn.execute(
        "UPDATE sortyard.model_credential SET revoked_at = now()"
        " WHERE workspace_id = %s AND owner_id = %s AND revoked_at IS NULL",
        [workspace_id, principal_id],
    ).rowcount


#: store kind -> (provider, kind), the inverse of STORE_KIND.
OF_STORE_KIND: Mapping[str, tuple[str, str]] = {v: k for k, v in STORE_KIND.items()}


def personal_slots(conn: Conn) -> frozenset[str]:
    """The store slots that hold a personal credential, whatever the workspace: the registry
    says which are personal, not a name's shape."""
    rows = conn.execute(
        "SELECT slot FROM sortyard.model_credential WHERE scope = 'personal'"
    ).fetchall()
    return frozenset(r[0] for r in rows)


def foreign_slots(
    conn: Conn, workspace_id: str | None, stored: Iterable[str] | Mapping[str, Any] = ()
) -> frozenset[str]:
    """The store slots that are not ``workspace_id``'s shared credentials to list, use or
    register: every personal credential's, every one registered as another workspace's (a
    backing store reused after the credential workspace changed), and, of the ``stored`` slots
    the registry does not hold, those another workspace last wrote (`unregistered_foreign`).
    With no workspace (None: no credential workspace is configured) every registered slot is
    foreign."""
    rows = conn.execute(
        "SELECT slot FROM sortyard.model_credential"
        " WHERE scope = 'personal' OR workspace_id IS DISTINCT FROM %s",
        [workspace_id],
    ).fetchall()
    found = {r[0] for r in rows} | unregistered_foreign(conn, workspace_id, stored)
    # The store's revision naming a sign-in flow decides over the registry row too (one
    # registered from an audit entry before the revision was read, by an earlier version).
    for slot, owner in revision_owners(conn, stored).items():
        if owner != workspace_id:
            found.add(slot)
        elif slot not in personal_slots(conn):
            found.discard(slot)
    return frozenset(found)


#: Slots with what the store reports of each one's last write: its `revision` (a sign-in's flow
#: id), or None. A bare iterable of slots knows no revision.
Revisions = Mapping[str, str | None]


def revisions_of(slots: Iterable[str] | Mapping[str, Any]) -> dict[str, str | None]:
    """``slots`` as a slot -> revision mapping (`Revisions`): a mapping's values are kept when
    they are revisions or store entries (their ``revision``); bare slots have none."""
    if not isinstance(slots, Mapping):
        return dict.fromkeys(slots)
    found: dict[str, str | None] = {}
    for slot, value in slots.items():
        if isinstance(value, Mapping):
            value = value.get("revision")
        found[slot] = value if isinstance(value, str) and value else None
    return found


def revision_owners(conn: Conn, slots: Iterable[str] | Mapping[str, Any]) -> dict[str, str]:
    """Of ``slots`` (as `Revisions`), the workspace of the sign-in flow each one's stored
    revision names (that flow's Job wrote the value): the exact match that decides whose the
    value is, over any registry row and the times of any other record (`recorded_writers`)."""
    revisions = {k: v for k, v in revisions_of(slots).items() if v}
    if not revisions:
        return {}
    candidates = sorted(revisions)
    rows = conn.execute(
        "SELECT s.slot, f.workspace_id FROM unnest(%s::text[], %s::text[]) AS s (slot, revision)"
        " JOIN sortyard.sign_in_flow f ON f.flow_id = s.revision"
        " AND 'byos/' || f.provider || '/' || f.name = s.slot",
        [candidates, [revisions[slot] for slot in candidates]],
    ).fetchall()
    return {r[0]: r[1] for r in rows}


def adopt_revisions(conn: Conn, slots: Iterable[str] | Mapping[str, Any]) -> None:
    """Make the registry's workspace-shared row of each of ``slots`` (as `Revisions`) the
    workspace whose sign-in flow the stored revision names (`revision_owners`): a row an
    earlier version registered to another workspace (by a newer audit entry, say) is moved to
    the flow's. A personal row is left as it is. Under the registry lock.

    The slot's own row (R3, `sortyard.credential_slot`) needs no such move: the
    compare-and-set that made a value live set its workspace, the writer's."""
    for slot, owner in revision_owners(conn, slots).items():
        conn.execute(
            "UPDATE sortyard.model_credential SET workspace_id = %s, updated_at = now()"
            " WHERE id = %s AND scope = 'workspace' AND workspace_id IS DISTINCT FROM %s",
            [owner, slot, owner],
        )


def recorded_writers(conn: Conn, slots: Iterable[str] | Mapping[str, Any]) -> dict[str, str]:
    """Of ``slots`` the registry has no row for (a value stored before the registry, migration
    0029), the workspace that last wrote each, by the newest record of it: an add, rotation or
    removal in the audit log (`credential` entries: every workspace's credential API and
    sign-in wrote one), or the sign-in flow whose write the store holds there: the store's
    revision of the slot's last write (``slots`` as `Revisions`) is that flow's id. A flow is
    no record of a write by itself: a pending, expired or cancelled one wrote nothing, and one
    whose write was written over since is not the last writer. That exact match decides the
    slot whatever the times of other records: the store says the value is that flow's write,
    and a flow's time is when it started, not when its Job wrote (an audit entry of another
    workspace made in between is older than the value). Otherwise the newest record decides; a
    slot with no record, or whose newest record is its removal, is absent. On a tie the record
    of the workspace that sorts last wins."""
    revisions = revisions_of(slots)
    candidates = sorted(revisions)
    if not candidates:
        return {}
    rows = conn.execute(
        "SELECT DISTINCT ON (r.slot) r.slot, r.workspace_id, r.wrote FROM ("
        " SELECT a.doc -> 'object' ->> 'id' AS slot, a.workspace_id, false AS exact,"
        " (a.doc ->> 'ts')::timestamptz AS at, a.action IS DISTINCT FROM 'delete' AS wrote"
        " FROM sortyard.audit_log a WHERE a.doc -> 'object' ->> 'kind' = 'credential'"
        " AND a.doc -> 'object' ->> 'id' = ANY(%s) AND a.action IN ('create', 'update', 'delete')"
        " UNION ALL"
        " SELECT s.slot, f.workspace_id, true, f.created_at, true"
        " FROM unnest(%s::text[], %s::text[]) AS s (slot, revision)"
        " JOIN sortyard.sign_in_flow f ON f.flow_id = s.revision"
        " AND 'byos/' || f.provider || '/' || f.name = s.slot"
        ") r WHERE NOT EXISTS (SELECT 1 FROM sortyard.model_credential c WHERE c.id = r.slot)"
        " ORDER BY r.slot, r.exact DESC, r.at DESC, r.workspace_id DESC",
        [candidates, candidates, [revisions[slot] for slot in candidates]],
    ).fetchall()
    return {r[0]: r[1] for r in rows if r[2]}


def unregistered_foreign(
    conn: Conn, workspace_id: str | None, slots: Iterable[str] | Mapping[str, Any]
) -> frozenset[str]:
    """Of ``slots``, those the registry has no row for that another workspace last wrote
    (`recorded_writers`): a value stored before the registry by the credential API of a
    workspace that is no longer the credential workspace is not this one's to list, use,
    adopt or write over (nor, with none configured, anyone's)."""
    return frozenset(
        slot for slot, writer in recorded_writers(conn, slots).items() if writer != workspace_id
    )


def foreign_slot(conn: Conn, workspace_id: str, slot: str, revision: str | None) -> str | None:
    """Why ``slot`` is not ``workspace_id``'s to write or remove as a shared credential: it is
    registered as a personal credential, or as another workspace's (a backing store reused
    after the credential workspace changed); None when it is not. One answer for each: which
    of the two, and whether a value is stored there, is not the workspace's to learn.

    ``revision`` is the store's revision of the value at ``slot`` as read under the slot's
    lock (None: nothing stored, or no revision): every caller states it, read at the point of
    its write, since the flow it names decides over any registry row (`revision_owners`)."""
    row = conn.execute(
        "SELECT scope, workspace_id FROM sortyard.model_credential WHERE id = %s", [slot]
    ).fetchone()
    # The store's revision naming a sign-in flow decides whose the value is, over the
    # registry's row (`revision_owners`): never another workspace's, whatever it registered.
    owner = revision_owners(conn, {slot: revision}).get(slot)
    if owner is not None and (row is None or row[0] == WORKSPACE):
        return None if owner == workspace_id else NOT_SHARED.format(slot=slot)
    if row is None and not unregistered_foreign(conn, workspace_id, {slot: revision}):
        return None
    if row is not None and (row[0] == WORKSPACE and row[1] == workspace_id):
        return None
    return NOT_SHARED.format(slot=slot)


#: The one refusal of a workspace operation on a slot that is not the workspace's.
NOT_SHARED = (
    "{slot!r} is not one of the workspace's credentials: its name is reserved for personal"
    " credentials, or it is held by another"
)


def check_shared_slot(
    conn: Conn, workspace_id: str, slot: str, *, stored: bool, revision: str | None
) -> None:
    """Refuse a workspace operation (the credential API, a subscription sign-in) on ``slot``
    when the registry holds it as a personal credential or as another workspace's, or, for a
    slot the registry does not hold and nothing is ``stored`` at, when its name has the shape
    reserved for personal ones: one refusal for each (`NOT_SHARED`), so it never tells whose a
    slot is or whether a personal value is stored there. A shared credential stored under such
    a name before the reservation (unregistered, or registered as the workspace's) stays the
    workspace's to rotate and remove. ``revision`` is the store's of the value stored there
    (`recorded_writers`)."""
    if foreign_slot(conn, workspace_id, slot, revision) is not None:
        raise store.unprocessable(NOT_SHARED.format(slot=slot), "credential_slot")
    registered = get_credential(conn, slot) is not None
    if not registered and not stored and is_reserved(slot.rpartition("/")[2]):
        raise store.unprocessable(NOT_SHARED.format(slot=slot), "credential_slot")


def register_shared(conn: Conn, workspace_id: str, slot: str) -> Credential:
    """Register (or keep) the workspace-shared credential at ``slot``, written by the
    workspace's credential API (sortyard.api.credentials) or a subscription sign-in, which
    check and audit the write. A slot registered as a personal credential or another
    workspace's is refused.
    """
    store_kind, _, name = slot.rpartition("/")
    if store_kind not in OF_STORE_KIND or not NAME.fullmatch(name):
        raise store.unprocessable(f"{slot!r} is no workspace credential slot", "credential_slot")
    provider, kind = OF_STORE_KIND[store_kind]
    row = conn.execute(
        "INSERT INTO sortyard.model_credential"
        " (id, workspace_id, scope, owner_id, provider, kind, name, slot)"
        " VALUES (%s, %s, 'workspace', NULL, %s, %s, %s, %s)"
        " ON CONFLICT (id) DO UPDATE SET updated_at = now(), pending = false"
        " WHERE sortyard.model_credential.workspace_id = EXCLUDED.workspace_id"
        " AND sortyard.model_credential.scope = 'workspace'"
        f" RETURNING {_COLUMNS}",
        [slot, workspace_id, provider, kind, name, slot],
    ).fetchone()
    if row is None:
        raise store.conflict(f"{slot!r} is another credential's slot", "credential_slot")
    return _credential(row)


def reserve_shared(conn: Conn, workspace_id: str, slot: str, secrets: CredentialStore) -> None:
    """Reserve ``slot`` for the workspace-shared credential a sign-in will write there (a
    Claude sign-in's Job, or a Codex sign-in's poll, writes the store after the flow was
    started, in a transaction of its own): registered as the
    workspace's, ``pending`` (not usable) until a value is stored and the sign-in completes
    (`register_shared`), so no other workspace (a backing store reused after the credential
    workspace changed) registers it in between and has its value written over. A slot the
    registry holds as another's is refused (`NOT_SHARED`); one already the workspace's is kept as
    it is. `sync_shared` keeps a reservation while a sign-in of its name is on record, and drops
    it after. Under the registry lock (shared) and the slot's, until the transaction ends; the
    store's revision of the value at ``slot`` (`foreign_slot`) is read from ``secrets`` under
    them."""
    store_kind, _, name = slot.rpartition("/")
    if store_kind not in OF_STORE_KIND or not NAME.fullmatch(name):
        raise store.unprocessable(f"{slot!r} is no workspace credential slot", "credential_slot")
    provider, kind = OF_STORE_KIND[store_kind]
    lock_for_write(conn)
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"credential:{slot}"])
    revision = locked_revision(secrets, slot)
    # One another workspace last wrote, unregistered (stored before the registry), is not
    # reserved over: its value would be written over.
    if foreign_slot(conn, workspace_id, slot, revision) is not None:
        raise store.unprocessable(NOT_SHARED.format(slot=slot), "credential_slot")
    conn.execute(
        "INSERT INTO sortyard.model_credential"
        " (id, workspace_id, scope, owner_id, provider, kind, name, slot, pending)"
        " VALUES (%s, %s, 'workspace', NULL, %s, %s, %s, %s, true) ON CONFLICT DO NOTHING",
        [slot, workspace_id, provider, kind, name, slot],
    )
    if foreign_slot(conn, workspace_id, slot, revision) is not None:
        raise store.unprocessable(NOT_SHARED.format(slot=slot), "credential_slot")


def locked_revision(secrets: CredentialStore, slot: str) -> str | None:
    """The store's revision of the value at ``slot`` (None when none is stored), read by a
    caller holding the slot's lock: what `foreign_slot` decides by. 503 when the store fails."""
    try:
        found = secrets.describe(slot)
    except CredentialStoreError as error:
        raise store.ApiError(503, "Service Unavailable", str(error), "credential_store") from None
    revision = found.get("revision") if found.get("set") else None
    return revision if isinstance(revision, str) and revision else None


def claim_shared(
    connect: Callable[[], Conn], workspace_id: str, slot: str, revision: str | None = None
) -> None:
    """Commit ``slot`` as the workspace's, ``pending``, on a connection of its own, before the
    caller's transaction writes a new shared value there: a value published to the store
    while its owning row is still uncommitted would, on a rollback after the write, be left
    with no owner, for another workspace (a backing store reused after the credential workspace
    changed) to take. A slot the registry already holds, as anyone's, is left as it is, and so
    is a new one of a personal name's shape, or one another workspace last wrote: the caller's
    checks refuse what is not the workspace's. A rollback leaves the pending row, unusable;
    `sync_shared` makes it the workspace's credential when a value is stored there, and drops it
    when none is. The caller checks, under its own locks, that the claim still stands
    (`claimed`). Call it before the caller's transaction takes the registry or slot lock.
    ``revision`` is the store's of the value stored there (`recorded_writers`)."""
    store_kind, _, name = slot.rpartition("/")
    if store_kind not in OF_STORE_KIND or not NAME.fullmatch(name) or is_reserved(name):
        return
    provider, kind = OF_STORE_KIND[store_kind]
    with connect() as other, other.transaction():
        lock_for_write(other)
        other.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"credential:{slot}"])
        if unregistered_foreign(other, workspace_id, {slot: revision}):
            return  # another workspace last wrote it: the caller's checks refuse it
        other.execute(
            "INSERT INTO sortyard.model_credential"
            " (id, workspace_id, scope, owner_id, provider, kind, name, slot, pending)"
            " VALUES (%s, %s, 'workspace', NULL, %s, %s, %s, %s, true)"
            " ON CONFLICT DO NOTHING",
            [slot, workspace_id, provider, kind, name, slot],
        )


def claimed(conn: Conn, workspace_id: str, slot: str) -> bool:
    """Whether ``slot`` is registered, committed, as the workspace's shared credential: what a
    new shared value is written under. Ask under the registry lock (shared) and the slot's."""
    found = get_credential(conn, slot, lock=True)
    return found is not None and (found.workspace_id, found.scope) == (workspace_id, WORKSPACE)


def forget_shared(conn: Conn, workspace_id: str, slot: str) -> None:
    """Drop the registry row of a workspace-shared credential the credential API removed."""
    conn.execute(
        "DELETE FROM sortyard.model_credential"
        " WHERE id = %s AND workspace_id = %s AND scope = 'workspace'",
        [slot, workspace_id],
    )


def stored_slots(secrets: CredentialStore) -> frozenset[str]:
    """Every slot the store holds a value at."""
    return frozenset(stored_revisions(secrets))


def stored_revisions(secrets: CredentialStore) -> dict[str, str | None]:
    """Every slot the store holds a value at, with the revision of its last write (`Revisions`)."""
    return revisions_of(
        {
            f"{store_kind}/{entry['name']}": entry
            for store_kind in OF_STORE_KIND
            for entry in secrets.list(store_kind)
            if entry.get("set")
        }
    )


def sync_shared(conn: Conn, workspace_id: str, secrets: CredentialStore) -> list[str]:
    """Make the registry's workspace-shared credentials those set in the store (``secrets`` is
    the workspace's: SORTYARD_CREDENTIAL_WORKSPACE): registers each set credential that is not
    registered as personal or as another workspace's, but registers one the registry does not
    hold (stored before it) as the workspace's that last wrote it, by the record of the write
    (`recorded_writers`), and drops the rows of those no longer
    set, but a sign-in's reservation while its flow is on record (`reserve_shared`).
    Answers the registered ids. The API service runs it at start and on each listing.

    It holds the registry lock exclusively (`lock_for_read`) from before it reads the store
    until the caller's transaction ends: a credential write (which holds it shared until it
    commits) is never between its read of the store and its registration or bulk delete."""
    with conn.transaction():
        lock_for_read(conn)
        revisions = stored_revisions(secrets)
        # A row registered to another workspace than the one whose sign-in wrote the value
        # (the store's revision names its flow) is that workspace's.
        adopt_revisions(conn, revisions)
        taken = foreign_slots(conn, workspace_id)
        stored = sorted(slot for slot in revisions if slot not in taken)
        # A value stored before the registry (migration 0029) is the workspace's only when the
        # newest record of it says this workspace wrote it (or there is none): one another
        # workspace's credential API wrote, the credential workspace since changed, is
        # registered as that workspace's, never adopted.
        writers = recorded_writers(conn, {slot: revisions[slot] for slot in stored})
        found = []
        for slot in stored:
            writer = writers.get(slot, workspace_id)
            if writer == workspace_id:
                register_shared(conn, workspace_id, slot)
                found.append(slot)
                continue
            store_kind, _, name = slot.rpartition("/")
            # Not of a shared credential's shape: left unregistered, and the record keeps it
            # foreign here (`unregistered_foreign`).
            if NAME.fullmatch(name) and not is_reserved(name):
                provider, kind = OF_STORE_KIND[store_kind]
                conn.execute(
                    "INSERT INTO sortyard.model_credential"
                    " (id, workspace_id, scope, owner_id, provider, kind, name, slot)"
                    " VALUES (%s, %s, 'workspace', NULL, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                    [slot, writer, provider, kind, name, slot],
                )
        # A sign-in's reservation (`reserve_shared`) stays while its flow is on record: its
        # Job may still write there.
        conn.execute(
            "DELETE FROM sortyard.model_credential c"
            " WHERE c.workspace_id = %s AND c.scope = 'workspace' AND NOT (c.id = ANY(%s))"
            " AND NOT (c.pending AND EXISTS (SELECT 1 FROM sortyard.sign_in_flow f"
            " WHERE f.workspace_id = c.workspace_id"
            " AND c.id = 'byos/' || f.provider || '/' || f.name))",
            [workspace_id, found],
        )
    return found


# --- settings -----------------------------------------------------------------------------


def _check_setting(setting: Setting) -> None:
    if setting.credential_kind is not None and setting.credential_kind not in CREDENTIAL_KINDS:
        raise store.unprocessable(f"no credential_kind {setting.credential_kind!r}")
    if setting.credential_pin == "":
        raise store.unprocessable("a credential_pin names a credential, or is unset (null)")


def put_setting(
    conn: Conn, workspace_id: str, target: str, key: str, setting: Setting, *, actor: Any
) -> None:
    """Store a stage's (``target`` "stage", ``key`` the stage) or an item's (``target`` "item",
    ``key`` the item id) credential settings; both unset deletes the row."""
    if target not in ("stage", "item"):
        raise store.unprocessable(f"no setting target {target!r}")
    if target == "stage" and key not in STAGES:
        raise store.unprocessable(f"no stage {key!r}")
    _check_setting(setting)
    if setting == UNSET:
        conn.execute(
            "DELETE FROM sortyard.credential_setting"
            " WHERE workspace_id = %s AND target = %s AND key = %s",
            [workspace_id, target, key],
        )
        return
    conn.execute(
        "INSERT INTO sortyard.credential_setting"
        " (workspace_id, target, key, credential_pin, credential_kind, updated_by)"
        " VALUES (%s, %s, %s, %s, %s, %s)"
        " ON CONFLICT (workspace_id, target, key) DO UPDATE SET"
        " credential_pin = EXCLUDED.credential_pin, credential_kind = EXCLUDED.credential_kind,"
        " updated_by = EXCLUDED.updated_by, updated_at = now()",
        [
            workspace_id,
            target,
            key,
            setting.credential_pin,
            setting.credential_kind,
            Jsonb(actor),
        ],
    )


def get_setting(conn: Conn, workspace_id: str, target: str, key: str) -> Setting:
    row = conn.execute(
        "SELECT credential_pin, credential_kind FROM sortyard.credential_setting"
        " WHERE workspace_id = %s AND target = %s AND key = %s",
        [workspace_id, target, key],
    ).fetchone()
    return UNSET if row is None else Setting(row[0], row[1])


# --- run bindings -------------------------------------------------------------------------


@dataclass(frozen=True)
class Run:
    id: str
    workspace_id: str
    item_id: str
    stage: str
    binding: Binding
    bound_by: str
    inherited_from: str | None = None


_RUN = (
    "SELECT id, workspace_id, item_id, stage, principal_id, acting_identity_id, bound_by,"
    " inherited_from FROM sortyard.run_binding WHERE id = %s"
)


def get_run(conn: Conn, run_id: str) -> Run | None:
    row = conn.execute(_RUN, [run_id]).fetchone()
    if row is None:
        return None
    return Run(row[0], row[1], row[2], row[3], Binding(row[1], row[4], row[5]), row[6], row[7])


def _insert_run(conn: Conn, run: Run) -> Run:
    conn.execute(
        "INSERT INTO sortyard.run_binding (id, workspace_id, item_id, stage, principal_id,"
        " acting_identity_id, bound_by, inherited_from) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        [
            run.id,
            run.workspace_id,
            run.item_id,
            run.stage,
            run.binding.principal_id,
            run.binding.acting_identity_id,
            run.bound_by,
            run.inherited_from,
        ],
    )
    return run


def bind_run(
    conn: Conn,
    *,
    workspace_id: str,
    item_id: str,
    stage: str,
    principal_id: str,
    acting_identity_id: str | None = None,
    action: str,
    run_id: str | None = None,
) -> Run:
    """A new stage run bound to (acting identity or none, principal) by an authorized start,
    fix, retry or review-start action. The caller authorized it; nothing here enforces."""
    if action not in BINDING_ACTIONS:
        raise store.unprocessable(f"no binding action {action!r}")
    if stage not in STAGES:
        raise store.unprocessable(f"no stage {stage!r}")
    binding = Binding(workspace_id, principal_id, acting_identity_id)
    run = Run(run_id or f"run-{uuid.uuid4().hex}", workspace_id, item_id, stage, binding, action)
    return _insert_run(conn, run)


def inherit_run(conn: Conn, from_run_id: str, *, stage: str, run_id: str | None = None) -> Run:
    """A run made by an automatic transition (review after build, fix after a failed check or
    review or a merge conflict, retry, resume): the whole stored binding of the run it follows,
    never the principal alone, and never another item's."""
    before = get_run(conn, from_run_id)
    if before is None:
        raise store.not_found("run_binding", from_run_id)
    if stage not in STAGES:
        raise store.unprocessable(f"no stage {stage!r}")
    run = Run(
        run_id or f"run-{uuid.uuid4().hex}",
        before.workspace_id,
        before.item_id,
        stage,
        before.binding,
        "inherit",
        before.id,
    )
    return _insert_run(conn, run)


def _provider(conn: Conn, workspace_id: str, stage: str) -> str:
    from sortyard.api.handlers import PROVIDER_DEFAULTS

    row = conn.execute(
        "SELECT provider FROM sortyard.provider_config WHERE (workspace_id, stage) = (%s, %s)",
        [workspace_id, stage],
    ).fetchone()
    return str(row[0]) if row is not None else PROVIDER_DEFAULTS[stage][0]


def resolve_run(
    conn: Conn,
    run_id: str,
    *,
    now: dt.datetime | None = None,
    secrets: CredentialStore | None = None,
    declared: Collection[str] = (),
    kinds: Mapping[str, Collection[str]] | None = None,
) -> Resolution:
    """Resolve a run by its own binding, its item's project and its stage's provider and
    settings, and record the credential's id and scope, the step and the reason on the run.
    With ``secrets``, a registered credential the store holds no value for is not usable.
    ``declared``: the providers whose Jobs run on their own declared secrets and on no stored
    credential; a run on one resolves to none, and starts, unless a pin or the bound
    principal's rights decide otherwise. ``kinds``: the store kinds each configured provider's
    template lists; a pin of any other kind stops the run (`PIN_UNSUPPORTED`), recorded as
    resolved to nothing (a provider with no template, or None: nothing to check a pin by)."""
    run = get_run(conn, run_id)
    if run is None:
        raise store.not_found("run_binding", run_id)
    ws, binding = run.workspace_id, run.binding
    provider = _provider(conn, ws, run.stage)
    stage_setting = get_setting(conn, ws, "stage", run.stage)
    item_setting = get_setting(conn, ws, "item", run.item_id)
    found = credentials(conn, ws)
    for pin in (stage_setting.credential_pin, item_setting.credential_pin):
        if pin is not None and all(c.id != pin for c in found):
            elsewhere = get_credential(conn, pin)
            if elsewhere is not None:
                found.append(elsewhere)
    member = p.member(conn, ws, binding.principal_id)
    project = conn.execute(
        "SELECT project_id FROM sortyard.item WHERE (workspace_id, id) = (%s, %s)",
        [ws, run.item_id],
    ).fetchone()
    identity = None
    if binding.acting_identity_id is not None:
        identity = p.get_identity(conn, ws, binding.acting_identity_id)
        if identity is None:  # gone, or another workspace's: it grants nothing
            identity = ActingIdentity(
                binding.acting_identity_id, ws, "", "", "", frozenset(), dt.datetime.now(dt.UTC)
            )
    held = None
    if secrets is not None:
        try:
            held = stored_slots(secrets)
        except CredentialStoreError:  # not read now: the registry is trusted, as without one
            held = None
    resolution = resolve(
        stage=run.stage,
        provider=provider,
        binding=binding,
        member=member,
        identity=identity,
        credentials=found,
        stage_setting=stage_setting,
        item_setting=item_setting,
        now=now,
        project_id=None if project is None else project[0],
        stored=held,
    )
    if (
        kinds is not None
        and provider in kinds
        and resolution.step in (STAGE_PIN, ITEM_PIN)
        and resolution.credential_id is not None
        and (of := resolution.credential_id.rpartition("/")[0]) not in kinds[provider]
    ):
        shown = withhold_personal(repr(resolution.credential_id))
        said = f"{shown} is a {of} credential; the {provider} provider is configured for"
        listed = ", ".join(kinds[provider]) or "no stored credential kind"
        resolution = _stop(resolution.step, PIN_UNSUPPORTED, f"{said} {listed}")
    if provider in declared and (
        resolution.step in (PERSONAL_STEP, WORKSPACE_STEP) or resolution.reason == NO_CREDENTIAL
    ):
        said = DECLARED_DETAIL.format(stage=run.stage, provider=provider)
        resolution = Resolution(NONE, detail=said)
    conn.execute(
        "UPDATE sortyard.run_binding SET provider = %s, credential_id = %s,"
        " credential_scope = %s, credential_step = %s, credential_reason = %s,"
        " resolved_at = now() WHERE id = %s",
        [
            provider if run.stage in MODEL_STAGES else None,
            resolution.credential_id,
            resolution.scope,
            resolution.step,
            resolution.reason,
            run_id,
        ],
    )
    return dataclasses.replace(resolution, provider=provider if run.stage in MODEL_STAGES else None)


# --- the run path ---------------------------------------------------------------------------

#: The action a person's granted request binds a run of each stage by.
REQUEST_ACTION: Mapping[str, str] = {"build": "retry", "fix": "fix", "review": "review_start"}


def run_id_of(workspace_id: str, item_id: str, stage: str, dispatch: int) -> str:
    """The run of one stay: the same for each record of it (a retried record step, a resume)."""
    digest = hashlib.sha256(f"{workspace_id}\0{item_id}\0{stage}\0{dispatch}".encode())
    return f"run-{digest.hexdigest()[:40]}"


def _principal(conn: Conn, workspace_id: str, actor: Any) -> tuple[str, str | None] | None:
    """The workspace member an action's actor is, and the acting identity it acted through:
    (principal id, None) for a person acting directly ({"kind": "operator", "id": ...}),
    (principal id, identity id) for an acting identity of the workspace ({"kind": "identity",
    ...}); None for any other (an agent, a role binding's token naming no principal).

    An identity is bound as it acted, whatever it holds now: revoked since, or its principal no
    longer a member. The action was authorized when it was taken; what the run may use now is
    `resolve_run`'s, from the identity and membership as stored now (`p.effective_rights`
    grants a revoked identity, or a departed principal, nothing, so its run resolves to no
    credential and no Job is made: `sortyard.lane.worker.Unresolved`). Dropping the binding
    instead would leave the run unbound, its Job made on a pool credential and its use never
    recorded (R2, R4)."""
    if not isinstance(actor, Mapping):
        return None
    if actor.get("kind") == "identity":
        identity = p.get_identity(conn, workspace_id, str(actor.get("id", "")))
        return None if identity is None else (identity.principal_id, identity.id)
    if actor.get("kind") != "operator":
        return None
    found = p.member(conn, workspace_id, str(actor.get("id", "")))
    return None if found is None else (found.principal_id, None)


def _admitted_by(conn: Conn, workspace_id: str, item_id: str) -> Any:
    row = conn.execute(
        "SELECT doc -> 'actor' FROM sortyard.audit_log WHERE workspace_id = %s"
        " AND action = 'create' AND doc -> 'object' = %s ORDER BY recorded_at, id LIMIT 1",
        [workspace_id, Jsonb({"kind": "item", "id": item_id})],
    ).fetchone()
    return None if row is None else row[0]


def record_stage_run(
    conn: Conn,
    *,
    workspace_id: str,
    item_id: str,
    stage: str,
    dispatch: int,
    requested_by: Any = None,
    secrets: CredentialStore | None = None,
    declared: Collection[str] = (),
    kinds: Mapping[str, Collection[str]] | None = None,
) -> tuple[Run, Resolution] | None:
    """The run of a stay in a model stage, as the lane runtime records the transition into it:
    bound once, when first recorded, by the person's granted request that sent the item there
    (``requested_by``, the request's actor), else inheriting the item's latest run, else to
    the principal who admitted the item (`start`); then resolved (each record again: what is
    stored now). None when no principal of the workspace took the action (no binding)."""
    if stage not in MODEL_STAGES:
        raise ValueError(f"no model stage {stage!r}")
    run_id = run_id_of(workspace_id, item_id, stage, dispatch)
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"run:{workspace_id}:{item_id}"])
    run = get_run(conn, run_id)
    if run is None:
        requester = _principal(conn, workspace_id, requested_by)
        latest = conn.execute(
            "SELECT id FROM sortyard.run_binding WHERE (workspace_id, item_id) = (%s, %s)"
            " ORDER BY created_at DESC, id DESC LIMIT 1",
            [workspace_id, item_id],
        ).fetchone()
        if requester is not None:
            run = bind_run(
                conn,
                workspace_id=workspace_id,
                item_id=item_id,
                stage=stage,
                principal_id=requester[0],
                acting_identity_id=requester[1],
                action=REQUEST_ACTION[stage],
                run_id=run_id,
            )
        elif latest is not None:
            run = inherit_run(conn, latest[0], stage=stage, run_id=run_id)
        else:
            admitter = _principal(conn, workspace_id, _admitted_by(conn, workspace_id, item_id))
            if admitter is None:
                return None
            run = bind_run(
                conn,
                workspace_id=workspace_id,
                item_id=item_id,
                stage=stage,
                principal_id=admitter[0],
                acting_identity_id=admitter[1],
                action="start",
                run_id=run_id,
            )
    return run, resolve_run(conn, run.id, secrets=secrets, declared=declared, kinds=kinds)


def resolved_runs(
    connect: Callable[[], Any],
) -> Callable[[str, str, str, int], dict[str, Any] | None]:
    """The launcher's `resolved` (sortyard.lane.worker): what the run of a stay (tenant, item,
    stage, dispatch) resolved to when its transition was recorded (`record_stage_run`): its
    `credential_id`, `credential_scope`, `credential_step`, `credential_reason`, the bound
    `principal_id` and the `provider` it was resolved on; None when the stay has no run, or it
    was never resolved."""

    def resolved(tenant: str, item: str, stage: str, dispatch: int) -> dict[str, Any] | None:
        with connect() as conn:
            row = conn.execute(
                "SELECT credential_id, credential_scope, credential_step, credential_reason,"
                " principal_id, provider FROM sortyard.run_binding WHERE id = %s"
                " AND resolved_at IS NOT NULL",
                [run_id_of(tenant, item, stage, dispatch)],
            ).fetchone()
        if row is None:
            return None
        keys = (
            "credential_id",
            "credential_scope",
            "credential_step",
            "credential_reason",
            "principal_id",
            "provider",
        )
        return dict(zip(keys, row, strict=True))

    return resolved


#: The service account a stage run's worker Job acts as (the `sortyard-worker` entry point):
#: its push and report, and its use of the run's credential, are this actor's, on behalf of
#: the principal the run is bound to (SY-DEC-028 (4).1).
WORKER = {"kind": "agent", "id": "sortyard-worker"}


def run_parties(run: Run) -> dict[str, Any]:
    """What an action a service account takes on ``run`` records besides its actor: the
    principal the run is bound to, its acting identity (None when the principal started it
    directly) and the run, from the run's own stored binding."""
    return {
        "on_behalf_of": {"kind": "principal", "id": run.binding.principal_id},
        "acting_identity_id": run.binding.acting_identity_id,
        "run_id": run.id,
    }


def _audit_lock(conn: Conn, run: str, job: str) -> None:
    """Hold, to the transaction's end, the lock every recorder of a Job attempt's audits (its
    use, push, report, never-started deletion) takes before it checks for one and inserts it:
    two recorders of the same Job (an observer and a cleanup) never both insert."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"run-audit:{run}:{job}"])


def record_credential_use(
    conn: Conn,
    *,
    workspace_id: str,
    item_id: str,
    stage: str,
    dispatch: int,
    attempt: int,
    job: str,
    credential: Mapping[str, Any],
) -> bool:
    """A worker Job attempt's use of the stored credential it was made with, recorded once per
    attempt from the one piece of evidence there is (SY-DEC-028 (4).1): the credential-use
    record (``credential``) the worker's agent container wrote at the single point its agent
    process started on that credential: the credential id, the scope captured when the Job's
    credential was selected, the run and the Job attempt. The scope recorded is that record's,
    never the slot's current one (a slot deleted and claimed again with another scope while the
    Job ran changes nothing). An AuditLog entry (action ``use``) and its Event name the
    credential by id and scope (never its value), by the worker's service account on behalf of
    the principal the run is bound to, with its acting identity and the run, from the run's
    stored binding. Nothing is recorded for a record of another run, or a run with no binding;
    answers whether a use was recorded."""
    slot = str(credential.get("credential_id") or "")
    scope = credential.get("credential_scope")
    if not slot or scope not in (WORKSPACE, PERSONAL) or stage not in MODEL_STAGES:
        return False
    expected = run_id_of(workspace_id, item_id, stage, dispatch)
    if credential.get("run_id") != expected or credential.get("job") != job:
        return False
    run = get_run(conn, expected)
    if run is None:
        return False
    # One audit per Job attempt across concurrent recorders (an observer and a cleanup that
    # read the same Job): the check and the insert run under one lock per run and Job.
    _audit_lock(conn, run.id, job)
    used = conn.execute(
        "SELECT 1 FROM sortyard.audit_log WHERE workspace_id = %s AND action = 'use'"
        " AND doc ->> 'run_id' = %s AND doc -> 'after' ->> 'job' = %s LIMIT 1",
        [run.workspace_id, run.id, job],
    ).fetchone()
    if used is not None:
        return False
    named = {"credential_id": slot, "credential_scope": str(scope)}
    store.record(
        conn,
        run.workspace_id,
        dict(WORKER),
        "credential",
        slot,
        action="use",
        transition="use",
        before=None,
        after={
            **named,
            "provider": credential.get("provider"),
            "stage": run.stage,
            "item_id": run.item_id,
            "attempt": attempt,
            "job": job,
        },
        facts={**named, "attempt": attempt},
        channel="system",
        **run_parties(run),
    )
    return True


# The deletions of a worker Job `Launcher.release` records (R4), by the act it hands the
# recorder, with the reason each is audited under: for every stay, bound to a run or not.
DELETIONS: dict[str, str] = {
    # The one Job deleted with no result collected: its pod was known never to start.
    "unstarted": "its pod never started",
    # A release resumed: its results were collected and its pods let go before the delete was
    # interrupted; the next sweep deleted it.
    "released": "its release was resumed after its results were collected",
    # A pre-gate Job an earlier kernel collected whole (its kept log closed complete).
    "collected": "an earlier kernel collected it whole",
}


def record_worker_acts(
    conn: Conn,
    *,
    workspace_id: str,
    item_id: str,
    stage: str,
    dispatch: int,
    attempt: int,
    job: str,
    acts: Mapping[str, Any],
) -> list[str]:
    """What a worker Job attempt's own result shows it did on its stay's run (SY-DEC-028
    (4).1): its push, when the result names the head it pushed (a failed result's too: a build
    stopped at its limit pushes, then fails), its report of the outcome, and the deletion of a
    Job (``delete``, `DELETIONS`: one whose pod was known never to start, the one Job deleted
    with no result collected, SY-DEC-028 (4).1; a resumed release; a pre-gate Job collected
    whole). Each is an AuditLog entry (action ``push``, ``report`` or
    ``delete``) and its Event, by the worker's service account on
    behalf of the principal the run is bound to, with its acting identity and the run, from the
    run's stored binding; recorded once per attempt. For a stay whose run has no binding, only
    its deletion, on behalf of the workspace's system principal; answers the actions recorded."""
    run = (
        get_run(conn, run_id_of(workspace_id, item_id, stage, dispatch))
        if stage in MODEL_STAGES
        else None
    )
    if run is None:
        # A stay with no run binding: its push and report are not audited here, as before. A
        # spec, design or design-review stay never has one, so every deletion of its Job is
        # (R4), as every Job kind shares the one release path (`Launcher.release`): the one
        # exception (its pod never started), a resumed release and a pre-gate Job collected
        # whole. A model stage not bound has its resumed release recorded, as before. Each by
        # the worker's service account on behalf of the workspace's system principal.
        kept: tuple[str, ...] = tuple(DELETIONS) if stage not in MODEL_STAGES else ("released",)
        if stage == states.COMMAND:
            # A command's report is the record of its results branch (sy-command-runs, R4): kept
            # whatever its Job's phase and its item's state, as nothing else may be left of it.
            kept = (*kept, "report", "command", "pod", "selected")
        acts = {act: acts.get(act) for act in kept}
        if not any(value for act, value in acts.items() if act not in ("pod", "selected")):
            return []
    _audit_lock(conn, run.id if run else f"{workspace_id}:{item_id}", job)
    done: list[str] = []
    pushed, reported = acts.get("pushed"), acts.get("report")
    ran = acts["command"] if isinstance(acts.get("command"), Mapping) else {}
    branch = {"branch": acts["branch"]} if isinstance(acts.get("branch"), str) else {}
    # The pod of the Job that wrote it: each pod's push and report is its own evidence, kept by
    # pod (R4), so one pod's report never stands for another's push.
    pod = acts.get("pod") if isinstance(acts.get("pod"), str) else None
    where = {"pod": pod} if pod else {}
    # Whether the Job's outcome is that pod's report (a command's). It is known only once every
    # pod has ended, so a report recorded before that is recorded once more, with it.
    selected = acts.get("selected") is True
    chosen = {"selected": True} if selected else {}
    for action, after in (
        # With the branch the result names (the item keeps it: `store.PUSHED_BRANCH`).
        ("push", {"head": pushed, **branch} if isinstance(pushed, str) and pushed else None),
        (
            "report",
            {"outcome": reported, **ran, **chosen}
            if isinstance(reported, str) and reported
            else None,
        ),
        # Each deletion `Launcher.release` records (`DELETIONS`), with its reason.
        *(
            ("delete", {"reason": reason} if acts.get(act) else None)
            for act, reason in DELETIONS.items()
        ),
    ):
        if after is None:
            continue
        seen = conn.execute(
            "SELECT 1 FROM sortyard.audit_log WHERE workspace_id = %s AND action = %s"
            " AND coalesce(doc ->> 'run_id', '') = %s AND doc -> 'object' ->> 'id' = %s"
            " AND doc -> 'after' ->> 'job' = %s"
            " AND coalesce(doc -> 'after' ->> 'pod', '') = %s"
            " AND (NOT %s OR doc -> 'after' -> 'selected' = 'true'::jsonb) LIMIT 1",
            [
                *(workspace_id, action, run.id if run else "", item_id, job, pod or ""),
                selected and action == "report",
            ],
        ).fetchone()
        if seen is not None:
            continue
        store.record(
            conn,
            workspace_id,
            dict(WORKER),
            "item",
            item_id,
            action=action,
            transition=action,
            before=None,
            after={**after, "stage": stage, "attempt": attempt, "job": job, **where},
            facts={**after, "attempt": attempt},
            channel="system",
            **(run_parties(run) if run else {}),
        )
        done.append(action)
    return done


def run_record(run: Run, resolution: Resolution) -> dict[str, Any]:
    """What the transition into the stay records of its run: the binding and the credential's
    id and scope (never its value), the step and the reason."""
    return {
        "id": run.id,
        "stage": run.stage,
        "provider": resolution.provider,
        "principal_id": run.binding.principal_id,
        "acting_identity_id": run.binding.acting_identity_id,
        "bound_by": run.bound_by,
        "inherited_from": run.inherited_from,
        "credential_id": resolution.credential_id,
        "credential_scope": resolution.scope,
        "credential_step": resolution.step,
        "credential_reason": resolution.reason,
        # What the run lacks or why it stops (provider and stage named), or that it starts on
        # its provider's declared secrets; none when it starts on a credential.
        "credential_detail": resolution.detail or None,
    }


def stage_runs(
    connect: Callable[[], Any],
    secrets: CredentialStore | None = None,
    declared: Collection[str] = (),
    kinds: Mapping[str, Collection[str]] | None = None,
) -> Callable[[str, str, str, int, Any], dict[str, Any] | None]:
    """The lane runtime's `stage_run` (sortyard.lane.runtime): `record_stage_run` in its own
    transaction, answering `run_record`, or None when the run has no binding. ``declared``:
    the providers that run on their own declared secrets alone, and ``kinds`` the store kinds
    each provider's template lists (`resolve_run`)."""

    def stage_run(
        tenant: str, item: str, stage: str, dispatch: int, requested_by: Any
    ) -> dict[str, Any] | None:
        with connect() as conn:
            got = record_stage_run(
                conn,
                workspace_id=tenant,
                item_id=item,
                stage=stage,
                dispatch=dispatch,
                requested_by=requested_by,
                secrets=secrets,
                declared=declared,
                kinds=kinds,
            )
        return None if got is None else run_record(*got)

    return stage_run


def credential_uses(
    connect: Callable[[], Any],
) -> Callable[[str, str, str, int, int, str, Mapping[str, Any]], bool]:
    """The lane launcher's `used` (sortyard.lane.worker.CredentialUse): `record_credential_use`
    of the credential-use record a worker Job attempt's agent container wrote, in its own
    transaction."""

    def used(
        tenant: str,
        item: str,
        stage: str,
        dispatch: int,
        attempt: int,
        job: str,
        credential: Mapping[str, Any],
    ) -> bool:
        with connect() as conn:
            return record_credential_use(
                conn,
                workspace_id=tenant,
                item_id=item,
                stage=stage,
                dispatch=dispatch,
                attempt=attempt,
                job=job,
                credential=credential,
            )

    return used


def worker_acts(
    connect: Callable[[], Any],
) -> Callable[[str, str, str, int, int, str, Mapping[str, Any]], list[str]]:
    """The lane launcher's `acted` (sortyard.lane.worker.WorkerActs): `record_worker_acts` of
    a worker Job attempt that ended, in its own transaction."""

    def acted(
        tenant: str,
        item: str,
        stage: str,
        dispatch: int,
        attempt: int,
        job: str,
        acts: Mapping[str, Any],
    ) -> list[str]:
        with connect() as conn:
            return record_worker_acts(
                conn,
                workspace_id=tenant,
                item_id=item,
                stage=stage,
                dispatch=dispatch,
                attempt=attempt,
                job=job,
                acts=acts,
            )

    return acted
