"""The workspace's model credentials, write-only (owner intents I96, I98, I106).

Each kind (`byos/claude`, `byos/codex`, `byok/anthropic`, `byok/openai`) holds any number of
named credentials. `listCredentials` answers, for every kind, each credential's name, whether it
is set, its keys, when and by whom it was last written, and its status (null until a keeper
reports one): never a value. `setCredential` adds a name (201) or rotates one (200);
`removeCredential` removes one name (204). `setCredential` is admin's alone, as `createSecret`
is; `removeCredential` is admin's, and an operator's for a subscription (byos) only (SY-DEC-033):
an operator signs subscriptions in (subscriptions.py) and removes them, never an API key.

A value goes from the request body straight to the CredentialStore (`sortyard.secrets`): no
database row, audit entry, event, log line, problem body or response holds it. The audit entry
names the slot, its keys and the actor. The API never calls the store's `read`. A credential
set here is registered as the workspace's shared credential for the resolver
(`sortyard.credential_precedence`, SY-DEC-028 (3)), and a listing registers what the store
holds besides (`sync_shared`). A personal credential (the registry's: `personal_slots`) is
neither listed nor reached here: it is its owner's alone; nor is one the registry holds as
another workspace's (`foreign_slots`). A new credential may not take a
personal one's name shape (`slots.is_reserved`); one stored under it before stays the
workspace's.

The store is the installation's, not a workspace's (the worker Jobs of the installation mount
it), so the credentials belong to one workspace, SORTYARD_CREDENTIAL_WORKSPACE. Unset, every
credential operation answers 503 (nothing is shared by default); another workspace's call is
404. A write to one slot holds a
transaction-scoped advisory lock from before it looks whether the slot is set until it
commits, so add or rotate (201 or 200) and the audit's order follow the order of the writes,
across API replicas. Every write holds the credential registry's lock shared, and a listing
holds it exclusively from before it reads the store (`credential_precedence.REGISTRY_LOCK`), so
a listing never shows a value whose ownership row changed after it was read.
"""

from __future__ import annotations

import functools
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from sortyard import credential_precedence, principals
from sortyard.api import store
from sortyard.api.handlers import (
    CredentialAccess,
    Reply,
    Request,
    handles,
    object_body,
    workspace_wide,
)
from sortyard.api.store import ApiError, Doc, forbidden, unprocessable
from sortyard.secrets import CredentialStore, CredentialStoreError
from sortyard.secrets import revision as slot_revision
from sortyard.secrets.capacity import marked
from sortyard.secrets.slots import KINDS, keys_of, slugify, split
from sortyard.secrets.slots import is_reserved as slots_reserved

#: The largest setCredential body the service reads (a subscription login is a few KiB).
MAX_BODY = 64 * 1024
AUDIT_KIND = "credential"

Credentials = CredentialAccess


def credential_access(req: Request) -> CredentialAccess:
    """The credential access, once the request's workspace is the one credentials belong to."""
    access = req.credentials
    owner = access.workspace if access is not None else None
    if owner is None:
        raise ApiError(
            503,
            "Service Unavailable",
            "no workspace is configured for this installation's credentials "
            "(SORTYARD_CREDENTIAL_WORKSPACE, chart kernel.credentialWorkspace)",
            "credential_workspace",
        )
    if req.workspace_id != owner:
        raise ApiError(
            404,
            "Not Found",
            "this installation keeps its credentials in another workspace "
            "(SORTYARD_CREDENTIAL_WORKSPACE)",
            "not_found",
        )
    assert access is not None  # owner came from it
    return access


def open_store(access: CredentialAccess) -> CredentialStore:
    try:
        return access.open()
    except CredentialStoreError as error:
        raise _unavailable(f"the credential store could not be opened: {error}") from None


def slots_of(req: Request, access: CredentialAccess) -> slot_revision.Slots:
    """The workspace's credentials as the request sees them (R3): each slot resolved through
    its pointer in the database (read in the request's transaction), its value in the store;
    a write is the one compare-and-set (`sortyard.secrets.revision.write`)."""
    return slot_revision.Slots(open_store(access), connect=req.connect, conn=req.conn)


def _unavailable(detail: str) -> ApiError:
    return ApiError(503, "Service Unavailable", detail, "credential_store")


