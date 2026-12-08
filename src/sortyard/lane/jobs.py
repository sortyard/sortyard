"""The jobs port: one worker Job per dispatch, on Kubernetes (HARNESS-V3 section 3.3).

A lane's work runs in Jobs. This module is the one place that knows how: `Jobs` is the port the
worker launcher (`sortyard.lane.worker`) stands on, and `KubeJobs` is its client over the
Kubernetes HTTP API, on the standard library alone. The port does this:

- **launch** a Job with what it needs to start: its brief (a ConfigMap) and its per-job secret
  (a Secret holding a token the caller mints only when the secret is not there yet, stamped
  with when it was minted). Both carry the Job's name, its labels and an ownerReference to it,
  so the cluster removes them with the Job. A launch for a name that already has a Job creates
  no second Job (the API server refuses the name); it only puts back a brief or a secret a
  died launch left out, and touches nothing once the Job has ended.
- read a Job's **status**: its phase and the termination message of its result container,
  which is how a worker reports (no log scraping, no side channel).
- **delete** the per-job secret alone, a Job with everything it created, or every earlier
  dispatch's Job of an item (found by label).
- read when a Secret's token was minted, from its metadata only (never its data), and
  **refresh** the token of a per-job secret that exists (the token it replaces is kept beside
  it, so that it can still be revoked).
- **retire** a per-job secret: every token it holds is revoked (by the caller's `revoke`, at
  GitHub) before the Secret is deleted, so a pod that still mounts it holds no live token. This
  reads the Secret's data: the one read of a Secret's data here, of a Secret this port wrote.

Nothing here keeps state: every answer is read from the cluster, so a Job launched by one
process is observed by the next. An error (`JobsError`) names the request and the status the
server gave, and never a request or response body, so no secret value can reach a log.
"""

from __future__ import annotations

import base64
import json
import os
import pathlib
import ssl
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

RUNNING, SUCCEEDED, FAILED = "running", "succeeded", "failed"
# Labels: a Job's pods carry its name; a Job and what it created carry the item and dispatch.
JOB_LABEL, ITEM_LABEL, DISPATCH_LABEL = (
    "sortyard.dev/job",
    "sortyard.dev/item",
    "sortyard.dev/dispatch",
)
# The annotation of a per-job secret that says when its token was minted.
MINTED = "sortyard.dev/token-minted-at"
# The container whose termination message is the Job's result.
RESULT_CONTAINER = "push"
# The keys of the brief ConfigMap and the per-job Secret.
BRIEF_KEY, TOKEN_KEY = "brief.json", "token"
# The per-job Secret's key holding the tokens a refresh replaced, one per line, newest first:
# a pod may still hold one until the kubelet syncs its volume, so each is revoked with the
# current one. Only the last few are kept; an installation token lives an hour.
SUPERSEDED_KEY, SUPERSEDED_KEPT = "superseded", 4
# How often a write that a concurrent one conflicted with (409) is read again and retried.
ATTEMPTS = 5
# Asks the API server for an object's metadata and nothing else.
METADATA_ONLY = "application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1"
MERGE_PATCH = "application/merge-patch+json"
IN_CLUSTER = pathlib.Path("/var/run/secrets/kubernetes.io/serviceaccount")


