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
  which is how a worker reports (its log is never read for a result, and there is no side
  channel).
- read the **logs** of the containers of a Job's pod, each line stamped with when it was
  printed, from a time on and up to a size: what the kernel keeps of a dispatch (owner intent
  I123, the job-log addendum; `sortyard.lane.worker.Launcher.observe`).
- **delete** the per-job secret alone, or a Job with everything it created, letting go only
  the pods collected as read (`delete_collected`, whose one caller is R4's rule,
  `sortyard.lane.worker.Launcher.release`).
- read when a Secret's token was minted, from its metadata only, and **refresh** the token of
  a per-job secret that exists, keeping the tokens it replaced (`REPLACED_KEY`): they live on at
  GitHub until they expire or are revoked;
- list the **earlier** dispatches' Jobs of an item, and read the **tokens** a Job's own per-job
  secret holds (its data: the one read of it, so that a later stay of the item can revoke them
  at GitHub before its Job is made: SY-DEC-040 P11, plan item X2).

Nothing here keeps state: every answer is read from the cluster, so a Job launched by one
process is observed by the next. An error (`JobsError`) names the request and the status the
server gave, and never a request or response body, so no secret value can reach a log.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import pathlib
import ssl
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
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
# The per-job Secret's key holding every token a refresh replaced, one per line, newest last: each
# may still be live at GitHub (a token lives an hour, and `WorkerConfig.token_age` can be far
# less), so none is dropped. A Job's deadline bounds how many there are.
REPLACED_KEY = "replaced"
# The Secret `<job>-history` holds, under this key, the item's earlier rounds the Job's brief was
# made with (a JSON list): owned by the Job, mounted by no container, read back only by a
# failover in place. A Secret holds up to 1 MiB; a Job's annotations, all of them, 256 KiB.
HISTORY_KEY = "history.json"
# How many times a sweep of a per-job secret reads it again when a refresh changed it after the
# read: a refresh holds the item's lock, so more than one in between is a fault.
SWEEPS = 5
# Asks the API server for an object's metadata and nothing else.
METADATA_ONLY = "application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1"
MERGE_PATCH = "application/merge-patch+json"
# RFC 6902: a list of operations, applied all or none; a failed `test` refuses the patch (422).
JSON_PATCH = "application/json-patch+json"
# On each worker Job's pod: held until the launcher has collected its containers' results and
# lets it go (`KubeJobs.delete_collected`), so a pod that started is never removed with its
# results unread (the Job's deadline, an eviction, the garbage collector), and a Job that has
# ended with no pod listed had none, or had it collected already: positive evidence.
COLLECT_FINALIZER = "sortyard.dev/collect"
# On a worker Job: its release record, written by `KubeJobs._release` once its results were
# collected and before the first pod is let go (`COLLECT_FINALIZER` taken off): the uids of the
# pods collected, and whether they were let go as never starting. A release interrupted after
# that (a crash between letting the pods go and deleting the Job) leaves a Job whose pods are
# gone; the record is what tells the next sweep that they were collected (R4), so it deletes
# the Job, recording that release, rather than reading it as one that never had a pod. A held
# Job whose pods are gone with no record was never proven collected: it is kept.
RELEASED = "sortyard.dev/released"
# On a worker Job: written (a new value each time) after a publication that had no answer, so
# that publication, made as the version read before it, can never commit after it
# (`KubeJobs._fence`).
FENCED = "sortyard.dev/publication-fenced"
# The digest of the brief a Job was made for, on the Job as it was made: it is published only
# while its brief ConfigMap holds exactly that text (`KubeJobs._publish`), so a retry's Job is
# never started on an earlier attempt's brief, made for another choice (R2).
BRIEF_DIGEST = "sortyard.dev/brief-digest"
# On a worker Job: the version of the stay it was made for (its dispatch), set as it is made;
# it is published only under the hold of that exact stay (`KubeJobs._publish`).
STAY_VERSION = "sortyard.io/stay-version"
# On a worker Job: written by its stay's closing before the close commits in PostgreSQL
# (`KubeJobs.close_stay`, `Ledger.record`), so it moves the Job's resourceVersion: a
# publication made as a version read before it fails 409 at the API server, whenever it lands,
# and one read after it sees the annotation and refuses. Nothing starts after its stay closed.
STAY_CLOSED = "sortyard.io/stay-closed"
# A pod's log is plain text, but the API server negotiates the log subresource as an object:
# `Accept: text/plain` is answered 406 Not Acceptable (seen on pegasus, k3s v1.31, 12-08:
# every log read failed), while `*/*` is answered with the text.
LOG = "*/*"
IN_CLUSTER = pathlib.Path("/var/run/secrets/kubernetes.io/serviceaccount")


class JobsError(Exception):
    """A request to the cluster failed. The message never holds a request or response body."""


class Answered(JobsError):
    """The API server answered the request with a client error (4xx): it did not commit, and
    never will (unlike a request with no answer, which may still be pending)."""


class Uncollected(JobsError):
    """A delete found a pod of the Job whose results were not collected as read (a replacement,
    one changed since, one still running): nothing was deleted, and the Job is kept."""


class DeleteRefused(JobsError):
    """The cluster refused to delete Jobs whose every result was collected already
    (`Launcher.sweep`): nothing of them is lost if they are left, unlike any other `JobsError`
    of a sweep (a listing, a revoke or a read that failed), after which collection is not done."""


@dataclass(frozen=True)
class JobStatus:
    """A Job's phase (`RUNNING`, `SUCCEEDED`, `FAILED`), its result container's message, the
    exit status of each of its pod's containers that has ended (`exits`, by name), and why it
    failed, as its Failed condition says (`DeadlineExceeded`, say; shown on its trace only)."""

    phase: str
    message: str = ""
    exits: dict[str, int] = field(default_factory=dict)
    reason: str = ""
    #: The termination message of each of its pod's containers that has ended, by name: the
    #: agent container's carries the worker's credential-use record (SY-DEC-028 (4).1).
    messages: dict[str, str] = field(default_factory=dict)
    #: The containers of its pod that started and have not ended yet (read by `results` only):
    #: what they will write is not there yet, so a later dispatch keeps the Job until it is.
    live: tuple[str, ...] = ()
    #: Whether every container's result is final: its pod has ended (Succeeded or Failed), the
    #: Job has ended with no pod, or its pod will never start (`unstarted`). Only then may it
    #: be deleted without losing what a container would still write (`Launcher.sweep`).
    final: bool = False
    #: Its pod will never start (read after its secret was deleted: bound to no node, no
    #: container started), or it ended with no pod while its pods are held until collected:
    #: the one Job deleted with no result, and that deletion is recorded.
    unstarted: bool = False
    #: What each of its pods wrote, by pod (the order read): one pod's empty or failed message
    #: never hides another's report or sealed start record.
    pods: tuple[PodResult, ...] = field(default=(), compare=False)
    #: Its release was begun once its results were collected (its `RELEASED` record) and was
    #: interrupted after its pods were let go: no pod is left, and it is final. The next sweep
    #: deletes it (`Launcher.release`), recording that release once.
    released: bool = False
    #: It ended with no pod listed while its pods are held, no release record, and a pod its
    #: controller counted: that pod was let go with no proof that it was collected. Nothing
    #: more can be read of it (`final`, so its log ends, incomplete), but it is not deleted on
    #: that (R4): only on proof (`Launcher.release`).
    lost: bool = False