def _call(what: Callable[[], Any]) -> Any:
    """A store call; its failure is a 503 naming no value (the store's errors never hold one)."""
    try:
        return what()
    except CredentialStoreError as error:
        raise _unavailable(f"the credential store failed: {error}") from None


def shared_write(req: Request) -> None:
    """A signed-in person (a session) writes a workspace-shared credential by their workspace
    role (SY-DEC-028 (2).4): an owner or admin, never role=member or a viewer (403 `role`).
    A machine principal's token (sy-automation-principal) is asked the same, by its membership:
    a member, so never. A subscription sign-in writes one too (sortyard.api.subscriptions):
    each of its operations asks the same."""
    session = req.principal.token_id.startswith(principals.SESSION_ID_PREFIX)
    if not session and not req.principal.machine:
        return
    member = principals.member(req.conn, req.workspace_id, str(req.actor.get("id", "")))
    resource = principals.Resource("model_credential", req.workspace_id)
    principals.can(member, None, principals.SHARED_CREDENTIAL_WRITE, resource).require()


def _slot(req: Request) -> str:
    source, provider, name = (req.params[k] for k in ("source", "provider", "name"))
    # A name in the path was typed by a person: it is slugified, as a sign-in's name is,
    # so "Hessian" addresses the credential stored as "hessian" instead of being refused.
    slug = slugify(name)
    if not slug:
        raise unprocessable("the name must contain at least one letter or digit", "credential_slot")
    slot = f"{source}/{provider}/{slug}"
    try:
        split(slot)
    except ValueError as error:
        raise unprocessable(str(error), "credential_slot") from None
    return slot


def _writers(req: Request) -> dict[str, Doc]:
    """The actor of the last add or rotate of each slot, from this workspace's audit log."""
    rows = req.conn.execute(
        "SELECT DISTINCT ON (doc -> 'object' ->> 'id') doc -> 'object' ->> 'id', doc -> 'actor'"
        " FROM sortyard.audit_log WHERE workspace_id = %s"
        " AND doc -> 'object' ->> 'kind' = %s AND action IN ('create', 'update')"
        " ORDER BY doc -> 'object' ->> 'id', doc ->> 'ts' DESC",
        (req.workspace_id, AUDIT_KIND),
    ).fetchall()
    return {row[0]: row[1] for row in rows}


def capacity_of(until: datetime | None) -> Doc:
    """A credential's capacity: exhausted until a time (a Job ran out of quota on it, and it
    has not been written since), else ok (SY-DEC-031)."""
    if until is None:
        return {"state": "ok", "until": None}
    return {"state": "exhausted", "until": until.astimezone(UTC).isoformat().replace("+00:00", "Z")}


def _entry(
    kind: str, found: Doc, writers: dict[str, Doc], out: Mapping[str, datetime] | None = None
) -> Doc:
    name = found["name"]
    return {
        "kind": kind,
        "name": name,
        "set": bool(found["set"]),
        "keys": list(found["keys"]),
        "updated_at": found["updated_at"],
        "updated_by": writers.get(f"{kind}/{name}"),
        "status": found.get("status"),
        "capacity": capacity_of((out or {}).get(f"{kind}/{name}")),
        # The slot's write revision (R3): what a refresh begun now gives back to be fenced by.
        "revision": found.get("slot_revision"),
    }


def _serialize(req: Request, slot: str) -> None:
    """One write to a slot at a time, across replicas, until the request's transaction ends."""
    req.conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"credential:{slot}",))


