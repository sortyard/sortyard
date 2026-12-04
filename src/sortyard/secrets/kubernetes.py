"""The default CredentialStore: one Secret per credential kind in the worker namespace.

Secret `sortyard-credential-<kind with / as ->` (e.g. `sortyard-credential-byok-anthropic`)
holds every named credential of its kind: the files of credential `<name>` under the keys
`<name>.<file>`, its last write as the label `updated-at.sortyard.io/<name>` (epoch seconds) and
what a keeper last reported of it as `status.sortyard.io/<name>`, so the names, stamps and
statuses are read from metadata without the data. A worker
mounts one credential by its keys (a projected item renames `<name>.<file>` to `<file>`).

The chart creates the four Secrets, empty, and keeps them (`helm.sh/resource-policy: keep`,
no `data` in the template, so an upgrade leaves the values written here alone); the API's Role
may get, update and patch exactly those four names, and never create or delete a Secret. So
this store only reads and merge-patches: a put sets one name's keys and stamp, a remove sets
them to null, and other names in the Secret are untouched. A merge patch is not an apply and
carries no annotation, so no `last-applied-configuration` copy of a value is ever made. Every
call but `read` asks for metadata only (`PartialObjectMetadata`), so the API never receives a
credential's value, not even in the answer to its own write.

Merge patch, not the get-and-replace the first spec of this store named: owner intent I106 put
any number of named credentials of a kind in one Secret, and a replace must carry the whole
Secret's data, which the API may not read. A merge patch writes one name's keys and leaves its
siblings' values alone without ever reading them.
"""

from __future__ import annotations

import base64
import os
import secrets
import time
from collections.abc import Callable, Mapping
from typing import Any

from sortyard.lane.jobs import MERGE_PATCH, METADATA_ONLY, JobsError, KubeJobs
from sortyard.secrets.slots import RETIRED, data_key, default_name, keys_of, secret_name, split
from sortyard.secrets.store import CredentialStoreError, RetiredCredential

LABEL = "sortyard.io/credential"
STAMP = "updated-at.sortyard.io/"
# What a keeper last reported of a credential (e.g. `valid`, `expired`), as a label value; a
# write of a new value clears it.
STATUS = "status.sortyard.io/"
# The writer's revision of a credential, when it gave one (a sign-in's flow id): what a
# sign-in recorded about that write is bound to. A write without one clears it.
REVISION = "revision.sortyard.io/"
# A token new with every write: what a mark of the write is bound to (SY-DEC-031), so a rotation
# within the second of the write before it is a new write all the same.
GENERATION = "generation.sortyard.io/"
NAMESPACE_ENV = "SORTYARD_JOBS_NAMESPACE"


