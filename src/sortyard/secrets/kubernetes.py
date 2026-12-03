"""The default CredentialStore: one Secret per credential kind in the worker namespace.

Secret `sortyard-credential-<kind with / as ->` (e.g. `sortyard-credential-byok-anthropic`)
holds every named credential of its kind: the files of credential `<name>` under the keys
`<name>.<file>`, and its last write as the label `updated-at.sortyard.io/<name>` (epoch
seconds), so the names and their stamps are read from metadata without the data. A worker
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
import re
import time
from collections.abc import Callable, Mapping
from typing import Any

from sortyard.lane.jobs import MERGE_PATCH, METADATA_ONLY, JobsError, KubeJobs
from sortyard.secrets.slots import data_key, default_name, keys_of, secret_name, split
from sortyard.secrets.store import CredentialStoreError

LABEL = "sortyard.io/credential"
STAMP = "updated-at.sortyard.io/"
# The writer's revision of a credential, when it gave one (a sign-in's flow id): what a status
# recorded about that write is bound to. A write without one clears it.
REVISION = "revision.sortyard.io/"
NAMESPACE_ENV = "SORTYARD_JOBS_NAMESPACE"


class KubernetesCredentialStore:
    def __init__(
        self,
        client: KubeJobs | None = None,
        *,
        clock: Callable[[], float] = time.time,
        environ: Mapping[str, str] = os.environ,
    ) -> None:
        self._client = client or KubeJobs.in_cluster(namespace_of(environ), environ=environ)
        #: The cluster client, for the sign-in channel beside the credential Secrets.
        self.client = self._client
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

    def put(self, slot: str, files: dict[str, bytes], revision: str | None = None) -> None:
        kind, name = split(slot)
        keys = keys_of(kind)
        if set(files) != set(keys):
            raise ValueError(f"credential kind {kind!r} takes exactly the keys {list(keys)}")
        if revision is not None and not _LABEL_VALUE.fullmatch(revision):
            raise ValueError("a revision is 1-63 letters, digits, dashes, dots or underscores")
        data = {data_key(name, key): base64.b64encode(v).decode() for key, v in files.items()}
        stamp = {STAMP + name: str(int(self._clock())), REVISION + name: revision}
        if self._patch(kind, {"metadata": {"labels": stamp}, "data": data}) is None:
            raise CredentialStoreError(
                f"credential Secret {secret_name(kind)} does not exist: the chart creates it "
                "(a helm upgrade of the release puts it back)"
            )

    def remove(self, slot: str) -> None:
        kind, name = split(slot)
        data = {data_key(name, key): None for key in keys_of(kind)}
        labels = {STAMP + name: None, REVISION + name: None}
        self._patch(kind, {"metadata": {"labels": labels}, "data": data})

    def list(self, kind: str) -> list[dict[str, Any]]:
        found = self._call(
            "GET", f"{self._path}/{secret_name(kind)}", absent=404, accept=METADATA_ONLY
        )
        labels = ((found or {}).get("metadata") or {}).get("labels") or {}
        listed = []
        for label, stamp in sorted(labels.items()):
            name = label.removeprefix(STAMP)
            updated = _iso(stamp) if label.startswith(STAMP) else None
            if updated is not None:
                keys = sorted(keys_of(kind))
                found = {"name": name, "set": True, "keys": keys, "updated_at": updated}
                if labels.get(REVISION + name):
                    found["revision"] = labels[REVISION + name]
                listed.append(found)
        return listed

    def describe(self, slot: str) -> dict[str, Any]:
        kind, name = split(slot)
        for found in self.list(kind):
            if found["name"] == name:
                return {
                    key: found[key]
                    for key in ("set", "keys", "updated_at", "revision")
                    if key in found
                }
        return {"set": False, "keys": [], "updated_at": None}

    def read(self, slot: str) -> dict[str, bytes]:
        kind, name = (slot, "") if slot in _kinds() else split(slot)
        found = self._call("GET", f"{self._path}/{secret_name(kind)}", absent=404) or {}
        if not name:
            labels = (found.get("metadata") or {}).get("labels") or {}
            names = [k.removeprefix(STAMP) for k, v in labels.items() if k.startswith(STAMP)]
            name = default_name(n for n in names if _iso(labels[STAMP + n]) is not None) or ""
        data = found.get("data") or {}
        wanted = {key: data.get(data_key(name, key)) for key in keys_of(kind)}
        if not name or None in wanted.values():
            raise CredentialStoreError(f"credential {kind}/{name or '<default>'} is not set")
        return {key: base64.b64decode(value) for key, value in wanted.items() if value is not None}


_LABEL_VALUE = re.compile(r"[A-Za-z0-9]([A-Za-z0-9._-]{0,61}[A-Za-z0-9])?")


def namespace_of(environ: Mapping[str, str]) -> str | None:
    """The worker namespace: SORTYARD_JOBS_NAMESPACE, the variable the kernel's jobs port reads
    too (the chart sets it on the API and the kernel alike), else the pod's own namespace."""
    return environ.get(NAMESPACE_ENV) or None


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
