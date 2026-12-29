"""The default CredentialStore: each value a Secret of its own in the credentials namespace.

R3 (runner doctrine): every value a write brings is written to a new Secret, which is never
modified (`immutable: true`), in the namespace SORTYARD_CREDENTIALS_NAMESPACE (the chart's
`sortyard-credentials`); the compare-and-set in the database then moves the slot's pointer to
it (`sortyard.secrets.revision.write`), so a value and its revision take effect in one database
transaction, or not at all. Each carries the label `sortyard.io/credential` (R1 recognises a
credential Secret by it, never by its name) and the slot's kind and name as labels. The API and
the kernel may create, get and delete Secrets in that namespace alone; nothing patches one.

A Job's pod cannot reference a Secret of another namespace, so a Job is never given a value by
reference to it: the launcher copies the value it chose into the Job's own immutable Secret in
the worker namespace (`sortyard.lane.jobs.KubeJobs.launch`).

The earlier release kept every named credential of a kind in one Secret of the worker
namespace (`sortyard-credential-<kind>`, merge-patched in place). Those are only read now, by
the kernel, to carry each value over once (`legacy`, `revision.adopt`).

A sign-in Job never writes a slot: it stages its token in the staging Secret (`stage`,
`STAGING`), which the kernel service stores as a compare-and-set like any write.
"""

from __future__ import annotations

import base64
import json
import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sortyard.lane.jobs import (
    CREDENTIAL_LABEL,
    JSON_PATCH,
    MERGE_PATCH,
    METADATA_ONLY,
    JobsError,
    KubeJobs,
)
from sortyard.secrets.slots import data_key, keys_of, secret_name, split
from sortyard.secrets.store import CredentialStoreError