@dataclass(frozen=True)
class PodResult:
    """One pod of a Job as read: its name, uid and version (what `delete_collected` lets go
    only as read), the termination message and exit status of each of its containers that
    has ended (init containers too), by name, and whether every one of them is final."""

    name: str
    uid: str | None
    version: str | None
    messages: dict[str, str] = field(default_factory=dict)
    exits: dict[str, int] = field(default_factory=dict)
    final: bool = False
    #: Its phase as read (`Succeeded`, `Failed`, `Running`, `Pending`).
    phase: str = ""


# Every credential Secret carries it (R1 recognises one by it, R3): a value of the credential
# store, and a Job's own copy of the value it runs on.
CREDENTIAL_LABEL = "sortyard.io/credential"


class Jobs(Protocol):
    def launch(
        self,
        job: Mapping[str, Any],
        *,
        brief: Any,
        token: Callable[[], str],
        stamp: str,
        credential: Callable[[Mapping[str, Any]], Mapping[str, bytes] | None] | None = None,
        history: str | None = None,
        still: Callable[[], bool] | None = None,
        stay: tuple[str, int | str] | None = None,
    ) -> bool:
        """Create the Job (a batch/v1 manifest), its brief and its per-job secret, the secret
        stamped with `stamp` as its token's mint time. ``credential``, given the Job the cluster
        holds, answers the stored credential's value it was chosen on (or None): copied into
        the Job's own immutable Secret `<job>-credential`, labelled as a credential Secret.
        ``history`` (the item's earlier rounds the brief was made with, as JSON): kept in the
        Job's own Secret `<job>-history` (`history`), never on the Job's annotations.

        True when this call created the Job, false when it was already there (or none was made:
        its stay closed). A `brief` that is a function (manifest -> str) is given the manifest.

        Under the hold of the exact open stay (a stay closed before it makes nothing), the Job
        is made first, suspended and carrying its stay's version, so it makes no pod; then its
        brief ConfigMap and secrets, owned by the uid read back (a brief that lands after the
        stay closed is inert, and goes with its Job); then it is published (its suspension
        taken off, as the version read) only when ``still()`` answers that the stay it is
        launched for is open and held, and the Job is not marked stay-closed. Otherwise it
        stays suspended and never starts: its release reads it as a Job whose pod never
        started. A retry (after a lost reply, say) is this same call: it reads the Job that is
        there, briefs it from that Job's own choice, and publishes it only on the same terms.
        This is the only way a Job is published: there is no other entry point. ``stay`` is
        the stay the caller holds (its item label and dispatch; by default the manifest's item
        and dispatch labels, which the caller writes from it): a Job is published only when its
        item and dispatch labels and its stay-version are each there and equal to that stay's,
        never on what a Job that is there says of itself.
        """

    def close_stay(self, item: str, dispatch: int) -> None:
        """Before the item's stay of `dispatch` closes: mark each of its Jobs (`item`: the
        item's label) so none is published after (`STAY_CLOSED`). Raises when it cannot."""

    def get(self, name: str) -> Mapping[str, Any] | None:
        """The Job's manifest as the cluster holds it, or nothing when no Job has the name."""

    def history(self, name: str) -> str | None:
        """The rounds the Job was launched with (`launch`'s ``history``), or nothing when it
        was given none, or the Secret there is not the Job's own. With no Secret (its write
        failed after the Job was made), the rounds the Job's own brief ConfigMap carries."""

    def status(self, name: str) -> JobStatus | None:
        """The Job's status, or nothing when no Job has the name."""

    def delete_secret(self, name: str) -> None:
        """Delete the per-job secret of the Job; one that is gone already is not an error, and
        a Secret of the name the Job does not own is not deleted."""

    def results(self, name: str) -> JobStatus | None:
        """The Job's status with what each of its pods' containers that has ended wrote, read
        fresh, whatever its Job-level condition says; nothing when no Job has the name."""

    def delete_collected(
        self,
        name: str,
        collected: JobStatus,
        *,
        deleting: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> bool:
        """Delete the Job with its pods, brief and per-job secret, letting go only the pod
        versions `collected` read, each final; anything else listed now refuses the whole
        delete (`Uncollected`). The port's one delete of a Job: its one caller is R4's rule
        (`sortyard.lane.worker.Launcher.release`), which hands it only what it collected.
        Whether this call deleted the Job (False: gone already, or deleted by another sweep in
        between). `deleting`, given the Job as read, records its release once the pods are
        let go and before the Job's delete is sent: a delete whose reply is lost, or a stop
        after it, never loses that record (a delete that fails leaves the Job, released, for
        the next sweep, whose record is written once)."""

    def earlier(self, item: str, dispatch: int) -> list[str]:
        """The names of the Jobs labelled with the item whose dispatch is below `dispatch`."""

    def lane(self) -> list[tuple[str, str]]:
        """Every Job carrying the item label (`ITEM_LABEL`), whatever its item or state: each
        one's name and item label. What the lane-wide sweep (`Launcher.sweep_lane`) reads."""

    def secret_tokens(self, name: str) -> list[str]:
        """The tokens the Job's own per-job secret holds: its token and the ones a refresh
        replaced. None when there is no such Secret or the Job does not own the one there."""

    def revoke_secret(self, name: str, revoke: Callable[[str], None] | None) -> None:
        """Revoke (`revoke`) every token the Job's own per-job secret holds, then delete it,
        only as the version read: a token written in between is read and revoked before the
        Secret goes, so none it ever held outlives this call live."""

    def stale_secret(self, name: str) -> None:
        """Mark the token of the per-job secret, if the secret exists, as due for a refresh."""

    def secret_minted(self, name: str) -> str | None:
        """The mint stamp of the Secret (empty when it has none), from its metadata only; or
        nothing when no Secret has the name."""

    def refresh_secret(self, name: str, token: str, stamp: str) -> bool:
        """Replace the token of the per-job secret, if the secret exists, keeping the token it
        replaced among the replaced ones (`REPLACED_KEY`). Whether it was written."""

    def logs(
        self, name: str, since: Mapping[str, int], limit: int, pod: str | None = None
    ) -> dict[str, str] | None:
        """The log of each container of the Job's pod (`pod`, by name; unnamed, its latest)
        that has started, by container name:
        each line led by the RFC 3339 time it was printed and a space, from `since[container]`
        seconds ago (all of it when the container is not named), at most `limit` bytes of it
        (the first ones). None when the Job has no pod (it is gone, or its pod is)."""


def _owned(found: Mapping[str, Any], name: str) -> bool:
    """Whether the object is the Job `name`'s own (it names the Job its owner)."""
    owners = (found.get("metadata") or {}).get("ownerReferences") or ()
    return any(o.get("kind") == "Job" and o.get("name") == name for o in owners)


def _decoded(value: Any) -> str:
    """A Secret's `data` value (base64), as text; empty when there is none."""
    if not isinstance(value, str):
        return ""
    try:
        return base64.b64decode(value).decode()
    except (ValueError, UnicodeDecodeError):
        return ""


def result_line(message: str) -> str:
    """Push's result in its termination message: the whole message, or, when its first line is
    the credential-use record its agent's start made it write (`agent-started`), the last line
    after it, which push appends its report as and never writes over the record with."""
    lines = message.split("\n")
    return lines[-1] if len(lines) > 1 else message


def _never_starts(pod: Mapping[str, Any]) -> bool:
    """A pod bound to no node, in no phase past Pending, none of whose containers started."""
    held = pod.get("status") or {}
    began = any(
        (made.get("state") or {}).get("running") is not None
        or (made.get("state") or {}).get("terminated") is not None
        for made in [
            *(held.get("initContainerStatuses") or ()),
            *(held.get("containerStatuses") or ()),
        ]
    )
    bound = (pod.get("spec") or {}).get("nodeName")
    return not bound and not began and held.get("phase") in (None, "Pending")


def _pod_final(pod: Mapping[str, Any]) -> bool:
    """Whether every container of the pod has its final result, read from the pod as it is
    now: it will never start, or its phase has ended (Succeeded or Failed, which never goes
    back) and no container of it, init or application, is running or unaccounted for. Each
    container the pod's spec names has a terminated status; one still waiting is final only
    in a pod an init container failed in (a failed clone): nothing after it ever starts."""
    if _never_starts(pod):
        return True
    status = pod.get("status") or {}
    if status.get("phase") not in ("Succeeded", "Failed"):
        return False
    inits = list(status.get("initContainerStatuses") or ())
    apps = list(status.get("containerStatuses") or ())
    states = {str(c.get("name")): (c.get("state") or {}) for c in [*inits, *apps]}
    if any(state.get("running") is not None for state in states.values()):
        return False
    failed_init = any(
        isinstance(t := (c.get("state") or {}).get("terminated"), Mapping)
        and t.get("exitCode") != 0
        for c in inits
    )
    spec = pod.get("spec") or {}
    named = [
        str(c.get("name"))
        for c in [*(spec.get("initContainers") or ()), *(spec.get("containers") or ())]
    ] or list(states)
    if not named:
        return False  # no container accounted for: no evidence that none will run
    for name in named:
        state = states.get(name)
        if isinstance((state or {}).get("terminated"), Mapping):
            continue
        if not failed_init:
            return False  # missing, waiting or unknown in a pod nothing stopped: not final
    return True


def _reports(message: str) -> bool:
    """Whether push's line is a report (a JSON object naming an outcome)."""
    try:
        said = json.loads(result_line(message))
    except ValueError:
        return False
    return isinstance(said, dict) and isinstance(said.get("outcome"), str)


def _digest(text: str) -> str:
    """The digest a Job carries of the brief it was made for (`BRIEF_DIGEST`)."""
    return hashlib.sha256(text.encode()).hexdigest()


def _held_stay(labels: Mapping[str, Any], stay: tuple[str, int | str] | None) -> tuple[str, str]:
    """The stay a launch is made under, as the caller holds it: `stay` (its item label and
    dispatch), or else the item and dispatch labels of the manifest the caller made for it.
    Neither, or a manifest labelled for another stay than `stay`: nothing is launched."""
    if stay is None:
        item, dispatch = labels.get(ITEM_LABEL), labels.get(DISPATCH_LABEL)
        if item is None or dispatch is None:
            raise JobsError("not launched: no stay is held for it (no item or dispatch label)")
        return str(item), str(dispatch)
    held = (str(stay[0]), str(stay[1]))
    for label, value in zip((ITEM_LABEL, DISPATCH_LABEL), held, strict=True):
        if label in labels and str(labels[label]) != value:
            raise JobsError(f"not launched: its {label} is not the held stay's")
    return held


def _holds(still: Callable[[], bool] | None) -> bool:
    """Whether the stay a publication is made for is open and held now (`still`): no answer
    (its hold's connection lost, so the stay may have closed since) is not held."""
    if still is None:
        return True
    try:
        return bool(still())
    except Exception:
        return False


def _legacy(job: Mapping[str, Any]) -> bool:
    """A Job made by a release before Jobs were made suspended and bound to their brief: no
    `BRIEF_DIGEST`, never suspended. Its brief was made after it, owned by it and rendered from
    it, as a retry renders it now (`KubeJobs.launch`); it runs as it was made."""
    meta = job.get("metadata") or {}
    suspended = (job.get("spec") or {}).get("suspend")
    return BRIEF_DIGEST not in (meta.get("annotations") or {}) and not suspended


def _release_record(job: Mapping[str, Any]) -> dict[str, Any] | None:
    """The Job's release record (`RELEASED`), None when it has none or one not well formed."""
    text = ((job.get("metadata") or {}).get("annotations") or {}).get(RELEASED)
    if not isinstance(text, str):
        return None
    try:
        record = json.loads(text)
    except ValueError:
        return None
    if not isinstance(record, dict) or not isinstance(record.get("pods"), list):
        return None
    return record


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

    def in_namespace(self, namespace: str) -> KubeJobs:
        """The same client (server, credentials, TLS) on another namespace."""
        return KubeJobs(
            self.base_url, namespace, token=self.token, context=self.context, timeout=self._timeout
        )

    @classmethod
    def in_cluster(
        cls,
        namespace: str | None = None,
        *,
        root: pathlib.Path = IN_CLUSTER,
        environ: Mapping[str, str] = os.environ,
        timeout: float = 15.0,
    ) -> KubeJobs:
        """The client a pod gets from its service account (the files under `root`)."""
        host, port = environ["KUBERNETES_SERVICE_HOST"], environ["KUBERNETES_SERVICE_PORT"]
        host = f"[{host}]" if ":" in host else host
        return cls(
            f"https://{host}:{port}",
            namespace or (root / "namespace").read_text().strip(),
            token=lambda: (root / "token").read_text().strip(),
            context=ssl.create_default_context(cafile=str(root / "ca.crt")),
            timeout=timeout,
        )

    def _call(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
        *,
        absent: int | tuple[int, ...] | None = None,
        accept: str = "application/json",
        content: str = "application/json",
    ) -> dict[str, Any] | None:
        """One request. The status `absent` (404 on a read, 409 on a create) answers nothing."""
        raw = self._raw(method, path, body, absent=absent, accept=accept, content=content)
        if raw is None:
            return None
        what = f"{method} {path.split('?')[0]}"
        try:
            answer = json.loads(raw)
        except ValueError:
            raise JobsError(f"{what} failed: ValueError") from None
        if not isinstance(answer, dict):
            raise JobsError(f"{what} answered something that is not an object")
        return answer

    def _raw(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
        *,
        absent: int | tuple[int, ...] | None = None,
        accept: str = "application/json",
        content: str = "application/json",
    ) -> bytes | None:
        """One request, its answer's bytes; the status `absent` answers nothing."""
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
                return bytes(response.read())
        except urllib.error.HTTPError as error:
            with error:
                if error.code in (absent if isinstance(absent, tuple) else (absent,)):
                    return None
                failed = Answered if 400 <= error.code < 500 else JobsError
                raise failed(f"{what} answered {error.code} {error.reason}") from None
        except (OSError, ValueError) as error:
            raise JobsError(f"{what} failed: {type(error).__name__}") from None

    def _labelled(self, path: str, label: str, value: str) -> Any:
        """The objects listed at `path` that carry the label with that value."""
        selector = urllib.parse.quote(f"{label}={value}")
        return (self._call("GET", f"{path}?labelSelector={selector}") or {}).get("items") or ()

    def launch(
        self,
        job: Mapping[str, Any],
        *,
        brief: Any,
        token: Callable[[], str],
        stamp: str,
        credential: Callable[[Mapping[str, Any]], Mapping[str, bytes] | None] | None = None,
        history: str | None = None,
        still: Callable[[], bool] | None = None,
        stay: tuple[str, int | str] | None = None,
    ) -> bool:
        name = job["metadata"]["name"]
        labels = dict(job["metadata"].get("labels") or {})
        # The stay the caller holds (its item label and dispatch), never read off a Job that is
        # there: the Job is published only when it carries exactly these (`_publish`).
        held_stay = _held_stay(labels, stay)
        labels[ITEM_LABEL], labels[DISPATCH_LABEL] = held_stay
        # Under the hold of the exact open stay (the caller holds it across this call: the
        # kernel share-locks the item's row). A stay closed before it makes no Job, no brief.
        if not _holds(still):
            return False
        # The Job that is there for this name first: a retry (after a lost reply, a died
        # launch) brings back what that Job was made for, never what this call proposes.
        current = self.get(name)
        created: dict[str, Any] | None = None
        if current is None:
            text = brief(job) if callable(brief) else brief
            # Bound to its brief: published only while an owned brief holds this text.
            meta = {**job["metadata"], "labels": labels}
            annotations = {**(meta.get("annotations") or {}), BRIEF_DIGEST: _digest(text)}
            # Bound to its stay: published only under the hold of that exact stay.
            annotations[STAY_VERSION] = held_stay[1]
            meta["annotations"] = annotations
            # Made suspended, before its brief: its controller makes no pod until it is
            # published (`_publish`), so a Job whose stay closed before that never starts, and
            # its release reads it as one whose pod never started (no pod, suspended).
            spec = {**job["spec"], "suspend": True}
            made = {**job, "metadata": meta, "spec": spec}
            created = self._call("POST", f"{self._batch}/jobs", made, absent=409)
            current = created or self.get(name)
            if current is None:
                return created is not None  # gone again: nothing is put back
        if created is None:
            # Found, not made here: its brief is rendered from that Job's own choice (its
            # credential, its layer), and only when it is the one that Job was made for (R2):
            # another choice's brief is never written for it.
            text = brief(current) if callable(brief) else brief
            wanted = ((current.get("metadata") or {}).get("annotations") or {}).get(BRIEF_DIGEST)
            if _phase(current) == RUNNING and not _legacy(current) and _digest(text) != wanted:
                raise JobsError(f"{name} not briefed: its brief is not the one it was made for")
        # What follows is owned by the uid read here: the Job that is there now.
        owner = {"apiVersion": "batch/v1", "kind": "Job", "name": name}
        owner |= {"uid": current["metadata"]["uid"], "controller": True, "blockOwnerDeletion": True}
        if _phase(current) != RUNNING:
            return created is not None  # ended: nothing is put back
        # Its brief, owned by it (deleted with it). A Kubernetes create cannot be conditional
        # on the stay's version, so the brief need not be: one that lands after the stay
        # closed is inert (its Job is marked stay-closed, never published: `_publish`), and
        # goes with its Job when that is collected. Never deleted here: a pod may mount it.
        self._brief(name, labels, text, owner)
        metadata = {"name": name, "labels": labels, "ownerReferences": [owner]}
        if self.secret_minted(name) is None:
            secret: dict[str, Any] = {"apiVersion": "v1", "kind": "Secret", "type": "Opaque"}
            secret["metadata"] = {**metadata, "annotations": {MINTED: stamp}}
            secret["stringData"] = {TOKEN_KEY: token()}
            self._call("POST", f"{self._core}/secrets", secret, absent=409)
        files = credential(current) if credential is not None else None
        held = f"{name}-credential"
        path = f"{self._core}/secrets/{held}"
        if files and self._call("GET", path, absent=404, accept=METADATA_ONLY) is None:
            # The value the Job was chosen on, copied (R3: a pod cannot read the credentials
            # namespace, and the Job must run on that value, never on one written since):
            # immutable, owned by the Job (deleted with it), labelled a credential Secret (R1).
            copy: dict[str, Any] = {"apiVersion": "v1", "kind": "Secret", "type": "Opaque"}
            copy["immutable"] = True
            copy["metadata"] = {
                "name": held,
                "labels": {**labels, CREDENTIAL_LABEL: "true"},
                "ownerReferences": [owner],
            }
            copy["data"] = {k: base64.b64encode(v).decode() for k, v in files.items()}
            self._call("POST", f"{self._core}/secrets", copy, absent=409, accept=METADATA_ONLY)
        if history is not None:
            # The rounds the brief was made with, for a failover in place to brief its Job
            # with again: in a Secret of their own (up to 1 MiB), owned by the Job and mounted
            # by none of its containers, never on its annotations (256 KiB, all of them).
            kept: dict[str, Any] = {"apiVersion": "v1", "kind": "Secret", "type": "Opaque"}
            kept["immutable"] = True
            kept["metadata"] = {**metadata, "name": f"{name}-history"}
            kept["stringData"] = {HISTORY_KEY: history}
            try:
                self._call("POST", f"{self._core}/secrets", kept, absent=409, accept=METADATA_ONLY)
            except JobsError:
                # Not needed to start: its rounds are read back from the brief (`history`).
                # The Job is published all the same, and the failure is raised after.
                self._publish(current, still, held_stay)
                raise
        self._publish(current, still, held_stay)
        return created is not None

    def _brief(
        self, name: str, labels: Mapping[str, str], text: str, owner: Mapping[str, Any]
    ) -> None:
        """Create the Job `name`'s brief ConfigMap, owned by the Job `owner` (`launch`). One
        there already is kept as it is (a pod may have mounted it): no Job is published on a
        brief that is not its own, as made for it (`_publish`)."""
        config: dict[str, Any] = {"apiVersion": "v1", "kind": "ConfigMap"}
        config["metadata"] = {"name": name, "labels": dict(labels), "ownerReferences": [owner]}
        path = f"{self._core}/configmaps"
        self._call("POST", path, {**config, "data": {BRIEF_KEY: text}}, absent=409)

    def close_stay(self, item: str, dispatch: int) -> None:
        """Mark every Job of the item's stay of `dispatch` (labelled with `item`, its item
        label, and the dispatch) as of a closed stay (`STAY_CLOSED`), before that stay's close
        commits: the write moves each Job's resourceVersion, so a publication made as a version
        read before it fails 409, and one read after it refuses. Raises when a write fails:
        then the stay does not close (its close is retried)."""
        for job in self._labelled(f"{self._batch}/jobs", ITEM_LABEL, item):
            meta = job.get("metadata") or {}
            if str((meta.get("labels") or {}).get(DISPATCH_LABEL, "")) != str(dispatch):
                continue
            if (meta.get("annotations") or {}).get(STAY_CLOSED) == str(dispatch):
                continue  # marked already (a retried close): its version moved then
            path = f"{self._batch}/jobs/{meta.get('name')}"
            mark = {"metadata": {"annotations": {STAY_CLOSED: str(dispatch)}}}
            self._call("PATCH", path, mark, absent=404, content=MERGE_PATCH)

    def _publish(
        self,
        current: Mapping[str, Any],
        still: Callable[[], bool] | None,
        stay: tuple[str, str],
    ) -> None:
        """Let the Job `current` (as read, with its brief and secrets in place) make its pod:
        take its suspension off, as the version read and only while `still()` says the stay
        it was launched for is open and held (the caller holds it across this call), so no
        Job starts after its stay closed, on a first launch or a retry. A Job already running
        (published, or made before Jobs were made suspended) is left as it is."""
        meta = current.get("metadata") or {}
        name, uid = str(meta.get("name")), meta.get("uid")
        path = f"{self._batch}/jobs/{name}"
        for _ in range(SWEEPS):
            # Read again (its controller writes its status, which moves its version): the
            # same uid, still suspended, still running, or nothing is done.
            job = self.get(name)
            held = (job or {}).get("metadata") or {}
            if job is None or held.get("uid") != uid or _phase(job) != RUNNING:
                return  # gone, made again by another, or ended: nothing to start
            if _release_record(job) is not None:
                return  # being released (suspended by `_release`): never started again
            # Its own brief, as made for it, or it is not published, and a retry that finds it
            # published already says so: the brief exists, is owned by this Job (its uid), and
            # holds the text the Job carries the digest of (`BRIEF_DIGEST`). A Job is never
            # started, or left to run as briefed, on another choice's brief (R2).
            if not _legacy(job):
                self._check_brief(name, uid, held)
            if not (job.get("spec") or {}).get("suspend"):
                return  # published already (a retry after a lost reply), or never suspended
            annotations = held.get("annotations") or {}
            if STAY_CLOSED in annotations:
                return  # its stay closed: it stays suspended, and is released as never started
            # Of the stay the caller holds, as `close_stay` selects it (its item label and its
            # dispatch label) and as it was made for (its stay-version): each present and equal
            # to the held stay's, or it is never started here. A Job missing one, or of another
            # dispatch, could be passed over by that stay's close, so its publication would not
            # be fenced by it.
            marks = held.get("labels") or {}
            found = (
                marks.get(ITEM_LABEL),
                marks.get(DISPATCH_LABEL),
                annotations.get(STAY_VERSION),
            )
            if tuple(None if v is None else str(v) for v in found) != (*stay, stay[1]):
                raise JobsError(f"{name} not published: it was not made for the stay held")
            if not _holds(still):
                return  # its stay closed: it stays suspended, and is released as never started
            patch = {"metadata": {"resourceVersion": held.get("resourceVersion")}}
            patch["spec"] = {"suspend": False}
            try:
                done = self._call("PATCH", path, patch, absent=(404, 409), content=MERGE_PATCH)
            except JobsError:
                # No answer (a timeout, a lost reply, a 5xx): the request may still be pending
                # at the API server, to commit later, after the stay closed. Fenced at commit:
                self._fence(path, still)
                raise
            if done:
                # Committed. Never suspended again here, whatever the hold says now: its pod may
                # already run, and a suspension would end it before its results are collected
                # (R4). A Job that may have started is collected under the normal rules.
                return
        raise JobsError(f"PATCH {path} failed: its version kept moving")

    def _check_brief(self, name: str, uid: Any, meta: Mapping[str, Any]) -> None:
        """Raise unless the Job `name` (of `uid`, its metadata `meta`) has its brief: there,
        owned by that uid, holding the text whose digest the Job was made with."""
        wanted = (meta.get("annotations") or {}).get(BRIEF_DIGEST)
        config = self._call("GET", f"{self._core}/configmaps/{name}", absent=404)
        owners = ((config or {}).get("metadata") or {}).get("ownerReferences") or ()
        text = ((config or {}).get("data") or {}).get(BRIEF_KEY)
        if (
            not wanted
            or not isinstance(text, str)
            or _digest(text) != wanted
            or not any(o.get("kind") == "Job" and o.get("uid") == uid for o in owners)
        ):
            raise JobsError(f"{name} not published: its brief is not the one it was made for")

    def _fence(self, path: str, still: Callable[[], bool] | None) -> None:
        """After a publication of the Job at `path` that had no answer: a write that moves the
        Job's version (an annotation no other write sets, a new value each time), so that the
        publication, made as the version read, can never commit after it (409 at the API
        server), whenever it lands. One that committed before it is never suspended again
        (its pod may run: R4); that Job is collected under the normal rules."""
        value = base64.b32encode(os.urandom(10)).decode().lower()
        fence = {"metadata": {"annotations": {FENCED: value}}}
        self._call("PATCH", path, fence, absent=404, content=MERGE_PATCH)

    def get(self, name: str) -> Mapping[str, Any] | None:
        return self._call("GET", f"{self._batch}/jobs/{name}", absent=404)

    def history(self, name: str) -> str | None:
        found = self._call("GET", f"{self._core}/secrets/{name}-history", absent=404)
        if found is not None:
            if not _owned(found, name):
                return None
            return _decoded((found.get("data") or {}).get(HISTORY_KEY)) or None
        # No Secret: its write failed after the Job was made (a launch writes it last). The
        # brief the Job runs on was made with the same rounds, and its ConfigMap is written
        # before that Secret: they are read back from there.
        config = self._call("GET", f"{self._core}/configmaps/{name}", absent=404)
        if config is None or not _owned(config, name):
            return None
        try:
            held = json.loads((config.get("data") or {}).get(BRIEF_KEY) or "{}")
        except ValueError:
            return None
        rounds = held.get("history") if isinstance(held, dict) else None
        return None if rounds is None else json.dumps(rounds, ensure_ascii=False)

    def status(self, name: str) -> JobStatus | None:
        return self._status(name, containers=False)

    def results(self, name: str) -> JobStatus | None:
        """The Job's status with what each of its pod's containers that has ended wrote,
        whatever its Job-level condition says (one still running reads them too): what a later
        dispatch collects of an earlier Job before deleting it."""
        return self._status(name, containers=True)

    def _status(self, name: str, *, containers: bool) -> JobStatus | None:
        job = self.get(name)
        if job is None:
            return None
        phase = _phase(job)
        if phase == RUNNING and not containers:
            return JobStatus(RUNNING)
        # This Job's own pods (a pod of an earlier Job of the same name is not), the one that
        # succeeded first: the report is read from it.
        uid = (job.get("metadata") or {}).get("uid")
        pods = [
            pod
            for pod in self._labelled(f"{self._core}/pods", JOB_LABEL, name)
            if uid is None
            or any(
                o.get("uid") == uid
                for o in (pod.get("metadata") or {}).get("ownerReferences") or ()
            )
        ]
        pods.sort(key=lambda pod: (pod.get("status") or {}).get("phase") != "Succeeded")
        message, live = "", []
        exits: dict[str, int] = {}
        messages: dict[str, str] = {}
        # Only pods that have ended (Succeeded or Failed: a phase that never goes back) have
        # every container's final result; an empty, pending or stale status is no evidence that
        # none started or will. The one exception is a pod that will never start: read after its
        # per-job secret was deleted (`Launcher.sweep` does that first), it was bound to no node
        # (`spec.nodeName`, set once by the scheduler), so no kubelet mounted that secret, which
        # every container needs, and none ever can. A pod that never starts otherwise ends when
        # the Job's deadline does, which removes it: then the Job has ended with no pod.
        never = [pod for pod in pods if _never_starts(pod)]
        # No pod listed is final only for a Job whose pods are held until collected
        # (`COLLECT_FINALIZER`): then it never had one. Of any other Job (one made before pods
        # were held) a pod may have been removed with its results unread: never final.
        template = ((job.get("spec") or {}).get("template") or {}).get("metadata") or {}
        held = COLLECT_FINALIZER in (template.get("finalizers") or ())
        # A Job made suspended for its stay (its stay-version: every Job `launch` makes) and
        # still suspended: its controller has made no pod unless it was published, and any pod
        # it made is counted (`counted`, below). Read as one whose pods are held, whatever its
        # template says (a probe made before probes held theirs), whatever marks it carries:
        # whether its stay is closed is read in PostgreSQL by its release
        # (`Launcher.release`), which keeps it while that stay is open.
        notes = (job.get("metadata") or {}).get("annotations") or {}
        unpublished = bool((job.get("spec") or {}).get("suspend")) and phase == RUNNING
        held = held or (unpublished and STAY_VERSION in notes)
        # A container still running (or not yet terminated, an init container too) is not
        # final, whatever the pod's phase says: each pod is read with its containers' own
        # states, fresh (`_pod_final`).
        # Suspended, its controller makes no pod; a held Job is suspended here only once its
        # every pod will never start (`_release`), and those are let go only as such: with none
        # left it never had one that started, though its delete was refused after (R4).
        quiet = phase != RUNNING or bool((job.get("spec") or {}).get("suspend"))
        # Its release record (`RELEASED`): its pods were collected, then let go. With every pod
        # still listed one the record names (let go, its finalizer off, not yet removed) or none
        # left, its release was interrupted before the delete: final, to be deleted.
        record = _release_record(job)
        recorded = {str(u) for u in (record or {}).get("pods") or ()}
        listed = {str((pod.get("metadata") or {}).get("uid")) for pod in pods}
        # Held, ended, no pod and no record: it never had a pod only when its controller counted
        # none (no pod active, succeeded or failed: one it made and lost is always counted).
        # Any count is a pod let go with no record of its collection (by hand, or a kernel
        # before the record): the Job is kept, never deleted on what was not proven collected
        # (R4). A failed count is no proof that the pod never started.
        counts = job.get("status") or {}
        # A pod terminating (`status.terminating`) has started too: its Job is kept, and not
        # ended (its log open) until that pod's end is counted.
        counted = any(counts.get(key) for key in ("active", "terminating", "succeeded", "failed"))
        uncounted = counts.get("uncountedTerminatedPods") or {}
        counted = counted or any(uncounted.get(key) for key in ("succeeded", "failed"))
        released = quiet and held and record is not None and listed <= recorded
        # A record naming no pod is one a release wrote as it began (`_release`, suspending a
        # Job none of whose pods was ever counted): it proves nothing of a pod counted since.
        released = released and (bool(recorded) or not counted)
        bare = not pods and quiet and held and record is None and not counted
        # Counted: none listed is left to read, and none proven collected (`lost`).
        lost = not pods and quiet and held and record is None and counted
        lost = lost and not counts.get("terminating")
        final = released or bare or lost or (bool(pods) and all(_pod_final(pod) for pod in pods))
        # Every pod of the Job is read and kept by pod (`pods`); the summary takes, for each
        # container, the first pod's that wrote something, and for push the first report.
        read: list[PodResult] = []
        inits: set[str] = set()  # kept by pod, never in the Job's summary
        for pod in pods:
            status = pod.get("status") or {}
            meta = pod.get("metadata") or {}
            said: dict[str, str] = {}
            codes: dict[str, int] = {}
            inits |= {str(c.get("name")) for c in status.get("initContainerStatuses") or ()}
            for container in [
                *(status.get("initContainerStatuses") or ()),
                *(status.get("containerStatuses") or ()),
            ]:
                cname = str(container.get("name"))
                running = (container.get("state") or {}).get("running") is not None
                if running and cname not in live:
                    live.append(cname)
                terminated = (container.get("state") or {}).get("terminated")
                if not isinstance(terminated, Mapping):
                    continue
                if type(code := terminated.get("exitCode")) is int:
                    codes[cname] = code
                said[cname] = str(terminated.get("message") or "")
            read.append(
                PodResult(
                    str(meta.get("name") or ""),
                    meta.get("uid"),
                    meta.get("resourceVersion"),
                    said,
                    codes,
                    _pod_final(pod),
                    str(status.get("phase") or ""),
                )
            )
        for result in read:
            for cname, text in result.messages.items():
                if cname in inits:
                    continue
                if cname not in messages or (not messages[cname] and text):
                    messages[cname] = text
                    if cname in result.exits:
                        exits[cname] = result.exits[cname]
                    elif cname in exits:
                        del exits[cname]
        # The Job's outcome is its succeeded pod's alone (a failed replica's report is kept by
        # pod, for the audit, and never stands in for it); with none, the first that reported.
        succeeded = [r for r in read if r.phase == "Succeeded"]
        reporting = succeeded[:1] or [
            r for r in read if _reports(r.messages.get(RESULT_CONTAINER, ""))
        ]
        if succeeded and RESULT_CONTAINER not in reporting[0].messages:
            messages.pop(RESULT_CONTAINER, None)
            exits.pop(RESULT_CONTAINER, None)
            reporting = []
        if reporting:  # push's report, from the pod that wrote one, with that pod's exit
            messages[RESULT_CONTAINER] = reporting[0].messages[RESULT_CONTAINER]
            if RESULT_CONTAINER in reporting[0].exits:
                exits[RESULT_CONTAINER] = reporting[0].exits[RESULT_CONTAINER]
        if RESULT_CONTAINER in messages:
            message = result_line(messages[RESULT_CONTAINER])
        failed = [
            str(c.get("reason") or "")
            for c in (job.get("status") or {}).get("conditions") or ()
            if c.get("type") == "Failed" and c.get("status") == "True"
        ]
        reason = (failed or [""])[0]
        # Its pod never starts, or it ended with no pod while its pods are held: it never had
        # one (the one exception, recorded as such by `Launcher._collect`).
        unstarted = (
            bool((record or {}).get("unstarted"))
            if released
            else (bool(pods) and len(never) == len(pods)) or bare
        )
        return JobStatus(
            phase,
            message,
            exits,
            reason,
            messages,
            tuple(live),
            final,
            unstarted,
            tuple(read),
            released,
            lost,
        )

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

    def delete_collected(
        self,
        name: str,
        collected: JobStatus,
        *,
        deleting: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> bool:
        """Delete the Job with everything it made, once its pods are let go: only the pod
        versions `collected` read (`results`), each final, are; any other pod listed now (a
        replacement, one changed since the read, one whose container still runs) refuses the
        whole delete (`Uncollected`), and the Job is kept, to be collected again. There is no
        other delete of a Job: what was collected is always given (R4). Whether this call
        deleted the Job: a sweep that finds it gone, or loses the delete to another, did not."""
        # The secret first and by name: it must not outlive a failed delete of the Job, nor
        # wait for the cluster's garbage collector. Until the Job's pods are let go, a failure
        # (a fresh read, a list, a patch) is collection not established: `Uncollected`, kept
        # and read again; only a refused delete after that is a `JobsError` of its own.
        try:
            self.delete_secret(name)
            job = self._release(name, collected)
        except Uncollected:
            raise
        except JobsError as error:
            raise Uncollected(f"{name} not let go, kept: {error}") from error
        # Its brief before the Job, and the Job's delete the last request: a failure of any
        # cleanup leaves the Job, with its release record, for the next sweep to finish and
        # record, never a Job gone with its release unrecorded.
        self._delete(f"{self._core}/configmaps/{name}")
        if job is None:  # only the Job read, never one made again under its name
            return False
        if deleting is not None:
            # Its record (an audit) before the delete request, never after: a delete whose
            # reply is lost, or a process stopped after it, leaves no Job to record it from.
            # A delete that fails after it leaves the Job, released, for the next sweep.
            deleting(job)
        uid = (job.get("metadata") or {}).get("uid")
        options = {"propagationPolicy": "Background", "preconditions": {"uid": uid}}
        path = f"{self._batch}/jobs/{name}"
        return self._call("DELETE", path, options, absent=(404, 409)) is not None

    def _release(self, name: str, collected: JobStatus) -> Mapping[str, Any] | None:
        """Let the Job's pods go (`COLLECT_FINALIZER` taken off, each as the version read),
        only once its controller can add no pod and every pod listed after that was collected
        as that version. The Job, read fresh here, has ended (its Complete or Failed condition:
        its controller makes no pod after it); a Job still active is let go only when its every
        pod will never start (the one exception), and then only once it is suspended, so its
        controller makes none in between. Answers the Job as read (its uid is the delete's
        precondition), None when it is gone. Called only by `delete_collected`."""
        job = self.get(name)
        suspended = False
        # Gone: no controller adds a pod; any left of it is let go only as below.
        if job is not None and _phase(job) == RUNNING:
            if not collected.unstarted:
                raise Uncollected(
                    f"DELETE {self._batch}/jobs/{name} refused: it is still active, its"
                    " controller can add pods (kept)"
                )
            # Observed with no pod (suspended, `bare`) but published since: its controller may
            # have read it and make a pod after any list here, so it is never claimed as never
            # started; it is kept and collected under the normal rules. Only a Job still
            # suspended now (never published: nothing suspends a published Job again) is.
            if not collected.pods and not (job.get("spec") or {}).get("suspend"):
                raise Uncollected(
                    f"DELETE {self._batch}/jobs/{name} refused: it was published, its"
                    " controller can add pods (kept)"
                )
            # The one exception: suspended first, so no pod is made after the list below, and
            # its release recorded in the same write (as the version read), so it always moves
            # the Job's version: a publication (`_publish`) read before it is refused at commit
            # (409, its version is gone), and one read after it finds the record and publishes
            # nothing. A publication that committed first moves the version, so this write is
            # refused, and the Job, published, is kept and collected under the normal rules.
            meta = job.get("metadata") or {}
            previous = _release_record(job) or {}
            began = {
                "pods": sorted(str(u) for u in previous.get("pods") or ()),
                "unstarted": bool(previous.get("unstarted", True)),
            }
            patch = {
                "metadata": {
                    "annotations": {RELEASED: json.dumps(began, separators=(",", ":"))},
                    "resourceVersion": meta.get("resourceVersion"),
                }
            }
            patch["spec"] = {"suspend": True}
            path = f"{self._batch}/jobs/{name}"
            try:
                job = self._call("PATCH", path, patch, absent=404, content=MERGE_PATCH)
            except JobsError as error:
                raise Uncollected(f"{name} changed while its release began (kept)") from error
            if job is None:
                raise Uncollected(f"{name} is gone before its release was recorded (kept)")
            suspended = True
        pods = list(self._labelled(f"{self._core}/pods", JOB_LABEL, name))
        taken = {(pod.uid, pod.version) for pod in collected.pods if pod.final}
        # The pods an earlier release collected and let go (its `RELEASED` record).
        recorded = {str(u) for u in (_release_record(job or {}) or {}).get("pods") or ()}
        for pod in pods:
            meta = pod.get("metadata") or {}
            mine = (
                (meta.get("uid"), meta.get("resourceVersion")) in taken
                or (
                    str(meta.get("uid")) in recorded
                    and COLLECT_FINALIZER not in (meta.get("finalizers") or ())
                )
                or (
                    # Suspended, its controller marks its pods for deletion: one that will never
                    # start, as read now, has nothing to collect.
                    suspended and _never_starts(pod)
                )
            )
            if not mine:
                raise Uncollected(
                    f"DELETE {self._batch}/jobs/{name} refused: its pod {meta.get('name')}"
                    " has results not collected (kept)"
                )
        letting = [
            pod
            for pod in pods
            if COLLECT_FINALIZER in ((pod.get("metadata") or {}).get("finalizers") or ())
        ]
        if letting and job is not None:
            # The release record, before the first pod is let go: should the delete not follow
            # (a crash), the next sweep finds the Job with its pods gone and knows from it that
            # they were collected (`RELEASED`). Written as the version read, so a Job changed
            # in between is read again rather than recorded on what was not read.
            previous = _release_record(job) or {}
            uids = sorted(
                {str(u) for u in previous.get("pods") or ()}
                | {str((p.get("metadata") or {}).get("uid")) for p in letting}
            )
            # Let go as never starting when every pod collected will never start (the one
            # exception), whether this sweep suspended the Job or it had ended already; with an
            # earlier record, only when its pods were let go as such too.
            unstarted = bool(collected.unstarted or suspended) and bool(
                previous.get("unstarted", True)
            )
            value = json.dumps({"pods": uids, "unstarted": unstarted}, separators=(",", ":"))
            meta = job.get("metadata") or {}
            patch = {
                "metadata": {
                    "annotations": {RELEASED: value},
                    "resourceVersion": meta.get("resourceVersion"),
                }
            }
            path = f"{self._batch}/jobs/{name}"
            job = self._call("PATCH", path, patch, absent=404, content=MERGE_PATCH)
            if job is None:
                raise Uncollected(f"{name} is gone before its release was recorded (kept)")
        for pod in letting:
            meta = pod.get("metadata") or {}
            held = list(meta.get("finalizers") or ())
            left = [f for f in held if f != COLLECT_FINALIZER]
            patch = {
                "metadata": {
                    "finalizers": left or None,
                    "resourceVersion": meta.get("resourceVersion"),
                }
            }
            path = f"{self._core}/pods/{meta.get('name')}"
            self._call("PATCH", path, patch, absent=404, content=MERGE_PATCH)
        return job

    def lane(self) -> list[tuple[str, str]]:
        found = (
            self._call("GET", f"{self._batch}/jobs?labelSelector={urllib.parse.quote(ITEM_LABEL)}")
            or {}
        )
        return [
            (str(job["metadata"]["name"]), str((job["metadata"].get("labels") or {})[ITEM_LABEL]))
            for job in found.get("items") or ()
            if (job["metadata"].get("labels") or {}).get(ITEM_LABEL)
        ]

    def earlier(self, item: str, dispatch: int) -> list[str]:
        names = []
        for job in self._labelled(f"{self._batch}/jobs", ITEM_LABEL, item):
            number = str((job["metadata"].get("labels") or {}).get(DISPATCH_LABEL, ""))
            if number.isdigit() and int(number) < dispatch:
                names.append(str(job["metadata"]["name"]))
        return names

    def _own_secret(self, name: str) -> dict[str, Any] | None:
        """The Job's own per-job secret with its data; None when gone or not the Job's."""
        found = self._call("GET", f"{self._core}/secrets/{name}", absent=404)
        if found is None:
            return None
        owners = found["metadata"].get("ownerReferences") or ()
        if not any(o.get("kind") == "Job" and o.get("name") == name for o in owners):
            return None
        return found

    def secret_tokens(self, name: str) -> list[str]:
        found = self._own_secret(name)
        if found is None:
            return []
        data = found.get("data") or {}
        held = [_decoded(data.get(TOKEN_KEY)), *_decoded(data.get(REPLACED_KEY)).splitlines()]
        return [token for token in dict.fromkeys(held) if token]

    def revoke_secret(self, name: str, revoke: Callable[[str], None] | None) -> None:
        # The version read is the delete's precondition (with its uid): a refresh written after
        # the read (409) is read again, and its token revoked, before the Secret is deleted.
        path = f"{self._core}/secrets/{name}"
        for _ in range(SWEEPS):
            found = self._own_secret(name)
            if found is None:
                return
            data = found.get("data") or {}
            held = [_decoded(data.get(TOKEN_KEY)), *_decoded(data.get(REPLACED_KEY)).splitlines()]
            for token in dict.fromkeys(each for each in held if each):
                if revoke is not None:
                    revoke(token)
            meta = found["metadata"]
            pre = {"uid": meta["uid"], "resourceVersion": meta.get("resourceVersion")}
            options = {"propagationPolicy": "Background", "preconditions": pre}
            if self._call("DELETE", path, options, absent=(404, 409)) is not None:
                return
        raise JobsError(f"DELETE {path} failed: the Secret kept changing ({SWEEPS} reads)")

    def stale_secret(self, name: str) -> None:
        patch = {"metadata": {"annotations": {MINTED: ""}}}
        path = f"{self._core}/secrets/{name}"
        self._call("PATCH", path, patch, absent=404, accept=METADATA_ONLY, content=MERGE_PATCH)

    def secret_minted(self, name: str) -> str | None:
        found = self._call("GET", f"{self._core}/secrets/{name}", absent=404, accept=METADATA_ONLY)
        if found is None:
            return None
        return str((found["metadata"].get("annotations") or {}).get(MINTED, ""))

    def secret_labels(self, name: str) -> dict[str, str] | None:
        """The labels of the Secret ``name`` in the worker namespace, read as metadata only
        (never a value): what R1's allow-list decides an entry by; None when there is none."""
        found = self._call("GET", f"{self._core}/secrets/{name}", absent=404, accept=METADATA_ONLY)
        if found is None:
            return None
        return dict((found.get("metadata") or {}).get("labels") or {})

    def secret_values(self, name: str) -> dict[str, str] | None:
        """Every key of the Secret ``name`` in the worker namespace, decoded (kernel-side: what
        a lane or template entry would give a Job's agent, read to decide whether it may, R1);
        None when no Secret has the name."""
        found = self._call("GET", f"{self._core}/secrets/{name}", absent=404)
        if found is None:
            return None
        out: dict[str, str] = {}
        for key, value in (found.get("data") or {}).items():
            try:
                out[str(key)] = base64.b64decode(str(value)).decode()
            except (ValueError, UnicodeDecodeError):
                out[str(key)] = "\ufffd"  # not text: never known to hold no credential
        return out

    def refresh_secret(self, name: str, token: str, stamp: str) -> bool:
        # The token replaced stays live at GitHub until it expires: it is kept, so that a later
        # stay of the item revokes it too. The version read is the patch's precondition, so a
        # refresh in between (409) is not lost from the list: the call fails, and is made again.
        found = self._own_secret(name)
        if found is None:
            return False
        data = found.get("data") or {}
        replaced = [*_decoded(data.get(REPLACED_KEY)).splitlines(), _decoded(data.get(TOKEN_KEY))]
        kept = "\n".join(each for each in replaced if each)
        metadata: dict[str, Any] = {"annotations": {MINTED: stamp}}
        if version := found["metadata"].get("resourceVersion"):
            metadata["resourceVersion"] = version
        patch = {"metadata": metadata, "stringData": {TOKEN_KEY: token, REPLACED_KEY: kept}}
        path = f"{self._core}/secrets/{name}"
        done = self._call(
            "PATCH", path, patch, absent=404, accept=METADATA_ONLY, content=MERGE_PATCH
        )
        return done is not None

    def logs(
        self, name: str, since: Mapping[str, int], limit: int, pod: str | None = None
    ) -> dict[str, str] | None:
        pods = sorted(
            self._labelled(f"{self._core}/pods", JOB_LABEL, name),
            key=lambda pod: str((pod.get("metadata") or {}).get("creationTimestamp") or ""),
        )
        if pod is not None:  # that pod of the Job (`JobStatus.pods`), each read on its own
            pods = [each for each in pods if (each.get("metadata") or {}).get("name") == pod]
        if not pods:
            return None
        chosen = pods[-1]  # unnamed: the latest
        spec = chosen.get("spec") or {}
        found: dict[str, str] = {}
        for container in [*(spec.get("initContainers") or ()), *(spec.get("containers") or ())]:
            step = str(container.get("name"))
            query = {"container": step, "timestamps": "true", "limitBytes": str(limit)}
            if step in since:
                query["sinceSeconds"] = str(max(1, int(since[step])))
            path = f"{self._core}/pods/{chosen['metadata']['name']}/log"
            # 400: the container has not started yet. A pod gone meanwhile (404) is an error:
            # its log was not read whole, and the next read finds it gone.
            raw = self._raw(
                "GET", f"{path}?{urllib.parse.urlencode(query)}", absent=400, accept=LOG
            )
            if raw is not None:
                found[step] = raw.decode(errors="replace")
        return found
