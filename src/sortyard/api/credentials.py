"""The workspace's model credentials, write-only (owner intents I96, I98, I106).

Each kind (`byos/claude`, `byos/codex`, `byok/anthropic`, `byok/openai`) holds any number of
named credentials. `listCredentials` answers, for every kind, each credential's name, whether it
is set, its keys, when and by whom it was last written, and its status (null until a keeper
reports one): never a value. `setCredential` adds a name (201) or rotates one (200);
`removeCredential` removes one name (204). The writes are admin's alone, as `createSecret` is.

A value goes from the request body straight to the CredentialStore (`sortyard.secrets`): no
database row, audit entry, event, log line, problem body or response holds it. The audit entry
names the slot, its keys and the actor. The API never calls the store's `read`.
"""

from __future__ import annotations

import functools
from collections.abc import Callable
from typing import Any

from sortyard.api import store
from sortyard.api.handlers import Reply, Request, closed, handles, object_body, workspace_wide
from sortyard.api.store import ApiError, Doc, unprocessable
from sortyard.secrets import CredentialStore, CredentialStoreError
from sortyard.secrets.slots import KINDS, keys_of, split

#: The largest setCredential body the service reads (a subscription login is a few KiB).
MAX_BODY = 64 * 1024
AUDIT_KIND = "credential"

Credentials = Callable[[], CredentialStore]


def _store(req: Request) -> CredentialStore:
    if req.credentials is None:
        raise _unavailable("this service runs without a credential store")
    try:
        return req.credentials()
    except CredentialStoreError:
        raise _unavailable("the credential store could not be opened") from None


def _unavailable(detail: str) -> ApiError:
    return ApiError(503, "Service Unavailable", detail, "credential_store")


def _call(what: Callable[[], Any]) -> Any:
    """A store call; its failure is a 503 naming no value (the store's errors never hold one)."""
    try:
        return what()
    except CredentialStoreError as error:
        raise _unavailable(f"the credential store failed: {error}") from None


def _slot(req: Request) -> str:
    slot = "/".join(req.params[k] for k in ("source", "provider", "name"))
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
        " ORDER BY doc -> 'object' ->> 'id', recorded_at DESC, doc ->> 'ts' DESC",
        (req.workspace_id, AUDIT_KIND),
    ).fetchall()
    return {row[0]: row[1] for row in rows}


def _entry(kind: str, found: Doc, writers: dict[str, Doc]) -> Doc:
    name = found["name"]
    return {
        "kind": kind,
        "name": name,
        "set": bool(found["set"]),
        "keys": list(found["keys"]),
        "updated_at": found["updated_at"],
        "updated_by": writers.get(f"{kind}/{name}"),
        "status": None,
    }


@handles("listCredentials")
def list_credentials(req: Request) -> Reply:
    credentials = _store(req)
    writers = _writers(req)
    kinds = []
    for kind in KINDS:
        listed = _call(functools.partial(credentials.list, kind))
        entries = [_entry(kind, found, writers) for found in listed if found.get("set")]
        kinds.append({"kind": kind, "keys": list(keys_of(kind)), "credentials": entries})
    return Reply(200, {"kinds": kinds})


@handles("setCredential")
def set_credential(req: Request) -> Reply:
    workspace_wide(req.principal, "the workspace's credentials")
    slot = _slot(req)
    kind, name = split(slot)
    body = object_body(req)
    closed(body, {"files"}, ("files",))
    files = body["files"]
    keys = keys_of(kind)
    # The problem never echoes what was sent: a misplaced value would land in it.
    if not isinstance(files, dict) or set(files) != set(keys):
        raise unprocessable(f"files must carry exactly the keys {list(keys)}", "credential_keys")
    if not all(isinstance(value, str) and value for value in files.values()):
        raise unprocessable("each file must be a non-empty string", "credential_keys")
    credentials = _store(req)
    existed = bool(_call(lambda: credentials.describe(slot))["set"])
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
    _call(lambda: credentials.put(slot, {k: v.encode() for k, v in files.items()}))
    found = {"name": name, **_call(lambda: credentials.describe(slot))}
    return Reply(200 if existed else 201, _entry(kind, found, {slot: req.actor}))


@handles("removeCredential")
def remove_credential(req: Request) -> Reply:
    workspace_wide(req.principal, "the workspace's credentials")
    slot = _slot(req)
    kind, _ = split(slot)
    credentials = _store(req)
    if not _call(lambda: credentials.describe(slot))["set"]:
        raise store.not_found("credential", slot)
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
    _call(lambda: credentials.remove(slot))
    return Reply(204)