# Every credential Secret carries it (R1 recognises one by it): a value of the store, and a
# Job's own copy of the value it runs on.
LABEL = CREDENTIAL_LABEL
# The slot a value was written for, as two labels (a label value holds no `/`).
KIND_LABEL, NAME_LABEL = "sortyard.io/credential-kind", "sortyard.io/credential-name"
# The namespace the values are kept in (the chart's `sortyard-credentials`).
CREDENTIALS_NAMESPACE_ENV, CREDENTIALS_NAMESPACE = (
    "SORTYARD_CREDENTIALS_NAMESPACE",
    "sortyard-credentials",
)
# Labels of the earlier release's shared Secrets (read by `legacy` only).
STAMP = "updated-at.sortyard.io/"
# ... and the sign-in flow that wrote each value there, when a sign-in did.
WRITER = "revision.sortyard.io/"
# What a keeper last reported of a value (e.g. `valid`, `expired`): a label it sets on the
# value's own Secret (a label is not the value, so an immutable Secret takes it). A new value is
# a new Secret, so a write clears it.
STATUS_LABEL = "sortyard.io/credential-status"
# A sign-in Job's token, staged (R3): the Job may not write a slot itself, since its write
# could not be a compare-and-set on the slot's revision in the database. It stages the token in
# a Secret of its own (`STAGING`), apart from every credential Secret: the Job's account may
# patch that Secret alone. Each flow stages under its own key (its flow id: one JSON document
# holding the slot, the flow, the revision it was given at launch and the files), so a late
# stage of one flow never overwrites another's. The kernel service stores it
# (`sign_in_launcher`) only as a compare-and-set against that revision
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
        values: KubeJobs | None = None,
        environ: Mapping[str, str] = os.environ,
        clock: Any = None,  # unused; kept for callers of the earlier signature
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
        self._values = values or client.in_namespace(credentials_namespace(environ))
        self._path = f"{self._client._core}/secrets"
        self._values_path = f"{self._values._core}/secrets"

    def _call(self, client: KubeJobs, *args: Any, **kwargs: Any) -> dict[str, Any] | None:
        try:
            return client._call(*args, **kwargs)
        except JobsError as error:
            raise CredentialStoreError(str(error)) from None

    def create(self, ref: str, slot: str, files: Mapping[str, bytes]) -> None:
        kind, name = split(slot)
        if set(files) != set(keys_of(kind)):
            raise ValueError(f"credential kind {kind!r} takes exactly the keys {keys_of(kind)}")
        labels = {LABEL: "true", KIND_LABEL: kind.replace("/", "-"), NAME_LABEL: name}
        secret = {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "Opaque",
            "immutable": True,
            "metadata": {"name": ref, "labels": labels},
            "data": {k: base64.b64encode(v).decode() for k, v in files.items()},
        }
        # Asked for metadata only: the answer never carries the value back.
        self._call(
            self._values, "POST", self._values_path, secret, absent=409, accept=METADATA_ONLY
        )

    def discard(self, ref: str) -> None:
        self._call(
            self._values,
            "DELETE",
            f"{self._values_path}/{ref}",
            {"propagationPolicy": "Background"},
            absent=404,
        )

    def fetch(self, ref: str) -> dict[str, bytes]:
        found = self._call(self._values, "GET", f"{self._values_path}/{ref}", absent=404)
        if found is None:
            raise CredentialStoreError(f"credential value {ref} is not there")
        labels = (found.get("metadata") or {}).get("labels") or {}
        if labels.get(LABEL) != "true":
            raise CredentialStoreError(f"{ref} is not a credential value")
        kind = str(labels.get(KIND_LABEL, "")).replace("-", "/", 1)
        data = found.get("data") or {}
        keys = keys_of(kind) if kind in _kinds() else tuple(data)
        if any(k not in data for k in keys):
            raise CredentialStoreError(f"credential value {ref} does not hold its kind's files")
        return {k: base64.b64decode(data[k]) for k in keys}

    def held(self, ref: str) -> dict[str, bytes]:
        """All the value object ``ref`` holds, whatever its kind's files are now (kernel-side:
        what is masked in a reviewer's words, SY-DEC-049); nothing when it is gone."""
        found = self._call(self._values, "GET", f"{self._values_path}/{ref}", absent=404)
        return {k: base64.b64decode(v) for k, v in ((found or {}).get("data") or {}).items()}

    def status(self, ref: str) -> str | None:
        """What a keeper last reported of the value object ``ref`` (its `STATUS_LABEL`), read
        as metadata only (never the value); None when none is reported or it is gone."""
        found = self._call(
            self._values, "GET", f"{self._values_path}/{ref}", absent=404, accept=METADATA_ONLY
        )
        labels = ((found or {}).get("metadata") or {}).get("labels") or {}
        return str(labels[STATUS_LABEL]) if labels.get(STATUS_LABEL) else None

    def legacy_names(self, kind: str) -> list[str]:
        """The names the earlier release's shared Secret of ``kind`` holds a credential under
        (its stamps), read as metadata only: what `revision.adopt` decides whether it must read
        the values at all by."""
        found = (
            self._call(
                self._client,
                "GET",
                f"{self._path}/{secret_name(kind)}",
                absent=404,
                accept=METADATA_ONLY,
            )
            or {}
        )
        labels = (found.get("metadata") or {}).get("labels") or {}
        return sorted(
            label.removeprefix(STAMP)
            for label, stamp in labels.items()
            if label.startswith(STAMP) and _iso(stamp) is not None
        )

    def legacy_writers(self, kind: str) -> dict[str, str]:
        """The sign-in flow the earlier release recorded as the writer of each value in its
        shared Secret of ``kind`` (its `revision.sortyard.io/<name>` labels), read as metadata
        only."""
        found = (
            self._call(
                self._client,
                "GET",
                f"{self._path}/{secret_name(kind)}",
                absent=404,
                accept=METADATA_ONLY,
            )
            or {}
        )
        labels = (found.get("metadata") or {}).get("labels") or {}
        return {
            label.removeprefix(WRITER): str(value)
            for label, value in labels.items()
            if label.startswith(WRITER) and value
        }

    def legacy(self, kind: str) -> dict[str, dict[str, bytes] | None]:
        """What the earlier release's shared Secret of ``kind`` holds (kernel-side, once per
        slot, to carry it over): each named credential's files, or None when it holds only an
        earlier format's (`RETIRED`) or an incomplete set. Empty when the Secret is gone."""
        found = (
            self._call(self._client, "GET", f"{self._path}/{secret_name(kind)}", absent=404) or {}
        )
        labels = (found.get("metadata") or {}).get("labels") or {}
        data = found.get("data") or {}
        out: dict[str, dict[str, bytes] | None] = {}
        for label, stamp in labels.items():
            if not label.startswith(STAMP) or _iso(stamp) is None:
                continue
            name = label.removeprefix(STAMP)
            wanted = {k: data.get(data_key(name, k)) for k in keys_of(kind)}
            if None in wanted.values():
                out[name] = None  # an earlier format's (`RETIRED`) or incomplete: sign in again
            else:
                out[name] = {k: base64.b64decode(str(v)) for k, v in wanted.items()}
        return out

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
            self._call(
                self._client,
                "PATCH",
                path,
                patch,
                absent=404,
                accept=METADATA_ONLY,
                content=MERGE_PATCH,
            )
            is None
        ):
            raise CredentialStoreError(f"the sign-in staging Secret {STAGING} does not exist")

    def staged(self, kind: str) -> list[Staged]:
        """The sign-in tokens of ``kind`` staged (kernel-side; it reads the data): each flow's
        in the staging Secret, and any an earlier release staged in the credential Secret."""
        out: list[Staged] = []
        found = self._call(self._client, "GET", f"{self._path}/{STAGING}", absent=404) or {}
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
        legacy = (
            self._call(self._client, "GET", f"{self._path}/{secret_name(kind)}", absent=404) or {}
        )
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


def namespace_of(environ: Mapping[str, str]) -> str | None:
    """The worker namespace: SORTYARD_JOBS_NAMESPACE, the variable the kernel's jobs port reads
    too (the chart sets it on the API and the kernel alike), else the pod's own namespace."""
    return environ.get(NAMESPACE_ENV) or None


def credentials_namespace(environ: Mapping[str, str]) -> str:
    """The namespace credential values are kept in: SORTYARD_CREDENTIALS_NAMESPACE, else the
    chart's `sortyard-credentials`."""
    return environ.get(CREDENTIALS_NAMESPACE_ENV) or CREDENTIALS_NAMESPACE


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
