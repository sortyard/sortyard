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
  **refresh** the token of a per-job secret that exists.

Nothing here keeps state: every answer is read from the cluster, so a Job launched by one
process is observed by the next. An error (`JobsError`) names the request and the status the
server gave, and never a request or response body, so no secret value can reach a log.
"""

from __future__ import annotations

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
# Asks the API server for an object's metadata and nothing else.
METADATA_ONLY = "application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1"
MERGE_PATCH = "application/merge-patch+json"
IN_CLUSTER = pathlib.Path("/var/run/secrets/kubernetes.io/serviceaccount")


class JobsError(Exception):
    """A request to the cluster failed. The message never holds a request or response body."""


class PodsUnread(JobsError):
    """A Job's status read found it ended by its own conditions, then its pods' read failed:
    `ended` is how the conditions say it ended (no result message), so a caller that only
    needs the outcome keeps it even if the Job is gone by the time it reads again."""

    def __init__(self, message: str, ended: JobStatus) -> None:
        super().__init__(message)
        self.ended = ended


@dataclass(frozen=True)
class JobStatus:
    """A Job's phase (`RUNNING`, `SUCCEEDED`, `FAILED`), its result container's message and the
    reason the cluster gave for the phase (`DeadlineExceeded`, say), when it gave one."""

    phase: str
    message: str = ""
    reason: str = ""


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
        """Delete the per-job secret of the Job; one that is gone already is not an error."""

    def delete(self, name: str) -> None:
        """Delete the Job with its pods, brief and per-job secret."""

    def delete_job(self, name: str) -> None:
        """Delete the Job with its pods and brief, not its per-job secret (deleted already)."""

    def delete_pods(self, name: str) -> None:
        """Delete the pods of the Job, keeping the Job: none left is not an error."""

    def delete_earlier(self, item: str, dispatch: int) -> None:
        """Delete every Job labelled with the item whose dispatch is below `dispatch`."""

    def earlier(self, item: str, dispatch: int) -> list[str]:
        """The names of the Jobs `delete_earlier` deletes."""

    def earlier_listed(self, item: str, dispatch: int) -> list[tuple[str, JobStatus | None]]:
        """The Jobs `delete_earlier` deletes, each with how its listing says it ended (None
        while it runs, a decided failure as failed), from that one listing: a cleanup counts
        a Job that ended unobserved from it before deleting the Job."""

    def secret_minted(self, name: str) -> str | None:
        """The mint stamp of the Secret (empty when it has none), from its metadata only; or
        nothing when no Secret has the name."""

    def refresh_secret(self, name: str, token: str, stamp: str) -> None:
        """Replace the token of the per-job secret, if the secret exists."""


def job_phase(job: Mapping[str, Any]) -> tuple[str, str]:
    """The phase of a Job manifest and the reason the cluster gave, from its conditions."""
    for condition in (job.get("status") or {}).get("conditions") or ():
        if condition.get("status") == "True" and condition.get("type") in ("Complete", "Failed"):
            phase = SUCCEEDED if condition["type"] == "Complete" else FAILED
            return phase, str(condition.get("reason") or "")
    return RUNNING, ""


# Set (Kubernetes 1.31 and later) once a Job's outcome is decided, while its pods still end:
# its Failed or Complete condition comes only after them.
_DECIDED = {"FailureTarget": FAILED, "SuccessCriteriaMet": SUCCEEDED}


def decided_phase(job: Mapping[str, Any]) -> tuple[str, str]:
    """As `job_phase`, but a Job whose outcome is decided while its pods still end (its
    `FailureTarget` or `SuccessCriteriaMet` condition) has that outcome already: what a
    Job deleted in that window would have ended as."""
    phase, reason = job_phase(job)
    if phase != RUNNING:
        return phase, reason
    for condition in (job.get("status") or {}).get("conditions") or ():
        if condition.get("status") == "True" and condition.get("type") in _DECIDED:
            return _DECIDED[condition["type"]], str(condition.get("reason") or "")
    return RUNNING, ""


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
        absent: int | None = None,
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
                if error.code == absent:
                    return None
                raise JobsError(f"{what} answered {error.code} {error.reason}") from None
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
        # Ended, or decided ended while its pods still end (a cleanup that listed it so may be
        # deleting it now, its Secret revoked first), or gone again: nothing is put back.
        if current is None or decided_phase(current)[0] != RUNNING:
            return created is not None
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
        phase, reason = job_phase(job)
        if phase == RUNNING:
            return JobStatus(RUNNING)
        try:
            pods = self._labelled(f"{self._core}/pods", JOB_LABEL, name)
        except JobsError as error:
            raise PodsUnread(str(error), JobStatus(phase, reason=reason)) from None
        for pod in pods:
            for container in (pod.get("status") or {}).get("containerStatuses") or ():
                terminated = (container.get("state") or {}).get("terminated")
                if container.get("name") == RESULT_CONTAINER and terminated:
                    return JobStatus(phase, str(terminated.get("message") or ""), reason)
        return JobStatus(phase, reason=reason)

    def _delete(self, path: str) -> None:
        self._call("DELETE", path, {"propagationPolicy": "Background"}, absent=404)

    def delete_secret(self, name: str) -> None:
        self._delete(f"{self._core}/secrets/{name}")

    def delete(self, name: str) -> None:
        # The secret first and by name: it must not outlive a failed delete of the Job, nor
        # wait for the cluster's garbage collector.
        self.delete_secret(name)
        self.delete_job(name)

    def delete_job(self, name: str) -> None:
        self._delete(f"{self._batch}/jobs/{name}")
        self._delete(f"{self._core}/configmaps/{name}")

    def delete_pods(self, name: str) -> None:
        selector = urllib.parse.quote(f"{JOB_LABEL}={name}")
        self._delete(f"{self._core}/pods?labelSelector={selector}")

    def delete_earlier(self, item: str, dispatch: int) -> None:
        for name in self.earlier(item, dispatch):
            self.delete(name)

    def earlier(self, item: str, dispatch: int) -> list[str]:
        return [name for name, _ in self.earlier_listed(item, dispatch)]

    def earlier_listed(self, item: str, dispatch: int) -> list[tuple[str, JobStatus | None]]:
        """The Jobs `delete_earlier` deletes, each with how it ended as the listing's own
        conditions say (None while it runs): one listing, no further read. A Job whose failure
        is decided while its pods still end is listed as failed: deleted now, it never gets
        its Failed condition."""
        listed: list[tuple[str, JobStatus | None]] = []
        for job in self._labelled(f"{self._batch}/jobs", ITEM_LABEL, item):
            number = str((job["metadata"].get("labels") or {}).get(DISPATCH_LABEL, ""))
            if number.isdigit() and int(number) < dispatch:
                phase, reason = decided_phase(job)
                ended = None if phase == RUNNING else JobStatus(phase, reason=reason)
                listed.append((str(job["metadata"]["name"]), ended))
        return listed

    def secret_minted(self, name: str) -> str | None:
        found = self._call("GET", f"{self._core}/secrets/{name}", absent=404, accept=METADATA_ONLY)
        if found is None:
            return None
        return str((found["metadata"].get("annotations") or {}).get(MINTED, ""))

    def refresh_secret(self, name: str, token: str, stamp: str) -> None:
        patch = {"metadata": {"annotations": {MINTED: stamp}}, "stringData": {TOKEN_KEY: token}}
        self._call("PATCH", f"{self._core}/secrets/{name}", patch, absent=404, content=MERGE_PATCH)