@handles("listCredentials")
def list_credentials(req: Request) -> Reply:
    credentials = slots_of(req, credential_access(req))
    # No credential write lands between the store's listing and the registry read that says
    # whose each listed value is: both under the registry lock, held until the request ends.
    credential_precedence.lock_for_read(req.conn)
    writers = _writers(req)
    listed = {kind: _call(functools.partial(credentials.list, kind)) for kind in KINDS}
    every = {f"{k}/{f['name']}": f for k, found in listed.items() for f in found if f.get("set")}
    out = marked(req.conn, every, time.time())
    # The resolver's registry follows the store (a sign-in or an earlier version wrote there).
    _call(lambda: credential_precedence.sync_shared(req.conn, req.workspace_id, credentials))
    # Neither a personal credential nor another workspace's is this workspace's to see.
    foreign = credential_precedence.foreign_slots(req.conn, req.workspace_id, every)
    # Each value is listed with the revision it was written at, read with it from the slot's
    # row (R3): what a refresh of it gives back. A removed name is listed with its tombstone's
    # revision: what a new write of that name gives (none would be refused).
    kinds = []
    for kind in KINDS:
        shared = [f for f in listed[kind] if f.get("set") and f"{kind}/{f['name']}" not in foreign]
        entries = [_entry(kind, f, writers, out) for f in shared]
        gone = [
            {"name": f["name"], "revision": f["slot_revision"]}
            for f in _call(functools.partial(credentials.removed, kind))
            if not slots_reserved(f["name"])
        ]
        kinds.append(
            {"kind": kind, "keys": list(keys_of(kind)), "credentials": entries, "removed": gone}
        )
    return Reply(200, {"kinds": kinds})


@handles("setCredential")
def set_credential(req: Request) -> Reply:
    shared_write(req)
    access = credential_access(req)
    workspace_wide(req.principal, "the workspace's credentials")
    slot = _slot(req)
    kind, name = split(slot)
    body = object_body(req)
    # The problems below never echo what was sent: a misplaced value (as a property name, too)
    # would land in them.
    if set(body) - {"revision"} != {"files"}:
        raise unprocessable(
            'the body must be {"files": {...}} and, for a refresh, "revision"', "credential_body"
        )
    # Every write of a slot that holds a value or was removed (a rotation, a keeper's refresh,
    # a new value after a removal) gives the slot revision it read (the listing's `revision`,
    # or a removed name's, R3): its write is a compare-and-set against that revision, refused
    # (409 stale_revision) when anything wrote or removed the slot since, and refused (409
    # revision_required) when it gives none: no writer takes the current revision afresh. Only
    # a slot never written may be written with none: there is nothing it could be stale on.
    held = body.get("revision")
    if "revision" in body and (not isinstance(held, int) or isinstance(held, bool) or held < 1):
        raise unprocessable("revision must be the slot's revision, an integer", "credential_body")
    files = body["files"]
    keys = keys_of(kind)
    if not isinstance(files, dict) or set(files) != set(keys):
        raise unprocessable(f"files must carry exactly the keys {list(keys)}", "credential_keys")
    if not all(isinstance(value, str) and value for value in files.values()):
        raise unprocessable("each file must be a non-empty string", "credential_keys")
    credentials = slots_of(req, access)
    # The slot's ownership commits before the value is written, on a connection of its own: a
    # rollback after the write must not leave the value with no workspace's row over it.
    if req.connect is None:
        raise ApiError(503, "Service Unavailable", "no database to commit to", "database")
    seen = _call(lambda: credentials.describe(slot)).get("revision") or None
    credential_precedence.claim_shared(req.connect, req.workspace_id, slot, seen)
    credential_precedence.lock_for_write(req.conn)
    _serialize(req, slot)
    described = _call(lambda: credentials.describe(slot))
    existed = bool(described["set"])
    # One principal's own (SY-DEC-028 (3)): no role acts on another's personal credential here.
    credential_precedence.check_shared_slot(
        req.conn,
        req.workspace_id,
        slot,
        stored=existed,
        revision=described.get("revision") or None,
    )
    if not existed and not credential_precedence.claimed(req.conn, req.workspace_id, slot):
        # Dropped in between (a sync found nothing stored there, or a removal): no new value
        # is written that no committed row says is the workspace's. (A value already stored is
        # rotated: a rollback leaves its ownership as it was.)
        raise store.conflict(f"{slot!r} changed while it was written: try again", "credential_slot")
    # Audited first, inside the request's transaction: a failed store write rolls it back.
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        AUDIT_KIND,
        slot,
        action="update" if existed else "create",
        transition="rotate" if existed else "add",
        before={"keys": sorted(keys)} if existed else None,
        after={"keys": sorted(keys)},
    )
    # The resolver's registry (sortyard.credential_precedence): a workspace-shared credential.
    credential_precedence.register_shared(req.conn, req.workspace_id, slot)
    # The write is a compare-and-set on the slot's revision (R3), moving its pointer to the
    # value's own new object, in the request's transaction: the slot moves with its audit and
    # its registry row, or not at all (a value object a rollback leaves is collected).
    fenced(req, credentials, slot, {k: v.encode() for k, v in files.items()}, held=held)
    found = {"name": name, **_call(lambda: credentials.describe(slot))}
    return Reply(200 if existed else 201, _entry(kind, found, {slot: req.actor}))