class JobsError(Exception):
    """A request to the cluster failed. The message never holds a request or response body;
    `status` is the HTTP status the cluster answered, when it answered one."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class JobStatus:
    """A Job's phase (`RUNNING`, `SUCCEEDED`, `FAILED`) and its result container's message."""

    phase: str
    message: str = ""


class Jobs(Protocol):
    def launch(
        self, job: Mapping[str, Any], *, brief: Any, token: Callable[[], str], stamp: str
    ) -> bool:
        """Create the Job (a batch/v1 manifest), its brief and its per-job secret, the secret
        stamped with `stamp` as its token's mint time.

        True when this call created the Job, false when it was already there. A `brief` that is a
        function (Job -> str) is given the Job the cluster holds, so a call that lost the race
        to create it publishes the brief of the Job that won.
        """

    def get(self, name: str) -> Mapping[str, Any] | None:
        """The Job's manifest as the cluster holds it, or nothing when no Job has the name."""

    def status(self, name: str) -> JobStatus | None:
        """The Job's status, or nothing when no Job has the name."""

    def delete_secret(self, name: str) -> None:
        """Delete the per-job secret of the Job; one that is gone already is not an error, and
        a Secret of the name the Job does not own is not deleted."""

    def delete(self, name: str) -> None:
        """Delete the Job with its pods, brief and per-job secret."""

    def delete_earlier(
        self, item: str, dispatch: int, revoke: Callable[[str], None] | None = None
    ) -> None:
        """Delete every Job labelled with the item whose dispatch is below `dispatch`; with
        `revoke`, each one's per-job secret is retired first (`retire_secret`)."""

    def secret_minted(self, name: str) -> str | None:
        """The mint stamp of the Secret (empty when it has none), from its metadata only; or
        nothing when no Secret has the name."""

    def refresh_secret(self, name: str, token: str, stamp: str) -> bool:
        """Replace the token of the per-job secret, if the secret exists, keeping the token it
        replaces among its superseded ones; whether it was written."""

    def retire_secret(self, name: str, revoke: Callable[[str], None]) -> None:
        """Revoke every token the Job's own per-job secret holds, then delete it; nothing when
        no Secret of the name is the Job's. A failed revocation fails the call and leaves the
        Secret, so its tokens are revoked when it is called again."""

    def later(self, item: str, dispatch: int) -> bool:
        """Whether a Job labelled with the item has a dispatch above `dispatch`."""


def _phase(job: Mapping[str, Any]) -> str:
    for condition in (job.get("status") or {}).get("conditions") or ():
        if condition.get("status") == "True" and condition.get("type") in ("Complete", "Failed"):
            return SUCCEEDED if condition["type"] == "Complete" else FAILED
    return RUNNING


