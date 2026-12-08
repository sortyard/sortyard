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
- for a `failed` flow whose Job may still have a write in flight that the store cannot refuse
  (one of an earlier image, which writes without the fence: claude_signin.may_write), records
  `landed` once the store shows that write (the slot's revision names the flow): its one write
  is settled, and a removal of the credential or the next sign-in may go on.

Before it starts a flow's Job it admits the flow to write the slot (the slot's fence,
`KubernetesCredentialStore.admit`): the Job's write tests it, so a write of an older flow's
Job is refused by the store from then on (R3). A flow is admitted once: the pass that admits
it first claims it (`requested` to `admitting`, a conditional write on the channel), so no
other pass, retry or late request admits it again after its slot was removed or replaced; a
flow left `admitting` gets its Job if one was created and fails otherwise.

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
from sortyard.secrets import CredentialStoreError
from sortyard.secrets.kubernetes import KubernetesCredentialStore
from sortyard.services.claude_signin import (
    ACTIVE,
    ADMITTING,
    CHANNEL,
    JOB_ENDED,
    KIND,
    NOT_STARTED,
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
        slot = f"{KIND}/{notes.get('name') or 'default'}"
        if state == "requested":
            # The flow is claimed for admission first, by a write conditional on the channel
            # still saying `requested` for it (`_mark`): one pass, of all that ever read it so,
            # admits it, once. A pass that read `requested` earlier, or a retry after a lost
            # answer, finds its claim refused and admits nothing, so no late admission can
            # restore a fence the slot lost since (a removal, a replacement) while this flow's
            # Job may have a write outstanding (R3).
            if not self._mark(flow, "requested", ADMITTING):
                return
            # Admitted to write its slot before its Job exists: from here on a write of any
            # earlier flow's Job is refused by the store. The admission is itself fenced on
            # the Secret's version it read (`_patch`), and no Job of this flow exists before
            # it, so no write of this flow is outstanding whichever version that is.
            try:
                KubernetesCredentialStore(self._client).admit(slot, flow)
            except CredentialStoreError as error:
                raise JobsError(f"sign-in {flow}: {error}") from None
            job = sign_in_job(
                flow,
                notes.get("name") or "default",
                self._image,
                self._account,
                self._client.namespace,
            )
            self._client._call("POST", f"{self._client._batch}/jobs", job, absent=409)
            self._mark(flow, ADMITTING, "starting")
            log.info("sign-in %s: Job started", flow)
        elif state == ADMITTING:
            # A pass claimed the flow and did not see it through (its admission or its Job's
            # creation failed, or their answers were lost). Never admitted again: its Job, if
            # it was created, goes on; without one the flow fails, and a Job whose creation
            # lands later finds it failed and writes nothing.
            if self._client._call("GET", path, absent=404):
                self._mark(flow, ADMITTING, "starting")
            elif self._mark(flow, ADMITTING, "failed", NOT_STARTED, **{"from": ADMITTING}):
                log.info("sign-in %s: its Job was not started", flow)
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
                # The state it failed from says whether it may have sent its write.
                self._mark(flow, state, "failed", JOB_ENDED, **{"from": state})
                log.info("sign-in %s: its Job ended without finishing", flow)
        elif state == "failed" and may_write(notes):
            self._settle(flow, slot)

    def _settle(self, flow: str, slot: str) -> None:
        """A failed flow whose Job may still have an unfenced write in flight: once the store
        shows that write (the slot's revision names the flow, its one write), it is settled."""
        try:
            found = KubernetesCredentialStore(self._client).describe(slot)
        except CredentialStoreError as error:
            raise JobsError(str(error)) from None
        if found.get("revision") == flow and self._mark(flow, "failed", "failed", landed=flow):
            log.info("sign-in %s: its Job's write is settled", flow)

    async def run(self, interval: float, sleep: Callable[[float], Awaitable[Any]]) -> None:
        while True:
            try:
                await asyncio.to_thread(self.pass_once)
            except JobsError as error:
                log.warning("sign-in pass: %s", error)
            await sleep(interval)


def from_env(client: KubeJobs, env: Mapping[str, str] = os.environ) -> SignInLauncher | None:
    return SignInLauncher.from_env(client, env)
