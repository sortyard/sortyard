"""The kernel service's side of the Claude sign-in: it starts and stops the sign-in Job.

The API never gets rights on Jobs. It records a sign-in in the database and asks for it on the
channel Secret (`sortyard-sign-in-claude`, annotations: the flow, the credential name and the
state `requested`); this loop, in the kernel service, which already holds the Job rights of the
worker namespace, reads the channel's metadata every pass and:

- for a `requested` flow, creates the Job `sortyard-sign-in-<flow>` from the sign-in image
  (SORTYARD_SIGN_IN_IMAGE: a worker image that holds the claude CLI) under the sign-in service
  account (SORTYARD_SIGN_IN_SERVICE_ACCOUNT, which may get and patch the channel and patch the
  staging Secret `sortyard-sign-in-claude-staged`, and no credential Secret) and marks the
  flow `starting`;
- for a `cancelled` flow, deletes its Job and marks it `stopped`;
- for a flow whose Job ended without saying how (its deadline, an eviction), marks it
  `failed`;
- for a token a Job staged (`KubernetesCredentialStore.staged`), stores it in its slot as a
  compare-and-set against the revision the Job was given (`sortyard.secrets.revision.write`,
  in the transaction that bumps the slot's revision), or refuses it: when the revision is not
  the slot's current one (anything wrote or removed the slot since), or not the one the flow
  was given, or another workspace holds the slot. Either way the staged token is cleared, and
  a refused flow the channel still serves is marked `failed` with the reason.

Before it starts a flow's Job it gives the flow its slot's revision (R3, `revision.issue`:
the slot's revision moves up by one and is the flow's), once: the pass that gives it first
claims the flow (`requested` to `admitting`, a conditional write on the channel), and the
revision is recorded on the flow's row only while the row has none. The Job gets it in its
environment (SORTYARD_SIGN_IN_REVISION) and never asks again; no pass, retry or late request
re-reads, restores or reuses a revision: a flow left `admitting` gets its Job if one was created
and fails otherwise.

Every write to the channel is conditional (claude_signin.swap), as the API's and the Job's are.

The Job (`sortyard-worker sign-in claude`, services/claude_signin.py) does the rest. It ends by
itself at its deadline; a finished Job is removed by Kubernetes after ten minutes.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import os
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from sortyard.lane.jobs import METADATA_ONLY, JobsError, KubeJobs
from sortyard.secrets import CredentialStoreError, revision
from sortyard.secrets.kubernetes import KubernetesCredentialStore, Staged
from sortyard.secrets.store import StaleFence
from sortyard.services.claude_signin import (
    ACTIVE,
    ADMITTING,
    CHANNEL,
    JOB_ENDED,
    KIND,
    NOT_STARTED,
    notes_of,
    swap,
)

log = logging.getLogger("sortyard.kernel.sign_in")

DEADLINE_SECONDS = 17 * 60  # the flow's 15 minutes, and time to report how it ended
JOB_PREFIX = "sortyard-sign-in-"
#: Passes a `requested` flow waits for the API's row of it to be committed before it is
#: claimed (and, with no row, fails: `_issue`).
UNSEEN_PASSES = 5


def job_name(flow: str) -> str:
    return (JOB_PREFIX + flow)[:63].rstrip("-")


def sign_in_job(
    flow: str, name: str, image: str, account: str, namespace: str, revision: int = 0
) -> dict[str, Any]:
    labels = {"app.kubernetes.io/managed-by": "sortyard", "sortyard.io/sign-in": "claude"}
    container = {
        "name": "sign-in",
        "image": image,
        "command": ["sortyard-worker", "sign-in", "claude"],
        "env": [
            {"name": "SORTYARD_SIGN_IN_FLOW", "value": flow},
            {"name": "SORTYARD_SIGN_IN_NAME", "value": name},
            # The slot's revision this flow was given, once, at launch (R3).
            {"name": "SORTYARD_SIGN_IN_REVISION", "value": str(revision)},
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
        connect: Callable[[], Any],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._client, self._image, self._account = client, image, account
        self._connect = connect  # the kernel's database: the slots' revisions (R3)
        self._unseen: dict[str, int] = {}  # passes that found a requested flow with no row
        self._clock = clock

    @classmethod
    def from_env(
        cls, client: KubeJobs, env: Mapping[str, str], connect: Callable[[], Any]
    ) -> SignInLauncher | None:
        image, account = (
            env.get("SORTYARD_SIGN_IN_IMAGE"),
            env.get("SORTYARD_SIGN_IN_SERVICE_ACCOUNT"),
        )
        return cls(client, image, account, connect) if image and account else None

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
        self._store_staged()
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
            # The flow is claimed first, by a write conditional on the channel still saying
            # `requested` for it (`_mark`): one pass, of all that ever read it so, gives it its
            # revision, once. A pass that read `requested` earlier, or a retry after a lost
            # answer, finds its claim refused and gives nothing. The API asks on the channel
            # inside the transaction that records the flow: until that row is committed the
            # flow is left `requested` (a few passes; one never recorded then fails).
            if not self._recorded(flow):
                self._unseen[flow] = self._unseen.get(flow, 0) + 1
                if self._unseen[flow] < UNSEEN_PASSES:
                    return
            if not self._mark(flow, "requested", ADMITTING):
                return
            try:
                given = self._issue(flow, slot)
            except revision.Refused as refused:
                self._mark(flow, ADMITTING, "failed", str(refused)[:300], **{"from": ADMITTING})
                log.info("sign-in %s: not launched: %s", flow, refused.code)
                return
            job = sign_in_job(
                flow,
                notes.get("name") or "default",
                self._image,
                self._account,
                self._client.namespace,
                given,
            )
            self._client._call("POST", f"{self._client._batch}/jobs", job, absent=409)
            self._mark(flow, ADMITTING, "starting")
            log.info("sign-in %s: Job started", flow)
        elif state == ADMITTING:
            # A pass claimed the flow and did not see it through (its revision or its Job's
            # creation failed, or their answers were lost). Never given a revision again: its
            # Job, if it was created, goes on with the one it was given; without one the flow
            # fails, and a Job whose creation lands later finds it failed and writes nothing.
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
                self._mark(flow, state, "failed", JOB_ENDED, **{"from": state})
                log.info("sign-in %s: its Job ended without finishing", flow)

    def _recorded(self, flow: str) -> bool:
        """Whether the API's row of ``flow`` is committed (a pending Claude sign-in)."""
        with self._connect() as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM sortyard.sign_in_flow"
                    " WHERE flow_id = %s AND provider = 'claude'",
                    [flow],
                ).fetchone()
                is not None
            )

    def _issue(self, flow: str, slot: str) -> int:
        """Give ``flow`` its revision of ``slot`` (`revision.issue`), recorded on its row, in one
        transaction; Refused when the flow is not a pending Claude sign-in, was given one
        already, or another workspace holds the slot."""
        with self._connect() as conn, conn.transaction():
            row = conn.execute(
                "SELECT workspace_id, revision, start_revision FROM sortyard.sign_in_flow"
                " WHERE flow_id = %s AND provider = 'claude' AND state = 'pending'"
                " AND 'byos/claude/' || name = %s FOR UPDATE",
                [flow, slot],
            ).fetchone()
            if row is None or row[1] is not None or row[2] is None:
                raise revision.Refused(
                    "this sign-in is not pending, was given its revision already, or was"
                    " started under an earlier release: start the sign-in again",
                    "stale_revision",
                )
            # Bound to the slot as its start was accepted (`start_revision`, read under the
            # slot's lock by the API): a removal, rotation or any other write since refuses it.
            given = revision.issue(conn, slot, row[0], expected=row[2])
            conn.execute(
                "UPDATE sortyard.sign_in_flow SET revision = %s WHERE flow_id = %s"
                " AND revision IS NULL",
                [given, flow],
            )
            return given

    def _store_staged(self) -> None:
        """Store each token a sign-in Job staged, as a compare-and-set against the revision
        it carries, which must be the one its flow was given; or refuse it. Then clear it."""
        store = KubernetesCredentialStore(self._client)
        try:
            staged = store.staged(KIND)
        except CredentialStoreError as error:
            raise JobsError(str(error)) from None
        for entry in staged:
            refused: str | None = None
            try:
                with self._connect() as conn:
                    row = conn.execute(
                        "SELECT workspace_id, revision FROM sortyard.sign_in_flow"
                        " WHERE flow_id = %s AND provider = 'claude'"
                        " AND 'byos/claude/' || name = %s",
                        [entry.flow, entry.slot],
                    ).fetchone()
                given = row[1] if row is not None else None
                if row is None or given is None or given != entry.revision:
                    raise revision.Refused(
                        "the token carries a revision its sign-in was not given: refused",
                        "stale_revision",
                    )
                # Committed before the value is written (`revision.write` on the connect
                # callable): no rollback leaves the revision the token held current. The write
                # names its flow: a store error after the bump committed leaves the token
                # staged (not cleared below), and the next pass finishes this same write at the
                # revision the bump took, unless anything wrote or removed the slot since.
                revision.write(
                    self._connect,
                    entry.slot,
                    row[0],
                    entry.revision,
                    functools.partial(_publish, store, entry),
                    writer=entry.flow,
                )
            except revision.Refused as error:
                refused = str(error)
            except StaleFence as error:  # the value there outran it: refused, as above
                refused = str(error)
            except CredentialStoreError as error:
                raise JobsError(f"sign-in {entry.flow}: {error}") from None
            try:
                store.unstage(entry)
            except CredentialStoreError as error:
                raise JobsError(str(error)) from None
            if refused is None:
                log.info("sign-in %s: its token is stored", entry.flow)
                continue
            log.info("sign-in %s: its token is refused: %s", entry.flow, refused)
            for was in ("storing", "complete"):
                if self._mark(entry.flow, was, "failed", refused[:300], **{"from": was}):
                    break

    async def run(self, interval: float, sleep: Callable[[float], Awaitable[Any]]) -> None:
        while True:
            try:
                await asyncio.to_thread(self.pass_once)
            except JobsError as error:
                log.warning("sign-in pass: %s", error)
            await sleep(interval)


def _publish(
    store: KubernetesCredentialStore, entry: Staged, fence: revision.Fence
) -> dict[str, Any]:
    """Write a staged token to its slot, under the fence its compare-and-set gave it."""
    return store.put(entry.slot, entry.files, revision=entry.flow, fence=fence)


def from_env(
    client: KubeJobs, connect: Callable[[], Any], env: Mapping[str, str] = os.environ
) -> SignInLauncher | None:
    return SignInLauncher.from_env(client, env, connect)