class KubeJobs:
    """`Jobs` over the Kubernetes HTTP API of one namespace.

    `token` gives the bearer token for each request (a service-account token is rotated on
    disk, so it is read again every time); `context` is the TLS context for an https server.
    """

    def __init__(
        self,
        base_url: str,
        namespace: str,
        *,
        token: Callable[[], str],
        context: ssl.SSLContext | None = None,
        timeout: float = 15.0,
    ) -> None:
        self.base_url, self.namespace = base_url.rstrip("/"), namespace
        self.token, self.context, self._timeout = token, context, timeout
        self._core = f"/api/v1/namespaces/{namespace}"
        self._batch = f"/apis/batch/v1/namespaces/{namespace}"

    @classmethod
    def in_cluster(
        cls,
        namespace: str | None = None,
        *,
        root: pathlib.Path = IN_CLUSTER,
        environ: Mapping[str, str] = os.environ,
    ) -> KubeJobs:
        """The client a pod gets from its service account (the files under `root`)."""
        host, port = environ["KUBERNETES_SERVICE_HOST"], environ["KUBERNETES_SERVICE_PORT"]
        host = f"[{host}]" if ":" in host else host
        return cls(
            f"https://{host}:{port}",
            namespace or (root / "namespace").read_text().strip(),
            token=lambda: (root / "token").read_text().strip(),
            context=ssl.create_default_context(cafile=str(root / "ca.crt")),
        )

    def _call(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | None = None,
        *,
        absent: int | tuple[int, ...] | None = None,
        accept: str = "application/json",
        content: str = "application/json",
    ) -> dict[str, Any] | None:
        """One request. The status `absent` (404 on a read, 409 on a create) answers nothing."""
        request = urllib.request.Request(
            self.base_url + path,
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Accept": accept, "Authorization": f"Bearer {self.token()}"},
        )
        if body is not None:
            request.add_header("Content-Type", content)
        what = f"{method} {path.split('?')[0]}"
        try:
            with urllib.request.urlopen(
                request, timeout=self._timeout, context=self.context
            ) as response:
                answer = json.loads(response.read())
        except urllib.error.HTTPError as error:
            with error:
                if error.code in (absent if isinstance(absent, tuple) else (absent,)):
                    return None
                answered = f"{what} answered {error.code} {error.reason}"
                raise JobsError(answered, error.code) from None
        except (OSError, ValueError) as error:
            raise JobsError(f"{what} failed: {type(error).__name__}") from None
        if not isinstance(answer, dict):
            raise JobsError(f"{what} answered something that is not an object")
        return answer

    def _labelled(self, path: str, label: str, value: str) -> Any:
        """The objects listed at `path` that carry the label with that value."""
        selector = urllib.parse.quote(f"{label}={value}")
        return (self._call("GET", f"{path}?labelSelector={selector}") or {}).get("items") or ()

    def launch(
        self, job: Mapping[str, Any], *, brief: Any, token: Callable[[], str], stamp: str
    ) -> bool:
        name = job["metadata"]["name"]
        created = self._call("POST", f"{self._batch}/jobs", job, absent=409)
        current = created or self.get(name)
        if current is None or _phase(current) != RUNNING:
            return created is not None  # ended (or gone again): nothing is put back
        owner = {"apiVersion": "batch/v1", "kind": "Job", "name": name}
        owner |= {"uid": current["metadata"]["uid"], "controller": True, "blockOwnerDeletion": True}
        labels = dict(job["metadata"].get("labels") or {})
        metadata = {"name": name, "labels": labels, "ownerReferences": [owner]}
        config = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": metadata}
        self._call(
            "POST",
            f"{self._core}/configmaps",
            {**config, "data": {BRIEF_KEY: brief(current) if callable(brief) else brief}},
            absent=409,
        )
        if self.secret_minted(name) is None:
            secret: dict[str, Any] = {"apiVersion": "v1", "kind": "Secret", "type": "Opaque"}
            secret["metadata"] = {**metadata, "annotations": {MINTED: stamp}}
            secret["stringData"] = {TOKEN_KEY: token()}
            self._call("POST", f"{self._core}/secrets", secret, absent=409)
        return created is not None

    def get(self, name: str) -> Mapping[str, Any] | None:
        return self._call("GET", f"{self._batch}/jobs/{name}", absent=404)

    def status(self, name: str) -> JobStatus | None:
        job = self.get(name)
        if job is None:
            return None
        phase = _phase(job)
        if phase == RUNNING:
            return JobStatus(RUNNING)
        for pod in self._labelled(f"{self._core}/pods", JOB_LABEL, name):
            for container in (pod.get("status") or {}).get("containerStatuses") or ():
                terminated = (container.get("state") or {}).get("terminated")
                if container.get("name") == RESULT_CONTAINER and terminated:
                    return JobStatus(phase, str(terminated.get("message") or ""))
        return JobStatus(phase)

    def _delete(self, path: str) -> None:
        self._call("DELETE", path, {"propagationPolicy": "Background"}, absent=404)

    def delete_secret(self, name: str) -> None:
        # Only the Job's own: a Secret of that name the Job does not own (one made by hand, or
        # for a Job that made none, as a probe's) is left. Its uid is the delete's precondition,
        # so a Secret made again under the name in between is not deleted either.
        path = f"{self._core}/secrets/{name}"
        found = self._call("GET", path, absent=404, accept=METADATA_ONLY)
        if found is None:
            return
        owners = found["metadata"].get("ownerReferences") or ()
        if not any(o.get("kind") == "Job" and o.get("name") == name for o in owners):
            return
        uid = found["metadata"]["uid"]
        options = {"propagationPolicy": "Background", "preconditions": {"uid": uid}}
        self._call("DELETE", path, options, absent=(404, 409))

    def delete(self, name: str) -> None:
        # The secret first and by name: it must not outlive a failed delete of the Job, nor
        # wait for the cluster's garbage collector.
        self.delete_secret(name)
        self._delete(f"{self._batch}/jobs/{name}")
        self._delete(f"{self._core}/configmaps/{name}")

    def delete_earlier(
        self, item: str, dispatch: int, revoke: Callable[[str], None] | None = None
    ) -> None:
        for job in self._labelled(f"{self._batch}/jobs", ITEM_LABEL, item):
            number = str((job["metadata"].get("labels") or {}).get(DISPATCH_LABEL, ""))
            if number.isdigit() and int(number) < dispatch:
                if revoke is not None:  # its tokens are dead before anything else goes
                    self.retire_secret(job["metadata"]["name"], revoke)
                self.delete(job["metadata"]["name"])

    def secret_minted(self, name: str) -> str | None:
        found = self._call("GET", f"{self._core}/secrets/{name}", absent=404, accept=METADATA_ONLY)
        if found is None:
            return None
        return str((found["metadata"].get("annotations") or {}).get(MINTED, ""))

    def _own_secret(self, name: str) -> Mapping[str, Any] | None:
        """The Job's own per-job secret with its data, or None (gone, or not the Job's)."""
        found = self._call("GET", f"{self._core}/secrets/{name}", absent=404)
        owners = (found or {}).get("metadata", {}).get("ownerReferences") or ()
        if not any(o.get("kind") == "Job" and o.get("name") == name for o in owners):
            return None
        return found

    def refresh_secret(self, name: str, token: str, stamp: str) -> bool:
        # The replaced token is kept to be revoked; the version read is the patch's
        # precondition, so a concurrent write (a retire) is read again, not overwritten.
        path = f"{self._core}/secrets/{name}"
        for _ in range(ATTEMPTS):
            found = self._own_secret(name)
            if found is None:
                return False
            held = _held(found)
            meta: dict[str, Any] = {"annotations": {MINTED: stamp}}
            if version := found["metadata"].get("resourceVersion"):
                meta["resourceVersion"] = version
            superseded = "\n".join(held[:SUPERSEDED_KEPT])
            patch = {"metadata": meta, "stringData": {TOKEN_KEY: token, SUPERSEDED_KEY: superseded}}
            try:
                written = self._call("PATCH", path, patch, absent=404, content=MERGE_PATCH)
            except JobsError as error:
                if error.status != 409:
                    raise
                continue
            return written is not None
        raise JobsError(f"the Secret {name} kept changing; its token is not refreshed")

    def retire_secret(self, name: str, revoke: Callable[[str], None]) -> None:
        path = f"{self._core}/secrets/{name}"
        for _ in range(ATTEMPTS):
            found = self._own_secret(name)
            if found is None:
                return
            for token in _held(found):
                revoke(token)
            # Deleted only as it was read: a refresh that wrote a new token since is read and
            # revoked again before the Secret goes.
            meta = found["metadata"]
            pre = {"uid": meta["uid"], "resourceVersion": meta.get("resourceVersion")}
            options = {"propagationPolicy": "Background", "preconditions": pre}
            try:
                self._call("DELETE", path, options, absent=404)
            except JobsError as error:
                if error.status != 409:
                    raise
                continue
            return
        raise JobsError(f"the Secret {name} kept changing; its tokens are not all revoked")

    def later(self, item: str, dispatch: int) -> bool:
        for job in self._labelled(f"{self._batch}/jobs", ITEM_LABEL, item):
            number = str((job["metadata"].get("labels") or {}).get(DISPATCH_LABEL, ""))
            if number.isdigit() and int(number) > dispatch:
                return True
        return False


def _held(secret: Mapping[str, Any]) -> list[str]:
    """The tokens a per-job secret holds: its current one first, then those it superseded."""
    data = secret.get("data") or {}
    found = []
    for key in (TOKEN_KEY, SUPERSEDED_KEY):
        raw = data.get(key)
        if raw:
            text = base64.b64decode(raw).decode()
            found += [line.strip() for line in text.splitlines() if line.strip()]
    return list(dict.fromkeys(found))