class KubernetesCredentialStore:
    def __init__(
        self,
        client: KubeJobs | None = None,
        *,
        clock: Callable[[], float] = time.time,
        environ: Mapping[str, str] = os.environ,
    ) -> None:
        if client is None:
            try:
                client = KubeJobs.in_cluster(namespace_of(environ), environ=environ)
            except (KeyError, OSError, ValueError) as error:
                # Outside a pod, or without its service account: a configuration error, which
                # the API answers 503, never an unhandled exception.
                raise CredentialStoreError(
                    "the kubernetes credential store needs a pod's service account "
                    f"(in-cluster configuration missing: {type(error).__name__})"
                ) from None
        self._client = client
        self._clock = clock
        self._path = f"{self._client._core}/secrets"

    def _call(self, *args: Any, **kwargs: Any) -> dict[str, Any] | None:
        try:
            return self._client._call(*args, **kwargs)
        except JobsError as error:
            raise CredentialStoreError(str(error)) from None

    def _patch(self, kind: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        path = f"{self._path}/{secret_name(kind)}"
        return self._call(
            "PATCH", path, patch, absent=404, accept=METADATA_ONLY, content=MERGE_PATCH
        )

    def put(
        self, slot: str, files: dict[str, bytes], revision: str | None = None
    ) -> dict[str, Any]:
        kind, name = split(slot)
        keys = keys_of(kind)
        if set(files) != set(keys):
            raise ValueError(f"credential kind {kind!r} takes exactly the keys {list(keys)}")
        data: dict[str, str | None] = {data_key(name, key): None for key in RETIRED.get(kind, ())}
        data |= {data_key(name, key): base64.b64encode(v).decode() for key, v in files.items()}
        # A new value has no status yet: what a keeper said of the old one is cleared.
        labels = {
            STAMP + name: str(int(self._clock())),
            STATUS + name: None,
            REVISION + name: revision,
            GENERATION + name: secrets.token_hex(8),
        }
        answer = self._patch(kind, {"metadata": {"labels": labels}, "data": data})
        if answer is None:
            raise CredentialStoreError(
                f"credential Secret {secret_name(kind)} does not exist: the chart creates it "
                "(a helm upgrade of the release puts it back)"
            )
        # Described from the write's own answer (metadata only): no second call can fail after it.
        return _described(kind, name, (answer.get("metadata") or {}).get("labels") or {})

    def remove(self, slot: str) -> None:
        kind, name = split(slot)
        data = {data_key(name, key): None for key in (*keys_of(kind), *RETIRED.get(kind, ()))}
        labels = {STAMP + name: None, STATUS + name: None, REVISION + name: None}
        labels[GENERATION + name] = None
        self._patch(kind, {"metadata": {"labels": labels}, "data": data})

    def list(self, kind: str) -> list[dict[str, Any]]:
        found = self._call(
            "GET", f"{self._path}/{secret_name(kind)}", absent=404, accept=METADATA_ONLY
        )
        labels = ((found or {}).get("metadata") or {}).get("labels") or {}
        names = sorted(label.removeprefix(STAMP) for label in labels if label.startswith(STAMP))
        described = [{"name": name, **_described(kind, name, labels)} for name in names]
        return [entry for entry in described if entry["set"]]

    def describe(self, slot: str) -> dict[str, Any]:
        kind, name = split(slot)
        found = self._call(
            "GET", f"{self._path}/{secret_name(kind)}", absent=404, accept=METADATA_ONLY
        )
        return _described(kind, name, ((found or {}).get("metadata") or {}).get("labels") or {})

    def read(self, slot: str) -> dict[str, bytes]:
        kind, name = (slot, "") if slot in _kinds() else split(slot)
        found = self._call("GET", f"{self._path}/{secret_name(kind)}", absent=404) or {}
        if not name:
            labels = (found.get("metadata") or {}).get("labels") or {}
            names = [k.removeprefix(STAMP) for k, v in labels.items() if k.startswith(STAMP)]
            name = default_name(n for n in names if _iso(labels[STAMP + n]) is not None) or ""
        data = found.get("data") or {}
        wanted = {key: data.get(data_key(name, key)) for key in keys_of(kind)}
        if (
            name
            and None in wanted.values()
            and any(data_key(name, k) in data for k in RETIRED.get(kind, ()))  # even empty
        ):
            raise RetiredCredential(
                f"credential {kind}/{name} holds only a file of an earlier format "
                f"({', '.join(RETIRED[kind])}): sign in again or set it anew"
            )
        if not name or None in wanted.values():
            raise CredentialStoreError(f"credential {kind}/{name or '<default>'} is not set")
        return {key: base64.b64decode(value) for key, value in wanted.items() if value is not None}


def namespace_of(environ: Mapping[str, str]) -> str | None:
    """The worker namespace: SORTYARD_JOBS_NAMESPACE, the variable the kernel's jobs port reads
    too (the chart sets it on the API and the kernel alike), else the pod's own namespace."""
    return environ.get(NAMESPACE_ENV) or None


def _described(kind: str, name: str, labels: Mapping[str, str]) -> dict[str, Any]:
    """One credential as its Secret's labels tell it: set, keys, updated_at and status,
    `revision` when its last write gave one, and the write's `generation` (none before
    SY-DEC-031)."""
    updated = _iso(labels.get(STAMP + name))
    if updated is None:
        return {"set": False, "keys": [], "updated_at": None, "status": None}
    status = labels.get(STATUS + name) or None
    found = {"set": True, "keys": sorted(keys_of(kind)), "updated_at": updated, "status": status}
    if labels.get(REVISION + name):
        found["revision"] = labels[REVISION + name]
    if labels.get(GENERATION + name):
        found["generation"] = labels[GENERATION + name]
    return found


def _kinds() -> tuple[str, ...]:
    from sortyard.secrets.slots import KINDS

    return tuple(KINDS)


def _iso(stamp: str | None) -> str | None:
    if not stamp or not stamp.isascii() or not stamp.isdigit():
        return None
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(stamp)))
    except (OverflowError, OSError, ValueError):
        return None
