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
them to null, and other names in the Secret are untouched. The fence of every write is the
slot's revision in the database (R3, `sortyard.secrets.revision`): a write is made only inside
its compare-and-set. Each merge patch carries the resourceVersion of the Secret read just before
it too, so a request that lands late, after anything else was written there, is refused rather
than restoring what it carried (`_patch`). A sign-in Job never writes a slot, nor may its account
patch any credential Secret: it stages its token in the staging Secret (`stage`, `STAGING`),
which the kernel service stores under the compare-and-set.

A merge patch is not an apply and carries no annotation, so no `last-applied-configuration`
copy of a value is ever made. Every call but `read` asks for metadata only
(`PartialObjectMetadata`), so the API never receives a credential's value, not even in the
answer to its own write.

Merge patch, not the get-and-replace the first spec of this store named: owner intent I106 put
any number of named credentials of a kind in one Secret, and a replace must carry the whole
Secret's data, which the API may not read. A merge patch writes one name's keys and leaves its
siblings' values alone without ever reading them.
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sortyard.lane.jobs import JSON_PATCH, MERGE_PATCH, METADATA_ONLY, JobsError, KubeJobs
from sortyard.secrets.slots import RETIRED, data_key, default_name, keys_of, secret_name, split
from sortyard.secrets.store import CredentialStoreError, RetiredCredential, StaleFence

if TYPE_CHECKING:
    from sortyard.secrets.revision import Fence

LABEL = "sortyard.io/credential"
STAMP = "updated-at.sortyard.io/"
# What a keeper last reported of a credential (e.g. `valid`, `expired`), as a label value; a
# write of a new value clears it.
STATUS = "status.sortyard.io/"
# The writer's revision of a credential, when it gave one (a sign-in's flow id): what a
# sign-in recorded about that write is bound to. A write without one clears it.
REVISION = "revision.sortyard.io/"
# The slot's revision in the database (R3, `sortyard.secrets.revision`) the write that put the
# value there took it to, stamped by the same patch as the value (and kept by a removal, as
# the Secret's tombstone of the slot): what a writer that reads the value to write it back (a
# keeper's refresh) holds, read with the value and never apart from it. A put or remove whose
# fence is below the one the Secret carries is refused (`StaleFence`): a late write, from
# before a removal or another write, never lands, whatever path it took to this store.
FENCE = "fence.sortyard.io/"
# A token new with every write: what a mark of the write is bound to (SY-DEC-031), so a rotation
# within the second of the write before it is a new write all the same.
GENERATION = "generation.sortyard.io/"
# The seal of a write: its generation, also written in the Secret's data, under the key
# `<name>.sortyard-seal` (`SEAL_FILE`), by the same patch, with this label saying the data holds
# it. A worker Job refers to its credential by Secret name and key, which its pod resolves only
# when it starts; it reads the seal from the same Secret after the credential and runs only when
# it is the write the launcher chose (sortyard.services.worker), so a pod never runs on a value
# written at that name since (rotated, or removed and written again by another credential).
SEALED = "sealed.sortyard.io/"
SEAL_FILE = "sortyard-seal"
# A sign-in Job's token, staged (R3): the Job may not write a slot itself, since its write
# could not be a compare-and-set on the slot's revision in the database. It stages the token in
# a Secret of its own (`STAGING`), apart from every credential Secret: the Job's account may
# patch that Secret alone and no credential Secret, so no Job (of this image or an earlier one,
# whatever its flow's state) can write a live credential. Each flow stages under its own key
# (its flow id: one JSON document holding the slot, the flow, the revision it was given at
# launch and the files), so a late stage of one flow never overwrites another's. The kernel
# service stores it (`sign_in_launcher`) only as a compare-and-set against that revision
# (`sortyard.secrets.revision.write`), then clears it. No worker mounts the staging Secret.
STAGING = "sortyard-sign-in-claude-staged"
STAGED_FILE = "sortyard-staged"  # the key an earlier release staged under, in a credential Secret
NAMESPACE_ENV = "SORTYARD_JOBS_NAMESPACE"
_FLOW_KEY = re.compile(r"[a-z][a-z0-9-]{0,62}")