@handles("removeCredential")
def remove_credential(req: Request) -> Reply:
    # An operator removes a subscription, never an API key: refused before anything else is
    # looked at (the credential workspace, the slot), as a role outside the matrix is, so the
    # answer says nothing of what is set or where (SY-DEC-033).
    if req.principal.role != "admin" and req.params.get("source") != "byos":
        raise forbidden(
            f"role {req.principal.role!r} may remove a subscription (byos) credential only;"
            " an API key (byok) is an admin's to remove",
            "role",
        )
    shared_write(req)
    access = credential_access(req)
    workspace_wide(req.principal, "the workspace's credentials")
    slot = _slot(req)
    kind, _ = split(slot)
    credentials = slots_of(req, access)
    # The revision the remover read (`?revision=`, R3): the removal is a compare-and-set
    # against it, refused when anything wrote the slot since; a removal of a credential that
    # holds a value without one is refused (`revision_required`), so a removal sent against
    # an old listing never removes a value written since.
    held = query_revision(req)
    credential_precedence.lock_for_write(req.conn)
    _serialize(req, slot)
    # A personal credential's slot, or another workspace's, is not found here, whether a value
    # is stored there or not: the answer is the one an empty slot gets.
    described = _call(lambda: credentials.describe(slot))
    revision = described.get("revision") or None
    if credential_precedence.foreign_slot(req.conn, req.workspace_id, slot, revision) is not None:
        raise store.not_found("credential", slot)
    if not described["set"] and not _awaiting_first_value(req, slot):
        raise store.not_found("credential", slot)
    # A sign-in still running for this slot does not hold the removal: the removal bumps the
    # slot's revision (`fenced` below), so that sign-in's store is refused whenever it lands.
    # That holds for a first sign-in too: a slot this workspace holds with no value yet (a
    # sign-in was given its revision, or accepted to be) is removed as a tombstone, so neither
    # its delayed store nor its delayed launch takes it.
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        AUDIT_KIND,
        slot,
        action="delete",
        transition="remove",
        before={"keys": sorted(keys_of(kind))},
        after=None,
    )
    credential_precedence.forget_shared(req.conn, req.workspace_id, slot)
    # The removal bumps the slot's revision and leaves a tombstone (R3): a write of any
    # earlier revision (a sign-in's late store, a retry, a refresh) is refused from now on.
    fenced(req, credentials, slot, None, held=held)
    return Reply(204)


def query_revision(req: Request) -> int | None:
    """A removal's `?revision=` (R3): the slot revision the remover read, or None."""
    raw = req.query.get("revision")
    if raw is None:
        return None
    if not str(raw).isdigit() or int(raw) < 1:
        raise unprocessable("revision must be the slot's revision, an integer", "credential_body")
    return int(raw)


def _awaiting_first_value(req: Request, slot: str) -> bool:
    """Whether ``slot`` holds no value yet but is this workspace's, not removed: a first
    sign-in was given its revision or accepted to be (its row was made then, R3)."""
    found = slot_revision.current(req.conn, slot)
    return (
        found is not None
        and found.pointer is None
        and not found.deleted
        and found.workspace_id == req.workspace_id
    )


def fenced(
    req: Request,
    credentials: slot_revision.Slots,
    slot: str,
    files: Mapping[str, bytes] | None,
    *,
    held: int | None = None,
) -> int:
    """A write of ``slot`` from the API (None: its removal), the one compare-and-set on its
    revision (R3, `sortyard.secrets.revision.write`) in the request's transaction: 409 when
    another workspace holds the slot, ``held`` is not the slot's revision, or a write gives
    none for a slot that needs one; 503 when the store fails. The slot's new revision."""
    try:
        return int(
            _call(lambda: credentials.write_in(req.conn, slot, req.workspace_id, held, files))
        )
    except slot_revision.Refused as refused:
        raise store.conflict(str(refused), refused.code) from None
