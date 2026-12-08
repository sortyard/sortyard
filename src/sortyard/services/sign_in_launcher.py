"""The kernel service's side of the Claude sign-in: it starts and stops the sign-in Job.

The API never gets rights on Jobs. It records a sign-in in the database and asks for it on the
channel Secret (`sortyard-sign-in-claude`, annotations: the flow, the credential name and the
state `requested`); this loop, in the kernel service, which already holds the Job rights of the
worker namespace, reads the channel's metadata every pass and:

- for a `requested` flow, creates the Job `sortyard-sign-in-<flow>` from the sign-in image
  (SORTYARD_SIGN_IN_IMAGE: a worker image that holds the claude CLI) under the sign-in service
  account (SORTYARD_SIGN_IN_SERVICE_ACCOUNT, which may get and patch the channel and patch the
  byos/claude credential Secret, nothing else) and marks the flow `starting`;
- for a `cancelled` flow, deletes its Job and marks it `stopped`;
- for a flow whose Job ended without saying how (its deadline, an eviction), marks it
  `failed`;
- for a `failed` flow (as the Job or this loop reported it), records when its Job's pod was
  seen ended (`job-ended`), and `LANDS_SECONDS` after, that its Job can no longer write the
  store (`ended`: claude_signin.may_write), the fence a removal of the credential and the next
  sign-in wait on: a Job that reported failed after its write timed out (whatever its image)
  may have that write still in flight while its pod runs, and for a while after.

Every write to the channel is conditional (claude_signin.swap), as the API's and the Job's are.

The Job (`sortyard-worker sign-in claude`, services/claude_signin.py) does the rest. It ends by
itself at its deadline; a finished Job is removed by Kubernetes after ten minutes.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from sortyard.lane.jobs import METADATA_ONLY, JobsError, KubeJobs
from sortyard.services.claude_signin import (
    ACTIVE,
    CHANNEL,
    LANDS_SECONDS,
    may_write,
    notes_of,
    swap,
)

log = logging.getLogger("sortyard.kernel.sign_in")

DEADLINE_SECONDS = 17 * 60  # the flow's 15 minutes, and time to report how it ended
JOB_PREFIX = "sortyard-sign-in-"


def job_name(flow: str) -> str:
    return (JOB_PREFIX + flow)[:63].rstrip("-")


def sign_in_job(flow: str, name: str, image: str, account: str, namespace: str) -> dict[str, Any]:
    labels = {"app.kubernetes.io/managed-by": "sortyard", "sortyard.io/sign-in": "claude"}
    container = {
        "name": "sign-in",
        "image": image,
        "command": ["sortyard-worker", "sign-in", "claude"],
        "env": [
            {"name": "SORTYARD_SIGN_IN_FLOW", "value": flow},
            {"name": "SORTYARD_SIGN_IN_NAME", "value": name},
            {"name": "SORTYARD_JOBS_NAMESPACE", "value": namespace},
            {"name": "SORTYARD_SIGN_IN_HOME", "value": "/home/sign-in"},
        ],
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        },
        "volumeMounts": [
            {"name": "home", "mountPath": "/home/sign-in"},
            {"name": "tmp", "mountPath": "/tmp"},
        ],
    }
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": job_name(flow), "labels": labels},
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": DEADLINE_SECONDS,
            "ttlSecondsAfterFinished": 600,
            "template": {
                "metadata": {"labels": labels},
                "spec": {
                    "restartPolicy": "Never",
                    "serviceAccountName": account,
                    "securityContext": {"runAsNonRoot": True, "runAsUser": 10001},
                    "containers": [container],
                    "volumes": [
                        {"name": "home", "emptyDir": {}},
                        {"name": "tmp", "emptyDir": {}},
                    ],
                },
            },
        },
    }


def _job_ended(job: dict[str, Any] | None) -> bool:
    """Whether the Job is gone or its pod has ended (succeeded or failed, none active)."""
    if not job:
        return True
    status = job.get("status") or {}
    return not status.get("active") and bool(status.get("succeeded") or status.get("failed"))


class SignInLauncher:
    def __init__(
        self,
        client: KubeJobs,
        image: str,
        account: str,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._client, self._image, self._account = client, image, account
        self._clock = clock

    @classmethod
    def from_env(cls, client: KubeJobs, env: Mapping[str, str]) -> SignInLauncher | None:
        image, account = (
            env.get("SORTYARD_SIGN_IN_IMAGE"),
            env.get("SORTYARD_SIGN_IN_SERVICE_ACCOUNT"),
        )
        return cls(client, image, account) if image and account else None

    def _mark(
        self,
        flow: str,
        was: str,
        state: str,
        reason: str | None = None,
        **more: str,
    ) -> bool:
        """Move `flow` from `was` to `state`, only if the channel still says so (a conditional
        write, like the API's and the Job's)."""
        notes: dict[str, str | None] = {"state": state}
        if reason is not None:
            notes["reason"] = reason
        notes |= {key.replace("_", "-"): value for key, value in more.items()}
        done, _ = swap(
            self._client, lambda n: n.get("flow") == flow and n.get("state") == was, notes
        )
        return done

    def pass_once(self) -> None:
        found = self._client._call(
            "GET", f"{self._client._core}/secrets/{CHANNEL}", absent=404, accept=METADATA_ONLY
        )
        notes = notes_of(found)
        flow, state = notes.get("flow"), notes.get("state", "")
        if not flow:
            return
        path = f"{self._client._batch}/jobs/{job_name(flow)}"
        if state == "requested":
            job = sign_in_job(
                flow,
                notes.get("name") or "default",
                self._image,
                self._account,
                self._client.namespace,
            )
            self._client._call("POST", f"{self._client._batch}/jobs", job, absent=409)
            self._mark(flow, "requested", "starting")
            log.info("sign-in %s: Job started", flow)
        elif state == "cancelled":
            self._client._call("DELETE", path, {"propagationPolicy": "Background"}, absent=404)
            self._mark(flow, "cancelled", "stopped")
            log.info("sign-in %s: Job stopped", flow)
        elif state in ACTIVE:
            # A Job that ended without saying how (its deadline, an eviction, a crash) frees
            # the channel, so the next sign-in can start.
            job = self._client._call("GET", path, absent=404) or {}
            status = job.get("status") or {}
            if job and status.get("succeeded"):
                self._mark(flow, state, "complete")
            elif not job or status.get("failed"):
                self._mark(
                    flow,
                    state,
                    "failed",
                    "the sign-in Job ended without finishing",
                    job_ended=f"{flow} {self._clock():.0f}",
                )
                log.info("sign-in %s: its Job ended without finishing", flow)
        elif state == "failed" and may_write(notes):
            self._fence(flow, notes, path)

    def _fence(self, flow: str, notes: dict[str, str], path: str) -> None:
        """A failed flow's Job may still write until its pod has ended and `LANDS_SECONDS`
        have passed (claude_signin.may_write): record when it was seen ended, then that it
        can no longer write."""
        seen, _, at = (notes.get("job-ended") or "").partition(" ")
        if seen != flow or not at.isdigit():
            if _job_ended(self._client._call("GET", path, absent=404)):
                self._mark(flow, "failed", "failed", job_ended=f"{flow} {self._clock():.0f}")
            return
        if self._clock() >= float(at or 0) + LANDS_SECONDS:
            self._mark(flow, "failed", "failed", ended=flow)
            log.info("sign-in %s: its Job can no longer write", flow)

    async def run(self, interval: float, sleep: Callable[[float], Awaitable[Any]]) -> None:
        while True:
            try:
                await asyncio.to_thread(self.pass_once)
            except JobsError as error:
                log.warning("sign-in pass: %s", error)
            await sleep(interval)


def from_env(client: KubeJobs, env: Mapping[str, str] = os.environ) -> SignInLauncher | None:
    return SignInLauncher.from_env(client, env)
