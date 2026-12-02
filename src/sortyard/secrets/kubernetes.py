"""The default CredentialStore: one Secret per slot in the worker namespace.

Secret `sortyard-credential-<slot with / as ->`, labelled `sortyard.io/credential`, with its
last write as the label `sortyard.io/updated-at` (epoch seconds: a label can be read as
metadata without the data). The chart pre-creates the four Secrets empty so the API's Role
needs no create on Secrets (a create cannot be limited by name, and a Secret of any type could
mint a ServiceAccount token); `remove` therefore blanks a Secret instead of deleting it, and
a Secret with no data is "not set". Writes are a replace, or a create when the Secret is
absent: never an
apply or a patch, and no annotation, so no `last-applied-configuration` copy of a value is
ever made. `describe` reads metadata only and never receives the data.
"""

from __future__ import annotations

import base64
import os
import pathlib
import ssl
import time
import urllib.parse
from collections.abc import Callable, Mapping
from typing import Any

from sortyard.lane.jobs import METADATA_ONLY, JobsError, KubeJobs
from sortyard.secrets.slots import keys_of, secret_name
from sortyard.secrets.store import CredentialStoreError

LABEL = "sortyard.io/credential"
UPDATED = "sortyard.io/updated-at"


class KubernetesCredentialStore:
    def __init__(
        self,
        client: KubeJobs | None = None,
        *,
        clock: Callable[[], float] = time.time,
        environ: Mapping[str, str] = os.environ,
    ) -> None:
        # The worker namespace (kernel.jobs): SORTYARD_WORKER_NAMESPACE or the kernel's
        # SORTYARD_JOBS_NAMESPACE, else the pod's own.
        self._client = client or _connect(environ)
        self._clock = clock
        self._path = f"{self._client._core}/secrets"

    def _call(self, *args: Any, **kwargs: Any) -> dict[str, Any] | None:
        try:
            return self._client._call(*args, **kwargs)
        except JobsError as error:
            raise CredentialStoreError(str(error)) from None

    def put(self, slot: str, files: dict[str, bytes]) -> None:
        keys = keys_of(slot)
        if set(files) != set(keys):
            raise ValueError(f"slot {slot!r} takes exactly the keys {list(keys)}")
        name = secret_name(slot)
        body = {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "Opaque",
            "metadata": {
                "name": name,
                "labels": {LABEL: "true", UPDATED: str(int(self._clock()))},
            },
            "data": {key: base64.b64encode(value).decode() for key, value in files.items()},
        }
        path = f"{self._path}/{name}"
        if self._call("PUT", path, body, absent=404) is not None:
            return
        # Absent: create. A concurrent put may have created it first (409): replace then.
        if self._call("POST", self._path, body, absent=409) is not None:
            return
        if self._call("PUT", path, body, absent=404) is None:
            raise CredentialStoreError(f"credential Secret {name} vanished during put")

    def remove(self, slot: str) -> None:
        name = secret_name(slot)
        body = {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "Opaque",
            "metadata": {"name": name, "labels": {LABEL: "true"}},
        }
        self._call("PUT", f"{self._path}/{name}", body, absent=404)

    def describe(self, slot: str) -> dict[str, Any]:
        found = self._call(
            "GET", f"{self._path}/{secret_name(slot)}", absent=404, accept=METADATA_ONLY
        )
        # Metadata only: the keys cannot be listed, so a Secret is set when it carries the
        # write stamp (put always labels it; a blanked or empty one has none).
        stamp = ((found or {}).get("metadata", {}).get("labels") or {}).get(UPDATED)
        updated = _iso(stamp)
        if updated is None:
            return {"set": False, "keys": [], "updated_at": None}
        return {"set": True, "keys": sorted(keys_of(slot)), "updated_at": updated}

    def read(self, slot: str) -> dict[str, bytes]:
        found = self._call("GET", f"{self._path}/{secret_name(slot)}", absent=404)
        data = (found or {}).get("data") or {}
        if not data:
            raise CredentialStoreError(f"credential slot {slot!r} is not set")
        return {key: base64.b64decode(value) for key, value in data.items()}


def _connect(environ: Mapping[str, str]) -> KubeJobs:
    """The worker cluster's client: SORTYARD_KUBE_URL (with a token file, and a CA file for
    https) when the workers run in another cluster, else the pod's own service account."""
    namespace = environ.get("SORTYARD_WORKER_NAMESPACE") or environ.get("SORTYARD_JOBS_NAMESPACE")
    url = environ.get("SORTYARD_KUBE_URL")
    if not url:
        return KubeJobs.in_cluster(namespace, environ=environ)
    token_file = environ.get("SORTYARD_KUBE_TOKEN_FILE")
    if not token_file or not namespace:
        raise CredentialStoreError(
            "SORTYARD_KUBE_URL needs SORTYARD_KUBE_TOKEN_FILE and a namespace "
            "(SORTYARD_WORKER_NAMESPACE)"
        )
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" and not (
        parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1")
    ):
        raise CredentialStoreError(
            "SORTYARD_KUBE_URL must be https: the bearer token and the credential "
            "would cross the network in clear (plain http is only for loopback)"
        )
    ca_file = environ.get("SORTYARD_KUBE_CA_FILE")
    return KubeJobs(
        url,
        namespace,
        token=lambda: pathlib.Path(token_file).read_text().strip(),
        context=ssl.create_default_context(cafile=ca_file) if ca_file else None,
    )


def _iso(stamp: str | None) -> str | None:
    if not stamp or not stamp.isascii() or not stamp.isdigit():
        return None
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(stamp)))
    except (OverflowError, OSError, ValueError):
        return None