@dataclass(frozen=True)
class Staged:
    """A sign-in Job's staged token (`STAGING`): the slot, the flow, the revision the Job
    was given (0 when the document is unreadable: never current), the files, and the key and
    Secret it was staged under."""

    slot: str
    flow: str
    revision: int
    files: dict[str, bytes]
    raw: str
    key: str = ""
    secret: str = STAGING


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

    def _patch(
        self, kind: str, name: str, patch: dict[str, Any], fence: Fence | None = None
    ) -> dict[str, Any] | None:
        """A conditional merge patch of credential ``name``: it carries the resourceVersion of
        the Secret as read just before it, so the API server applies it only to the Secret as
        it was when the write was decided, never later: a request that times out and lands
        after anything else was written there (a removal, a replacement, a retry of itself)
        is refused (409), whatever it would have restored. A 409 answered at once (a write of
        a sibling name in between) is tried again only while the slot's own state
        (`_slot_state`: its write and revision) is still the one first read; once it moved,
        the write is refused. None when the Secret does not exist.

        ``fence`` (every put and remove gives one): refused (`StaleFence`) when the slot's
        value there carries a later fence (`FENCE`) than this write's, checked on the very
        read the conditional patch is bound to."""
        path = f"{self._path}/{secret_name(kind)}"
        first: tuple[str | None, ...] | None = None
        for _ in range(5):
            found = self._call("GET", path, absent=404, accept=METADATA_ONLY)
            if found is None:
                return None
            meta = found.get("metadata") or {}
            labels = meta.get("labels") or {}
            carried = fence_of(name, labels)
            # Later than this write's, or a removal's at this very revision (a tombstone's
            # revision is never a value's); equal to a value's own is that write again.
            if fence is not None and (
                carried > fence.revision
                or (carried == fence.revision and _iso(labels.get(STAMP + name)) is None)
            ):
                raise StaleFence(
                    f"credential {kind}/{name} carries revision {carried}, later than this"
                    f" write's {fence.revision}: this write is refused"
                )
            state = _slot_state(name, meta.get("labels") or {})
            if first is None:
                first = state
            elif state != first:
                break
            fenced = {**patch, "metadata": {**(patch.get("metadata") or {})}}
            fenced["metadata"]["resourceVersion"] = meta.get("resourceVersion")
            answer = self._call(
                "PATCH",
                path,
                fenced,
                absent=(404, 409),
                accept=METADATA_ONLY,
                content=MERGE_PATCH,
            )
            if answer is not None:
                return answer
        raise CredentialStoreError(
            f"credential {kind}/{name}: written by another write meanwhile; this write is refused"
        )

    def put(
        self, slot: str, files: dict[str, bytes], revision: str | None = None, *, fence: Fence
    ) -> dict[str, Any]:
        """Write ``slot``'s files. Kernel- or API-side only, inside the compare-and-set on the
        slot's revision in the database (`sortyard.secrets.revision.write`), which every write
        of a slot holds while it writes, and which hands it ``fence``: stamped on the value,
        and refused when the value there carries a later one (`FENCE`)."""
        kind, name = split(slot)
        _fits(slot, fence)
        keys = keys_of(kind)
        if set(files) != set(keys):
            raise ValueError(f"credential kind {kind!r} takes exactly the keys {list(keys)}")
        data: dict[str, str | None] = {data_key(name, key): None for key in RETIRED.get(kind, ())}
        data |= {data_key(name, key): base64.b64encode(v).decode() for key, v in files.items()}
        generation = secrets.token_hex(8)
        data[data_key(name, SEAL_FILE)] = base64.b64encode(generation.encode()).decode()
        # A new value has no status yet: what a keeper said of the old one is cleared.
        labels = {
            STAMP + name: str(int(self._clock())),
            STATUS + name: None,
            REVISION + name: revision,
            GENERATION + name: generation,
            SEALED + name: generation,
            FENCE + name: str(fence.revision),
        }
        answer = self._patch(kind, name, {"metadata": {"labels": labels}, "data": data}, fence)
        if answer is None:
            raise CredentialStoreError(
                f"credential Secret {secret_name(kind)} does not exist: the chart creates it "
                "(a helm upgrade of the release puts it back)"
            )
        # Described from the write's own answer (metadata only): no second call can fail after it.
        return _described(kind, name, (answer.get("metadata") or {}).get("labels") or {})

    def stage(self, slot: str, files: dict[str, bytes], flow: str, revision: int) -> None:
        """A sign-in Job's token for ``slot``, with the flow it serves and the revision it was
        given at launch, under the flow's own key of the staging Secret (`STAGING`): one merge
        patch of one data key (the Job may not read the Secret, nor write any credential
        Secret). It is not a write of the slot: the kernel service stores it, or refuses it,
        by the slot's revision in the database."""
        kind, _ = split(slot)
        if set(files) != set(keys_of(kind)):
            raise ValueError(f"credential kind {kind!r} takes exactly the keys {keys_of(kind)}")
        if not _FLOW_KEY.fullmatch(flow):
            raise ValueError("a sign-in flow id is letters, digits and dashes")
        document = json.dumps(
            {
                "slot": slot,
                "flow": flow,
                "revision": revision,
                "files": {k: base64.b64encode(v).decode() for k, v in files.items()},
            }
        )
        patch = {"data": {flow: base64.b64encode(document.encode()).decode()}}
        path = f"{self._path}/{STAGING}"
        if (
            self._call("PATCH", path, patch, absent=404, accept=METADATA_ONLY, content=MERGE_PATCH)
            is None
        ):
            raise CredentialStoreError(f"the sign-in staging Secret {STAGING} does not exist")

    def staged(self, kind: str) -> list[Staged]:
        """The sign-in tokens of ``kind`` staged (kernel-side; it reads the data): each flow's
        in the staging Secret, and any an earlier release staged in the credential Secret."""
        out: list[Staged] = []
        found = self._call("GET", f"{self._path}/{STAGING}", absent=404) or {}
        for key, raw in sorted((found.get("data") or {}).items()):
            if not raw:
                continue
            try:
                doc = json.loads(base64.b64decode(raw))
                files = {k: base64.b64decode(v) for k, v in doc["files"].items()}
                held, flow, slot = int(doc["revision"]), str(doc["flow"]), str(doc["slot"])
                if flow != key or split(slot)[0] != kind:
                    if split(slot)[0] != kind and flow == key:
                        continue  # another kind's
                    raise ValueError(key)
            except (ValueError, KeyError, TypeError, AttributeError):
                files, held, flow, slot = {}, 0, key, f"{kind}/{key.lower()}"[:80]
            out.append(Staged(slot, flow, held, files, raw, key, STAGING))
        legacy = self._call("GET", f"{self._path}/{secret_name(kind)}", absent=404) or {}
        suffix = "." + STAGED_FILE
        for key, raw in sorted((legacy.get("data") or {}).items()):
            if key.endswith(suffix) and raw:
                # An earlier release's: never stored (its revision is no flow's here); cleared.
                name = key.removesuffix(suffix)
                out.append(Staged(f"{kind}/{name}", "", 0, {}, raw, key, secret_name(kind)))
        return out

    def unstage(self, staged: Staged) -> None:
        """Clear ``staged``, only while its Secret still holds that very document (a JSON patch
        that tests it first): a token staged since under that key is left for its own turn."""
        key = "/data/" + staged.key.replace("~", "~0").replace("/", "~1")
        ops = [{"op": "test", "path": key, "value": staged.raw}, {"op": "remove", "path": key}]
        try:
            self._client._call(
                "PATCH",
                f"{self._path}/{staged.secret}",
                ops,
                absent=(404, 422),
                accept=METADATA_ONLY,
                content=JSON_PATCH,
            )
        except JobsError as error:
            raise CredentialStoreError(str(error)) from None

    def remove(self, slot: str, *, fence: Fence) -> None:
        """Remove ``slot``'s value, inside the compare-and-set that hands it ``fence`` (as
        `put`): the Secret keeps the fence as the slot's tombstone, so a later put of any
        earlier revision is refused here too."""
        kind, name = split(slot)
        _fits(slot, fence)
        data = {data_key(name, key): None for key in (*keys_of(kind), *RETIRED.get(kind, ()))}
        data[data_key(name, SEAL_FILE)] = None
        labels: dict[str, str | None] = {STAMP + name: None, STATUS + name: None}
        labels[REVISION + name] = labels[GENERATION + name] = labels[SEALED + name] = None
        labels[FENCE + name] = str(fence.revision)
        self._patch(kind, name, {"metadata": {"labels": labels}, "data": data}, fence)

    def seal(self, slot: str, generation: str | None) -> str | None:
        """Seal the write of a credential whose generation is ``generation`` (None: a write
        from before SY-DEC-031, which has none) when it was made before writes were sealed
        (`SEALED`): its generation (a new one if it has none) in its data and its label, by one
        patch conditional on the Secret not having changed since it was read (metadata only).
        Kernel-side: the worker pool calls it before it offers the credential to a Job. The
        write's seal; None when that write is not there (removed, or written again since) or
        another write came first (the next look tries again)."""
        kind, name = split(slot)
        found = self._call(
            "GET", f"{self._path}/{secret_name(kind)}", absent=404, accept=METADATA_ONLY
        )
        meta = (found or {}).get("metadata") or {}
        labels = meta.get("labels") or {}
        if not _described(kind, name, labels)["set"]:
            return None
        if (labels.get(GENERATION + name) or None) != generation:
            return None  # another write than the one listed
        if seal := _seal_of(name, labels):
            return seal
        made = generation or secrets.token_hex(8)
        patch = {
            "metadata": {
                "resourceVersion": meta.get("resourceVersion"),
                "labels": {GENERATION + name: made, SEALED + name: made},
            },
            "data": {data_key(name, SEAL_FILE): base64.b64encode(made.encode()).decode()},
        }
        path = f"{self._path}/{secret_name(kind)}"
        try:
            done = self._call(
                "PATCH", path, patch, absent=404, accept=METADATA_ONLY, content=MERGE_PATCH
            )
        except CredentialStoreError:  # written in between (a conflict): not sealed this time
            return None
        if done is None:
            return None
        return made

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
    `revision` when its last write gave one, the write's `generation` (none before
    SY-DEC-031) and its `seal` (none before writes were sealed)."""
    updated = _iso(labels.get(STAMP + name))
    if updated is None:
        return {"set": False, "keys": [], "updated_at": None, "status": None}
    status = labels.get(STATUS + name) or None
    found = {"set": True, "keys": sorted(keys_of(kind)), "updated_at": updated, "status": status}
    if labels.get(REVISION + name):
        found["revision"] = labels[REVISION + name]
    if labels.get(GENERATION + name):
        found["generation"] = labels[GENERATION + name]
    if seal := _seal_of(name, labels):
        found["seal"] = seal
    if fenced := fence_of(name, labels):
        found["fence"] = fenced
    return found


def fence_of(name: str, labels: Mapping[str, str]) -> int:
    """The slot revision the value of credential ``name`` was written at (`FENCE`); 0 for a
    value written before writes were fenced, or none."""
    raw = labels.get(FENCE + name) or ""
    return int(raw) if raw.isascii() and raw.isdigit() else 0


def _fits(slot: str, fence: Any) -> None:
    """A store write's fence must be the write's own slot's, a revision of it."""
    revision = getattr(fence, "revision", None)
    if (
        getattr(fence, "slot", None) != slot
        or not isinstance(revision, int)
        or isinstance(revision, bool)
        or revision < 1
    ):
        raise StaleFence(f"a write of credential {slot} carries no fence of that slot: refused")


def _slot_state(name: str, labels: Mapping[str, str]) -> tuple[str | None, ...]:
    """What a conditional write (`_patch`) holds still of credential ``name``: its last write
    (stamp, generation) and the revision that write named."""
    return tuple(labels.get(p + name) for p in (STAMP, GENERATION, REVISION))


def _seal_of(name: str, labels: Mapping[str, str]) -> str | None:
    """The seal of a credential's last write (`SEALED`): its generation, when the write put it
    in the data too; None for a write made before writes were sealed."""
    generation = labels.get(GENERATION + name)
    return generation if generation and labels.get(SEALED + name) == generation else None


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
