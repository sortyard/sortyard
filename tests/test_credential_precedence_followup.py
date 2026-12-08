"""Acceptance (sy-credential-precedence-followup): the four findings #267 left open.

- CASE 1: removing a subscription credential while a Claude sign-in Job of its slot can still
  write (its flow pending, its Job storing, or its flow marked expired by a listing while the
  Job stores) is refused 409; once the Job can no longer write the removal goes through, and a
  late write from that Job neither recreates nor overwrites the slot.
- CASE 2: the store's revision of a slot naming a sign-in flow decides whose the value is,
  whatever the times of other records: another workspace's later sign-in does not take it.
- CASE 3: a pending sign-in's device code (or authorize link) is shown only to a caller with
  the shared-write right: an owner or admin session, not role=member or a viewer.
- CASE 4: a build, fix or review Job gets the credential its stage's resolution recorded and no
  other; a stage resolved to none, or to an unusable pin, launches no Job, and the item says
  why (the reason recorded on the run).

Through the product's entry points: the API over HTTP (bearer tokens and browser sessions),
the kernel service's launcher and the sign-in Job's code, on the strict Kubernetes, GitHub and
Codex fakes.
"""

from __future__ import annotations

import json
import pathlib
import sys
import threading
import time
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from sortyard import principals as p
from sortyard.api.store import audit
from sortyard.lane.jobs import METADATA_ONLY
from sortyard.secrets.kubernetes import KubernetesCredentialStore
from sortyard.services import claude_signin as signin
from sortyard.services.claude_signin import CHANNEL, Channel, SignInError, notes_of, swap
from sortyard.services.sign_in_launcher import SignInLauncher, job_name
from tests.api_harness import OTHER_WS, WS, Api, running_api
from tests.pg import requires_postgres
from tests.test_claude_signin import (
    CLAUDE_SECRET,
    IMAGE,
    KEY,
    START,
    _registered,
    client,
    cluster_of,
    launcher,
    poll,
    run_job,
    until,
)

SYSTEM = {"kind": "system", "id": "test"}


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    yield from running_api()


def _stored(api: Api, name: str) -> bytes | None:
    data = cluster_of(api).get("secret", CLAUDE_SECRET).get("data") or {}
    if f"{name}.{KEY}" not in data:
        return None
    return cluster_of(api).secret_value(CLAUDE_SECRET, f"{name}.{KEY}").encode()


def _expire_by_listing(api: Api, flow: str) -> None:
    """The flow's window passes, and a listing (GET /subscriptions) marks it expired."""
    with psycopg.connect(api.conninfo, autocommit=True) as conn:
        conn.execute(
            "UPDATE sortyard.sign_in_flow SET expires_at = now() - interval '1 minute'"
            " WHERE flow_id = %s",
            (flow,),
        )
    assert api.ws("GET", "/subscriptions", "admin").status == 200
    with psycopg.connect(api.conninfo) as conn:
        row = conn.execute(
            "SELECT state FROM sortyard.sign_in_flow WHERE flow_id = %s", (flow,)
        ).fetchone()
    assert row is not None and row[0] == "expired"


def _signed_in(api: Api, name: str) -> None:
    """A completed Claude sign-in of ``name``: the slot holds the workspace's token."""
    started = api.ws("POST", START, "admin", {"name": name})
    assert started.status == 201, started.body
    flow = started.body["flow_id"]
    launcher(cluster_of(api)).pass_once()
    thread, ended = run_job(cluster_of(api), flow, name)
    until(lambda: poll(api, flow).get("authorize_url"))
    assert api.ws("POST", f"{START}/{flow}", "admin", {"code": "good-code"}).status == 200
    thread.join(timeout=30)
    assert ended == [0]
    assert poll(api, flow)["state"] == "complete"
    launcher(cluster_of(api)).pass_once()


# --- CASE 1 -----------------------------------------------------------------------------------


class _HeldWrite:
    """A sign-in Job's client whose PATCH of the Claude credential Secret is held in flight:
    the request (as sent) is kept, the Job waits until `go`, then its client times out. The
    cluster gets the request only when `land` sends it, late, as it was sent. Every call the
    Job makes on the credential Secret is kept (`calls`): its account may only patch it."""

    def __init__(self, cluster: Any) -> None:
        self.cluster = cluster
        self.arrived, self.go = threading.Event(), threading.Event()
        self.sent: list[tuple[str, Any, dict[str, Any]]] = []
        self.calls: list[str] = []

    def client(self) -> Any:
        from sortyard.lane.jobs import JobsError, KubeJobs

        held = self

        class Held(KubeJobs):
            def _call(self, method: str, path: str, body: Any = None, **kw: Any) -> Any:
                if path.endswith("/secrets/sortyard-credential-byos-claude"):
                    held.calls.append(method)
                if method == "PATCH" and path.endswith("/secrets/sortyard-credential-byos-claude"):
                    held.sent.append((path, body, kw))
                    held.arrived.set()
                    held.go.wait(30)
                    raise JobsError(f"{method} {path} failed: TimeoutError")
                return super()._call(method, path, body, **kw)

        cluster = self.cluster
        return Held(cluster.url, cluster.namespace, token=lambda: cluster.token)

    def land(self) -> Any:
        """The held request reaches the cluster: its answer, None on a conflict (409)."""
        (path, body, kw) = self.sent[-1]
        kw = {**kw, "absent": 409}
        return client(self.cluster)._call("PATCH", path, body, **kw)


def _run_held_job(cluster: Any, held: _HeldWrite, flow: str, name: str) -> Any:
    """The sign-in Job (claude_signin.run) against the fake CLI, on `held`'s client."""
    from sortyard.services import claude_signin
    from tests import fake_claude_cli

    ended: list[Any] = []
    jobs = held.client()

    def job() -> None:
        ended.append(
            claude_signin.run(
                Channel(jobs, flow),
                KubernetesCredentialStore(jobs),
                name,
                [sys.executable, fake_claude_cli.__file__, "setup-token"],
                claude_signin.cli_env({"PATH": "/usr/bin:/bin"}, "/tmp"),
                poll_seconds=0.1,
            )
        )

    thread = threading.Thread(target=job, daemon=True)
    thread.start()
    return thread, ended


def _much_later(cluster: Any) -> Any:
    """The kernel service's launcher a day on: no time stands for a write being settled."""
    later = time.time() + 86400
    return SignInLauncher(client(cluster), IMAGE, "sy-sortyard-sign-in", clock=lambda: later)


def _refused(api: Api, path: str) -> None:
    refused = api.ws("DELETE", path, "admin")
    assert refused.status == 409 and refused.body["reason_code"] == "sign_in_pending", refused.body


def _lands_refused(held: _HeldWrite) -> None:
    """The held write reaches the cluster, however late: the store refuses it (its fence)."""
    from sortyard.lane.jobs import JobsError

    with pytest.raises(JobsError, match="422"):
        held.land()


@requires_postgres
def test_case_1_removal_is_refused_while_a_signin_job_can_write_and_a_late_write_lands_nowhere(
    api: Api,
) -> None:
    """A rotation by a second sign-in whose real Job's credential write is held in flight:
    the removal is refused while the Job holds `storing`. Its client times out and it reports
    the flow failed (its row still pending: nobody polled); its write is fenced on the slot, so
    the removal goes through, and when the held write lands, however late, the store refuses
    it: the slot is not recreated. Signed in again (a later flow), and set again by a pasted
    value, the same late write is refused each time: it overwrites neither. The Job only ever
    patched the credential Secret."""
    cluster = cluster_of(api)
    jobs = client(cluster)
    name, path = "rotating", "/credentials/byos/claude/rotating"
    slot = f"byos/claude/{name}"
    _signed_in(api, name)
    assert _registered(api, slot) == [("workspace", False)]

    started = api.ws("POST", START, "admin", {"name": name})
    assert started.status == 201, started.body
    flow = started.body["flow_id"]
    launcher(cluster).pass_once()
    held = _HeldWrite(cluster)
    thread, ended = _run_held_job(cluster, held, flow, name)
    until(lambda: poll(api, flow).get("authorize_url"))
    assert api.ws("POST", f"{START}/{flow}", "admin", {"code": "good-code"}).status == 200
    assert held.arrived.wait(30), "the Job never wrote the credential"
    # The write is out: the Job holds `storing`, and the removal is refused.
    assert notes_of(cluster.get("secret", CHANNEL))["state"] == "storing"
    _refused(api, path)
    # The Job's client gives up on the write (a timeout: its outcome unknown) and reports the
    # flow failed; the flow's row is still pending. Its write tests the slot's fence.
    held.go.set()
    thread.join(timeout=30)
    assert ended == [1]
    assert notes_of(cluster.get("secret", CHANNEL))["state"] == "failed"
    with psycopg.connect(api.conninfo) as conn:
        row = conn.execute(
            "SELECT state FROM sortyard.sign_in_flow WHERE flow_id = %s", (flow,)
        ).fetchone()
    assert row == ("pending",)
    launcher(cluster).pass_once()  # its pod still runs
    assert api.ws("DELETE", path, "admin").status == 204
    assert _stored(api, name) is None and _registered(api, slot) == []
    # The held write lands late: refused by the store, the slot is not recreated.
    _lands_refused(held)
    assert _stored(api, name) is None and _registered(api, slot) == []
    assert not KubernetesCredentialStore(jobs).describe(slot)["set"]
    listed = api.ws("GET", "/subscriptions", "admin").body
    (claude,) = [i for i in listed["items"] if i["provider"] == "claude"]
    assert name not in [c["name"] for c in claude["credentials"]]
    # Signed in again by a later flow: the late write still lands nowhere, and the later
    # flow's value stays.
    cluster.finish(job_name(flow), "", 1, container="sign-in")
    launcher(cluster).pass_once()
    assert poll(api, flow)["state"] == "failed"
    _signed_in(api, name)
    replaced = _stored(api, name)
    revision = KubernetesCredentialStore(jobs).describe(slot).get("revision")
    assert replaced is not None and revision not in (None, flow)
    _lands_refused(held)
    assert _stored(api, name) == replaced
    assert KubernetesCredentialStore(jobs).describe(slot).get("revision") == revision
    # Set again by a pasted value: the same.
    pasted = {"files": {KEY: "sk-ant-oat01-pasted"}}
    assert api.ws("PUT", path, "admin", pasted).status == 200
    _lands_refused(held)
    assert _stored(api, name) == b"sk-ant-oat01-pasted"
    assert api.ws("DELETE", path, "admin").status == 204
    _lands_refused(held)
    assert _stored(api, name) is None
    # The Job's account may patch the credential Secret, nothing else (the chart's Role).
    assert held.calls and set(held.calls) == {"PATCH"}, held.calls

    # Again, with a real Job that has not claimed `storing` yet when its flow is marked expired:
    # the removal stops it, and it never writes.
    _signed_in(api, name)
    started = api.ws("POST", START, "admin", {"name": name})
    assert started.status == 201, started.body
    flow = started.body["flow_id"]
    launcher(cluster).pass_once()
    thread, ended = run_job(cluster, flow, name)
    until(lambda: poll(api, flow).get("authorize_url"))
    _expire_by_listing(api, flow)
    assert notes_of(cluster.get("secret", CHANNEL))["state"] == "awaiting_code"
    assert api.ws("DELETE", path, "admin").status == 204
    thread.join(timeout=30)
    assert ended == [1]
    # A late write of that Job: it cannot claim `storing`, so it writes nothing.
    with pytest.raises(SignInError):
        Channel(jobs, flow).report("storing", after=("verifying", "awaiting_code"))
    assert _stored(api, name) is None and _registered(api, slot) == []
    listed = api.ws("GET", "/subscriptions", "admin").body
    (claude,) = [i for i in listed["items"] if i["provider"] == "claude"]
    assert name not in [c["name"] for c in claude["credentials"]]
    launcher(cluster).pass_once()


@requires_postgres
def test_case_1_a_stale_admission_or_store_write_landing_late_restores_nothing(
    api: Api,
) -> None:
    """Every write to the slot is fenced (R3), the admission of a sign-in to write it too. The
    kernel service's admission of a flow times out, its request still in flight; the next pass
    never admits it again (the flow fails: its Job was not started), and the next sign-in's
    Job, admitted in turn, has its fenced credential write time out too. Removed (204), then
    signed in again by a later flow, then set by a pasted value: each
    time, the stale admission landing late is refused, so it restores no fence and the Job's
    late write stays refused: the slot is neither recreated nor overwritten. The same for the
    store's other writes (a removal, a pasted value) whose request times out and lands after
    the slot was written since."""
    from sortyard.lane.jobs import JobsError

    cluster = cluster_of(api)
    jobs = client(cluster)
    name, path = "readmitted", "/credentials/byos/claude/readmitted"
    slot = f"byos/claude/{name}"
    _signed_in(api, name)
    started = api.ws("POST", START, "admin", {"name": name})
    assert started.status == 201, started.body
    flow = started.body["flow_id"]
    admission = _HeldWrite(cluster)
    admission.go.set()  # its client gives up at once; the request stays in flight
    with pytest.raises(JobsError):
        SignInLauncher(admission.client(), IMAGE, "sy-sortyard-sign-in").pass_once()
    assert admission.sent, "the kernel service never admitted the flow"
    assert notes_of(cluster.get("secret", CHANNEL))["state"] == "admitting"
    launcher(cluster).pass_once()  # never admitted again: no Job of it, so it fails
    assert poll(api, flow)["state"] == "failed"
    assert job_name(flow) not in cluster.names("job")
    started = api.ws("POST", START, "admin", {"name": name})
    assert started.status == 201, started.body
    flow = started.body["flow_id"]
    launcher(cluster).pass_once()
    held = _HeldWrite(cluster)
    thread, ended = _run_held_job(cluster, held, flow, name)
    until(lambda: poll(api, flow).get("authorize_url"))
    assert api.ws("POST", f"{START}/{flow}", "admin", {"code": "good-code"}).status == 200
    assert held.arrived.wait(30), "the Job never wrote the credential"
    held.go.set()
    thread.join(timeout=30)
    assert ended == [1]
    launcher(cluster).pass_once()
    assert api.ws("DELETE", path, "admin").status == 204
    # The stale admission lands after the removal: refused, the Job's late write with it.
    assert admission.land() is None
    _lands_refused(held)
    assert _stored(api, name) is None and _registered(api, slot) == []
    assert not KubernetesCredentialStore(jobs).describe(slot)["set"]
    # Signed in again by a later flow: the same, the later flow's value stays.
    cluster.finish(job_name(flow), "", 1, container="sign-in")
    launcher(cluster).pass_once()
    assert poll(api, flow)["state"] == "failed"
    _signed_in(api, name)
    replaced = _stored(api, name)
    revision = KubernetesCredentialStore(jobs).describe(slot).get("revision")
    assert replaced is not None and revision not in (None, flow)
    assert admission.land() is None
    _lands_refused(held)
    assert _stored(api, name) == replaced
    assert KubernetesCredentialStore(jobs).describe(slot).get("revision") == revision
    # A removal whose request timed out, landing after a pasted value: refused.
    removal = _HeldWrite(cluster)
    removal.go.set()
    with pytest.raises(Exception, match="TimeoutError"):
        KubernetesCredentialStore(removal.client()).remove(slot)
    pasted = {"files": {KEY: "sk-ant-oat01-pasted"}}
    assert api.ws("PUT", path, "admin", pasted).status == 200
    assert removal.land() is None
    assert admission.land() is None
    _lands_refused(held)
    assert _stored(api, name) == b"sk-ant-oat01-pasted"
    # A pasted value whose request timed out, landing after the removal: refused.
    rewrite = _HeldWrite(cluster)
    rewrite.go.set()
    with pytest.raises(Exception, match="TimeoutError"):
        KubernetesCredentialStore(rewrite.client()).put(slot, {KEY: b"sk-ant-oat01-stale"})
    assert api.ws("DELETE", path, "admin").status == 204
    assert rewrite.land() is None
    _lands_refused(held)
    assert _stored(api, name) is None and _registered(api, slot) == []
    assert not KubernetesCredentialStore(jobs).describe(slot)["set"]


class _LostAnswer:
    """The kernel service's client on which the Job's creation lands but its answer is lost
    (`lose_post`), and whose first read of the sign-in channel is answered with ``stale``
    (`stale`): a pass that read `requested` before another pass claimed the flow."""

    def __init__(self, cluster: Any, *, stale: Any = None, lose_post: bool = False) -> None:
        self.cluster, self.stale, self.lose_post = cluster, stale, lose_post

    def client(self) -> Any:
        from sortyard.lane.jobs import JobsError, KubeJobs

        lost = self

        class Lost(KubeJobs):
            def _call(self, method: str, path: str, body: Any = None, **kw: Any) -> Any:
                if method == "GET" and path.endswith(f"/secrets/{CHANNEL}") and lost.stale:
                    stale, lost.stale = lost.stale, None
                    return stale
                answer = super()._call(method, path, body, **kw)
                if method == "POST" and path.endswith("/jobs") and lost.lose_post:
                    raise JobsError(f"{method} {path} failed: TimeoutError")
                return answer

        cluster = self.cluster
        return Lost(cluster.url, cluster.namespace, token=lambda: cluster.token)


@requires_postgres
def test_case_1_a_flow_is_admitted_once_so_a_retry_never_restores_its_fence(api: Api) -> None:
    """The kernel service creates a flow's Job but loses the answer; another pass read the
    channel's `requested` before that and resumes only after the Job stored its write in
    flight, reported failed and the credential was removed (204). The resumed pass does not
    admit the flow again on the removed slot (only the pass that claimed the flow on the
    channel admits it, once), so the Job's write landing late is refused (R3): the slot is
    not recreated. Then a pasted value and the same again: the value stays."""
    cluster = cluster_of(api)
    jobs = client(cluster)
    name, path = "admitted-once", "/credentials/byos/claude/admitted-once"
    slot = f"byos/claude/{name}"
    _signed_in(api, name)
    started = api.ws("POST", START, "admin", {"name": name})
    assert started.status == 201, started.body
    flow = started.body["flow_id"]
    requested = jobs._call("GET", f"{jobs._core}/secrets/{CHANNEL}", accept=METADATA_ONLY)
    assert notes_of(requested)["state"] == "requested"
    from sortyard.lane.jobs import JobsError

    with pytest.raises(JobsError, match="TimeoutError"):
        SignInLauncher(
            _LostAnswer(cluster, lose_post=True).client(), IMAGE, "sy-sortyard-sign-in"
        ).pass_once()
    assert job_name(flow) in cluster.names("job")
    held = _HeldWrite(cluster)
    thread, ended = _run_held_job(cluster, held, flow, name)
    until(lambda: poll(api, flow).get("authorize_url"))
    assert api.ws("POST", f"{START}/{flow}", "admin", {"code": "good-code"}).status == 200
    assert held.arrived.wait(30), "the Job never wrote the credential"
    held.go.set()
    thread.join(timeout=30)
    assert ended == [1]
    assert api.ws("DELETE", path, "admin").status == 204
    # The pass that read `requested` before resumes now, after the removal.
    resumed = _LostAnswer(cluster, stale=requested)
    SignInLauncher(resumed.client(), IMAGE, "sy-sortyard-sign-in").pass_once()
    _lands_refused(held)
    assert _stored(api, name) is None and _registered(api, slot) == []
    assert not KubernetesCredentialStore(jobs).describe(slot)["set"]
    # The same after a pasted value: the resumed pass admits nothing, the value stays.
    pasted = {"files": {KEY: "sk-ant-oat01-pasted"}}
    assert api.ws("PUT", path, "admin", pasted).status in (200, 201)
    SignInLauncher(
        _LostAnswer(cluster, stale=requested).client(), IMAGE, "sy-sortyard-sign-in"
    ).pass_once()
    _lands_refused(held)
    assert _stored(api, name) == b"sk-ant-oat01-pasted"
    assert poll(api, flow)["state"] == "failed"


def _earlier_image_storing(api: Api, name: str) -> str:
    """A sign-in of ``name`` whose Job runs an earlier image: it claimed the write (`storing`)
    without saying its write is fenced, so its write is a patch the store cannot refuse."""
    cluster = cluster_of(api)
    started = api.ws("POST", START, "admin", {"name": name})
    assert started.status == 201, started.body
    flow = started.body["flow_id"]
    launcher(cluster).pass_once()
    jobs = client(cluster)
    assert swap(jobs, lambda n: n.get("flow") == flow, {"state": "storing"})[0]
    return str(flow)


@requires_postgres
def test_case_1_an_earlier_image_jobs_unfenced_write_holds_the_slot_until_it_is_settled(
    api: Api,
) -> None:
    """A sign-in Job of an earlier image writes by a patch with no fence, which the store cannot
    refuse. One that ended without reporting while it stored (its deadline: the kernel service
    marks the flow failed), and one that reported failed after its write timed out: each
    refuses the removal, and the next sign-in, for as long as the write may be in flight (a day
    later still: no time stands for settled), until the kernel service sees the write in the
    store; then the removal goes through."""
    cluster = cluster_of(api)
    jobs = client(cluster)
    for name, ends in (("deadline", "pod ended"), ("timedout", "reported")):
        path, slot = f"/credentials/byos/claude/{name}", f"byos/claude/{name}"
        _signed_in(api, name)
        flow = _earlier_image_storing(api, name)
        if ends == "pod ended":
            cluster.fail(job_name(flow))
            launcher(cluster).pass_once()
        else:
            assert swap(
                jobs,
                lambda n, f=flow: n.get("flow") == f,  # type: ignore[misc]
                {"state": "failed", "reason": signin.STORE_REFUSED},
            )[0]
            cluster.finish(job_name(flow), "", 1, container="sign-in")
        assert notes_of(cluster.get("secret", CHANNEL))["state"] == "failed"
        _refused(api, path)
        launcher(cluster).pass_once()
        _much_later(cluster).pass_once()
        _refused(api, path)
        busy = api.ws("POST", START, "admin", {"name": "elsewhere"})
        assert busy.status == 409 and busy.body["reason_code"] == "sign_in_pending", busy.body
        # Its patch lands, a day late: the sign-in's write, under no removal.
        KubernetesCredentialStore(jobs).put(slot, {KEY: b"sk-ant-oat01-late"}, revision=flow)
        _refused(api, path)
        # The kernel service sees it in the store: settled; the removal goes through.
        launcher(cluster).pass_once()
        assert notes_of(cluster.get("secret", CHANNEL)).get("landed") == flow
        assert api.ws("DELETE", path, "admin").status == 204
        assert _stored(api, name) is None and _registered(api, slot) == []
        assert poll(api, flow)["state"] == "failed"


@requires_postgres
def test_case_1_a_pending_signin_the_channel_no_longer_serves_still_refuses_the_removal(
    api: Api,
) -> None:
    """A sign-in Job of an earlier image is storing (its write a patch the store cannot
    refuse) when the channel is recreated without its flow, or is missing. Nothing then says
    its write is settled: the removal is refused 409 while the flow is pending, a cancel is
    refused (it is not taken for stopped) and a poll leaves it pending; marked expired by a
    listing, it still refuses. Once its write is seen in the store, the removal goes through
    and the slot stays removed."""
    cluster = cluster_of(api)
    jobs = client(cluster)
    for name, channel in (("recreated", "recreated"), ("unserved", "missing")):
        path, slot = f"/credentials/byos/claude/{name}", f"byos/claude/{name}"
        _signed_in(api, name)
        flow = _earlier_image_storing(api, name)
        if channel == "recreated":
            cluster.add_secret(CHANNEL, {})
        else:
            with cluster._lock:
                del cluster.objects[("secret", CHANNEL)]
        _refused(api, path)
        # 409, or 503 with no channel to ask: either way not taken for stopped.
        cancel = api.ws("DELETE", f"{START}/{flow}", "admin")
        assert cancel.status in (409, 503), cancel.body
        assert poll(api, flow)["state"] == "pending"
        _refused(api, path)
        _expire_by_listing(api, flow)
        _refused(api, path)
        # Its patch lands: the Job's one write, seen in the store; the removal goes through.
        KubernetesCredentialStore(jobs).put(slot, {KEY: b"sk-ant-oat01-late"}, revision=flow)
        assert api.ws("DELETE", path, "admin").status == 204
        assert _stored(api, name) is None and _registered(api, slot) == []
        if channel == "missing":
            cluster.add_secret(CHANNEL, {})


@requires_postgres
def test_case_1_a_job_verifying_an_accepted_code_refuses_the_removal(api: Api) -> None:
    """A sign-in's Job took the person's approval code and is verifying it with Claude: it
    may claim the write next. Its flow marked expired by a listing, the removal is still
    refused 409 (the Job is not cancelled under it), and while it stores; once it has ended,
    the removal goes through."""
    cluster = cluster_of(api)
    jobs = client(cluster)
    name, path = "verifying", "/credentials/byos/claude/verifying"
    slot = f"byos/claude/{name}"
    _signed_in(api, name)
    started = api.ws("POST", START, "admin", {"name": name})
    assert started.status == 201, started.body
    flow = started.body["flow_id"]
    launcher(cluster).pass_once()
    assert swap(jobs, lambda n: n.get("flow") == flow, {"state": "verifying"})[0]
    _expire_by_listing(api, flow)
    refused = api.ws("DELETE", path, "admin")
    assert refused.status == 409 and refused.body["reason_code"] == "sign_in_pending", refused.body
    assert notes_of(cluster.get("secret", CHANNEL))["state"] == "verifying"
    assert _registered(api, slot) == [("workspace", False)]
    # The Job claims the write: still refused while it stores.
    Channel(jobs, flow).report("storing", after=("verifying",))
    refused = api.ws("DELETE", path, "admin")
    assert refused.status == 409 and refused.body["reason_code"] == "sign_in_pending", refused.body
    KubernetesCredentialStore(jobs).put(slot, {KEY: b"sk-ant-oat01-verified"}, revision=flow)
    assert swap(jobs, lambda n: n.get("flow") == flow, {"state": "complete"})[0]
    launcher(cluster).pass_once()
    assert api.ws("DELETE", path, "admin").status == 204
    assert _stored(api, name) is None and _registered(api, slot) == []


# --- CASE 2 -----------------------------------------------------------------------------------


@requires_postgres
def test_case_2_the_flow_the_stores_revision_names_owns_the_value_whatever_the_times(
    api: Api,
) -> None:
    """Workspace B (ws-b) signed in ``legacy`` before this workspace (ws-a) was the credential
    workspace: its flow started an hour ago and its Job's write is what the store holds (its
    revision is that flow). An audit entry of ws-a for the name, newer than B's flow's start,
    does not make the value ws-a's: ws-a's later sign-in of that name is refused, the
    listing does not show it, and B's value stays as it was."""
    cluster = cluster_of(api)
    name, slot = "legacy", "byos/claude/legacy"
    flow = "claude-b-legacy"
    with psycopg.connect(api.conninfo, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO sortyard.sign_in_flow (workspace_id, flow_id, provider, name, state,"
            " reason, expires_at, created_at, ended_at, created_by) VALUES (%s, %s, 'claude',"
            " %s, 'complete', 'signed in', now() - interval '45 minutes',"
            " now() - interval '1 hour', now() - interval '40 minutes', %s)",
            (OTHER_WS, flow, name, Jsonb(SYSTEM)),
        )
        # This workspace's record of the name, made while B's Job was still signing in.
        audit(conn, WS, SYSTEM, "delete", "credential", slot, None, None)
        audit(conn, WS, SYSTEM, "create", "credential", slot, None, None)
    KubernetesCredentialStore(client(cluster)).put(
        slot, {KEY: b"sk-ant-oat01-workspace-b"}, revision=flow
    )
    assert _registered(api, slot) == []
    taken = api.ws("POST", START, "admin", {"name": name})
    assert taken.status == 422 and taken.body["reason_code"] == "credential_slot", taken.body
    listed = api.ws("GET", "/subscriptions", "admin").body
    (claude,) = [i for i in listed["items"] if i["provider"] == "claude"]
    assert name not in [c["name"] for c in claude["credentials"]]
    with psycopg.connect(api.conninfo) as conn:
        row = conn.execute(
            "SELECT workspace_id FROM sortyard.model_credential WHERE id = %s", (slot,)
        ).fetchone()
    assert row is None or row[0] == OTHER_WS
    assert _stored(api, name) == b"sk-ant-oat01-workspace-b"
    assert api.ws("DELETE", f"/credentials/{slot}", "admin").status == 404


@requires_postgres
def test_case_2_a_registry_row_main_misattributed_yields_to_the_stores_revision(
    api: Api,
) -> None:
    """An earlier version registered ``adopted`` as this workspace's (ws-a) by its newer audit
    entry, though the store's value is workspace B's (ws-b) sign-in's write: its revision is
    B's flow. After the upgrade ws-a neither lists, rotates, signs in over nor removes it, and
    a listing moves the registry row to B; B's value stays as it was."""
    cluster = cluster_of(api)
    name, slot = "adopted", "byos/claude/adopted"
    flow = "claude-b-adopted"
    with psycopg.connect(api.conninfo, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO sortyard.sign_in_flow (workspace_id, flow_id, provider, name, state,"
            " reason, expires_at, created_at, ended_at, created_by) VALUES (%s, %s, 'claude',"
            " %s, 'complete', 'signed in', now() - interval '45 minutes',"
            " now() - interval '1 hour', now() - interval '40 minutes', %s)",
            (OTHER_WS, flow, name, Jsonb(SYSTEM)),
        )
        audit(conn, WS, SYSTEM, "create", "credential", slot, None, None)
        # What the earlier version's sync registered, by that newer audit entry.
        conn.execute(
            "INSERT INTO sortyard.model_credential"
            " (id, workspace_id, scope, owner_id, provider, kind, name, slot)"
            " VALUES (%s, %s, 'workspace', NULL, 'claude', 'subscription', %s, %s)",
            (slot, WS, name, slot),
        )
    KubernetesCredentialStore(client(cluster)).put(
        slot, {KEY: b"sk-ant-oat01-workspace-b-adopted"}, revision=flow
    )
    removed = api.ws("DELETE", f"/credentials/{slot}", "admin")
    assert removed.status == 404, removed.body
    rotated = api.ws("PUT", f"/credentials/{slot}", "admin", {"files": {KEY: "sk-ant-oat01-a"}})
    assert rotated.status in (404, 409, 422), rotated.body
    taken = api.ws("POST", START, "admin", {"name": name})
    assert taken.status == 422 and taken.body["reason_code"] == "credential_slot", taken.body
    listed = api.ws("GET", "/subscriptions", "admin").body
    (claude,) = [i for i in listed["items"] if i["provider"] == "claude"]
    assert name not in [c["name"] for c in claude["credentials"]]
    every = api.ws("GET", "/credentials", "admin").body
    shown = [c["name"] for k in every["kinds"] for c in k["credentials"]]
    assert name not in shown, every
    with psycopg.connect(api.conninfo) as conn:
        row = conn.execute(
            "SELECT workspace_id FROM sortyard.model_credential WHERE id = %s", (slot,)
        ).fetchone()
    assert row == (OTHER_WS,)
    assert _stored(api, name) == b"sk-ant-oat01-workspace-b-adopted"


@requires_postgres
def test_case_2_a_pending_codex_sign_in_under_a_misattributed_row_does_not_take_the_value(
    api: Api,
) -> None:
    """This workspace (ws-a) holds a Codex sign-in of ``mis`` pending, admitted (its slot
    reserved as ws-a's) before the store's value was known to be another's: the store holds
    workspace B's (ws-b) sign-in's write there (its revision is B's flow), and no listing has
    moved the registry row since (the startup reconciliation did not run). When the person
    approves and ws-a's poll writes, the ownership is read from the store's revision under the
    slot's lock at that write: the flow fails, and B's value stays as it was."""
    cluster, codex = api.cluster, api.codex
    assert cluster is not None and codex is not None
    name, slot = "mis", "byos/codex/mis"
    started = api.ws("POST", "/credentials/byos/codex/sign-in", "admin", {"name": name})
    assert started.status == 201, started.body
    flow = started.body["flow_id"]
    theirs = "codex-b-mis"
    with psycopg.connect(api.conninfo, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO sortyard.sign_in_flow (workspace_id, flow_id, provider, name, state,"
            " reason, expires_at, created_at, ended_at, created_by) VALUES (%s, %s, 'codex',"
            " %s, 'complete', 'signed in', now(), now() - interval '1 hour', now(), %s)",
            (OTHER_WS, theirs, name, Jsonb(SYSTEM)),
        )
        row = conn.execute(
            "SELECT workspace_id FROM sortyard.model_credential WHERE id = %s", (slot,)
        ).fetchone()
    assert row == (WS,)  # the reservation: ws-a's row over B's value
    value = json.dumps({"auth_mode": "chatgpt", "tokens": {"account_id": "workspace-b"}})
    KubernetesCredentialStore(client(cluster)).put(
        slot, {"auth.json": value.encode()}, revision=theirs
    )
    codex.approve(started.body["user_code"])
    done = api.ws("GET", f"/credentials/byos/codex/sign-in/{flow}", "admin")
    assert done.status == 200, done.body
    assert done.body["state"] == "failed", done.body
    assert "not the workspace's" in done.body["reason"], done.body
    assert cluster.secret_value("sortyard-credential-byos-codex", f"{name}.auth.json") == value
    assert KubernetesCredentialStore(client(cluster)).describe(slot).get("revision") == theirs


@requires_postgres
def test_case_2_the_flow_a_stored_revision_names_outlives_the_sweep_of_ended_flows(
    api: Api,
) -> None:
    """Workspace B's sign-in of ``ancient`` ended hours ago; its Job's write is what the store
    holds. A listing sweeps the flows that ended over an hour ago, but not that one: it is the
    record of whose the value is, so this workspace's later sign-in of the name is still
    refused and B's value stays."""
    cluster = cluster_of(api)
    name, slot = "ancient", "byos/claude/ancient"
    flow = "claude-b-ancient"
    with psycopg.connect(api.conninfo, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO sortyard.sign_in_flow (workspace_id, flow_id, provider, name, state,"
            " reason, expires_at, created_at, ended_at, created_by) VALUES (%s, %s, 'claude',"
            " %s, 'complete', 'signed in', now() - interval '4 hours',"
            " now() - interval '5 hours', now() - interval '3 hours', %s)",
            (OTHER_WS, flow, name, Jsonb(SYSTEM)),
        )
        audit(conn, WS, SYSTEM, "create", "credential", slot, None, None)
    KubernetesCredentialStore(client(cluster)).put(
        slot, {KEY: b"sk-ant-oat01-workspace-b-ancient"}, revision=flow
    )
    assert api.ws("GET", "/subscriptions", "admin").status == 200  # the sweep runs
    with psycopg.connect(api.conninfo) as conn:
        kept = conn.execute(
            "SELECT workspace_id FROM sortyard.sign_in_flow WHERE flow_id = %s", (flow,)
        ).fetchone()
    assert kept == (OTHER_WS,)
    taken = api.ws("POST", START, "admin", {"name": name})
    assert taken.status == 422 and taken.body["reason_code"] == "credential_slot", taken.body
    assert _stored(api, name) == b"sk-ant-oat01-workspace-b-ancient"


# --- CASE 3 -----------------------------------------------------------------------------------


def _session(api: Api, subject: str, role: str) -> str:
    """A person of the workspace with ``role``, signed in: their session token."""
    from tests.test_principals import assertion

    with psycopg.connect(api.conninfo) as conn:
        pid = p.ensure_principal(conn, "https://idp.test/", subject)
        p.add_member(conn, WS, pid, role, actor=SYSTEM)
        session = p.start_session(conn, WS, assertion(subject))
        conn.commit()
    return session.token


def _as(api: Api, token: str, method: str, rest: str, body: Any = None) -> Any:
    return api.call(method, f"/v1/workspaces/{WS}{rest}", body=body, token=token)


@requires_postgres
def test_case_3_a_pending_signins_code_is_shown_only_to_the_shared_write_right(
    api: Api,
) -> None:
    tokens = {
        role: _session(api, f"case3-{role}", role)
        for role in ("owner", "admin", "member", "viewer")
    }
    started = _as(api, tokens["admin"], "POST", "/credentials/byos/codex/sign-in", {"name": "c3"})
    assert started.status == 201, started.body
    code = started.body["user_code"]
    assert code
    try:
        for role, token in tokens.items():
            listed = _as(api, token, "GET", "/subscriptions")
            assert listed.status == 200, (role, listed.body)
            text = json.dumps(listed.body)
            if role in ("owner", "admin"):
                (pending,) = [f for f in listed.body["pending_sign_ins"] if f["name"] == "c3"]
                assert pending["user_code"] == code, role
            else:
                # The subscriptions, but no pending sign-in and no code: approving it would
                # install an account as the workspace's shared credential.
                assert "items" in listed.body, role
                assert code not in text, role
                assert not listed.body.get("pending_sign_ins"), role
                flow = started.body["flow_id"]
                got = _as(api, token, "GET", f"/credentials/byos/codex/sign-in/{flow}")
                assert got.status == 403 and code not in json.dumps(got.body), role
    finally:
        flow = started.body["flow_id"]
        _as(api, tokens["admin"], "DELETE", f"/credentials/byos/codex/sign-in/{flow}")


# --- CASE 4 -----------------------------------------------------------------------------------

#: The model credentials the test world plants outside the credential store, each its own
#: value: the strict pod counts every reference that reads one of these (or a stored one),
#: whatever its name, Secret or key, so no name list of the test decides what a credential is.
PLANTED = {
    # A lane's own OpenAI key, which the test's worker config maps MODEL_API_KEY to by default.
    "openai-api-key": {"OPENAI_API_KEY": "the-lanes-openai-value"},
    # The documented `MODEL_API_KEY: {secret: models, key: api-key}` mapping's Secret.
    "models": {"api-key": "the-models-value", "claude": "the-claude-value"},
    # The chart's default reference: MODEL_API_KEY unmapped reads model-api-key/MODEL_API_KEY.
    "model-api-key": {"MODEL_API_KEY": "the-default-model-api-key-value"},
    # An OpenAI key a deployment keeps under a Secret and key of its own naming.
    "openai": {"api-key": "the-openai-alias-value"},
    # ... and one under names that say nothing of a model or a provider.
    "deployment-shared": {
        "api-key": "the-deployment-shared-value",
        "OPENAI_API_KEY": "the-deployment-shared-openai-value",
    },
}
#: Secrets that hold no model credential: what a Job's agent keeps whatever it runs on.
UNPLANTED = {
    "deploy-token": {"token": "not-a-model-credential"},
    # A Secret whose name has the word "model", holding none.
    "model-trace-settings": {"level": "debug"},
    # A Secret a template imports whole (envFrom), holding none.
    "trace-bundle": {"TRACE_SAMPLE": "0.25"},
}
#: (lane variables, worker secret mapping, Claude template variables, Claude template envFrom,
#: Secrets the deployment also declares to hold no model credential).
Alias = tuple[
    str, dict[str, tuple[str, str] | None], tuple[str, ...], tuple[str, ...], tuple[str, ...]
]
#: What the deployment declares holds no model credential (`no-model-credential`).
#: A whole Secret's declaration does not pass an import of it (its keys are not seen): only
#: its keys declared one by one do.
DECLARED_PLAIN = [
    "deploy-token",
    "model-trace-settings/level",
    "trace-bundle",
    "trace-bundle/TRACE_SAMPLE",
]

DISPATCH = r"""
import json, os, sys
python, agent, seen, stage = sys.argv[1:5]
# What the agent process holds, recorded as it starts.
with open(os.environ["SORTYARD_WORKDIR"] + "/../agent-env.json", "w") as out:
    json.dump(dict(os.environ), out)
actions = {"build": "commit:feature.txt", "fix": "commit:fix.txt", "review": "review"}
os.execv(python, [python, agent, seen + "-" + stage, actions[stage]])
"""


def _worker_config(
    root: pathlib.Path,
    cluster_url: str,
    secrets: dict[str, tuple[str, str] | None] | None = None,
    claude_secrets: tuple[str, ...] = (),
    claude_env_from: tuple[str, ...] = (),
    plain: tuple[str, ...] = (),
) -> None:
    """Each stage's provider runs the scripted agent through a template that runs on stored
    API keys: Claude on byok/anthropic, Codex on byok/openai (SY-DEC-031). The lane's
    MODEL_API_KEY is read from the lane's OpenAI Secret, under its OPENAI_API_KEY key, unless
    `secrets` maps it (and other names) elsewhere; the Claude template declares
    `claude_secrets` of its own."""
    from tests.worker_harness import agent_command

    agent = agent_command(root, "review")  # writes the scripted agent
    (root / "dispatch.py").write_text(DISPATCH)
    argv = [sys.executable, str(root / "dispatch.py"), sys.executable, agent[1], agent[2]]
    declared = {"claude": list(claude_secrets), "codex": []}
    imports = {"claude": list(claude_env_from), "codex": []}
    templates = "".join(
        f"[providers.{provider}]\nargv = {json.dumps([*argv, '{stage}'])}\n"
        f'credentials = ["{kind}"]\nsecrets = {json.dumps(declared[provider])}\n'
        f"env-from = {json.dumps(imports[provider])}\n"
        for provider, kind in (("claude", "byok/anthropic"), ("codex", "byok/openai"))
    )
    given = {"MODEL_API_KEY": ("openai-api-key", "OPENAI_API_KEY"), **(secrets or {})}
    # None: the name is left unmapped, read from the Secret named after it (the default).
    mapped = {name: ref for name, ref in given.items() if ref is not None}
    (root / "worker.toml").write_text(
        f'git-url = "{root.as_uri()}/{{repository}}.git"\n'
        f"no-model-credential = {json.dumps([*DECLARED_PLAIN, *plain])}\n"
        f'[services]\ncluster-api = "{cluster_url}/healthz"\n'
        + "".join(
            f'[secrets.{name}]\nsecret = "{secret}"\nkey = "{key}"\n'
            for name, (secret, key) in mapped.items()
        )
        + "[agents]\n"
        + templates
    )


def _strict_pods(
    monkeypatch: pytest.MonkeyPatch,
    cluster_box: list[Any],
    received: dict[Any, Any],
    stored: dict[str, str] | None = None,
) -> None:
    """The fake cluster's pod: its agent container's environment is what its manifest says and
    nothing else (each `envFrom` Secret's keys, then each `env` entry, a Secret reference read
    from the cluster; the harness's own MODEL_API_KEY and any model variable of the test's
    process are not given), then the real worker. Before any collapse by name, every `env` and
    `envFrom` entry that reads a model credential (by its value: one the world planted in
    `PLANTED`, or a stored credential's of `stored`) is counted: there is exactly one, read
    from the credential store's Secrets. What the agent process held as it started (the
    dispatch script records it) is checked too: exactly one model credential value."""
    from sortyard.lane import worker as lane_worker
    from tests import runtime_harness, worker_harness

    every = lane_worker.model_variables(["byok/anthropic", "byok/openai", "byos/claude"])
    every |= lane_worker.model_variables(["byos/codex"]) | {"MODEL_API_KEY"}
    real_run_worker, real_worker_env = worker_harness.run_worker, worker_harness.worker_env

    def model_values() -> set[str]:  # read when a pod runs: the world adds stored values late
        return {v for data in PLANTED.values() for v in data.values()} | set(
            (stored or {}).values()
        )

    def read(secret: str) -> dict[str, str]:
        cluster = cluster_box[0]
        if ("secret", secret) not in cluster.objects:
            return {}
        data = cluster.get("secret", secret).get("data") or {}
        return {k: cluster.secret_value(secret, k) for k in data}

    def agent_of(job: str) -> dict[str, Any]:
        pod = cluster_box[0].get("job", job)["spec"]["template"]["spec"]
        (agent,) = [c for c in pod["containers"] if c["name"] == "agent"]
        return dict(agent)

    def manifest_env(agent: dict[str, Any]) -> dict[str, str]:
        env: dict[str, str] = {}
        for source in agent.get("envFrom", []):
            env.update(read(str((source.get("secretRef") or {}).get("name", ""))))
        for entry in agent.get("env", []):
            ref = (entry.get("valueFrom") or {}).get("secretKeyRef")
            if ref is None:
                env[entry["name"]] = entry["value"]
            elif (value := read(str(ref["name"])).get(str(ref["key"]))) is not None:
                env[entry["name"]] = value
        return env

    def strict_env(root: pathlib.Path, brief: dict[str, Any], *a: Any, **kw: Any) -> Any:
        trusted, untrusted = real_worker_env(root, brief, *a, **kw)
        models = model_values()
        kept = {k: v for k, v in untrusted.items() if k not in every and v not in models}
        given = manifest_env(agent_of(root.name))
        # The harness's places stay the harness's (this process's directories).
        given = {
            k: v
            for k, v in given.items()
            if not k.startswith("SORTYARD_") or k in (lane_worker.LIMIT_ENV,)
        }
        return trusted, {**kept, **given}

    def strict_worker(root: pathlib.Path, brief: dict[str, Any], *a: Any, **kw: Any) -> Any:
        agent = agent_of(root.name)
        models = model_values()
        model_refs: list[tuple[str, dict[str, Any]]] = []
        for env in agent.get("env", []):
            ref = (env.get("valueFrom") or {}).get("secretKeyRef")
            if ref is None:
                assert env["name"] not in every, env  # no model credential as a plain value
                continue
            secret, key = str(ref.get("name", "")), str(ref.get("key", ""))
            if env["name"] in every or read(secret).get(key) in models:
                model_refs.append((env["name"], ref))
        for source in agent.get("envFrom", []):
            secret = str((source.get("secretRef") or {}).get("name", ""))
            if set(read(secret).values()) & models:
                model_refs.append((f"envFrom {secret}", {"name": secret}))
        # A model credential reaches the agent only from the credential store's Secrets, and
        # only the one resolved.
        assert all(
            str(r.get("name", "")).startswith("sortyard-credential-") for _, r in model_refs
        ), model_refs
        assert len(model_refs) == 1, (brief["item"], brief["mode"], model_refs)
        got = {n: cluster_box[0].secret_value(r["name"], r["key"]) for n, r in model_refs}
        received[(brief["item"], brief["mode"])] = got
        received[("env", brief["item"], brief["mode"])] = {
            e["name"]: (e.get("valueFrom") or {}).get("secretKeyRef") or e.get("value")
            for e in agent["env"]
        }
        received[("envFrom", brief["item"], brief["mode"])] = [
            (e.get("secretRef") or {}).get("name") for e in agent.get("envFrom", [])
        ]
        done = real_run_worker(root, brief, *a, **kw)
        held = json.loads((root / "agent-env.json").read_text())
        received[("process", brief["item"], brief["mode"])] = {
            k: v for k, v in held.items() if v in models
        }
        received[("held", brief["item"], brief["mode"])] = held
        return done

    # Every Job the cluster is asked to make, by name, whether it is kept or not.
    from tests.fake_jobs import FakeCluster

    real_create = FakeCluster._create
    created: list[str] = received.setdefault("created", [])

    def recording_create(self: Any, resource: str, body: dict[str, Any]) -> Any:
        if resource == "job":
            created.append(str((body.get("metadata") or {}).get("name", "")))
        return real_create(self, resource, body)

    monkeypatch.setattr(FakeCluster, "_create", recording_create)
    monkeypatch.setattr(worker_harness, "worker_env", strict_env)
    monkeypatch.setattr(runtime_harness, "run_worker", strict_worker)


def _c4_world(
    w: Any,
    tmp_path: pathlib.Path,
    folk: dict[str, Any],
    values: dict[str, str],
    alias: Alias = ("", {}, (), (), ()),
    claude: bool = True,
) -> None:
    """Olivia (owner) and Alice (role=member); review runs on Codex; the workspace's shared
    Claude and OpenAI keys and Alice's personal Claude key, through the API, and the store the
    Jobs read (the worker namespace's Secrets) holding the same credentials, each its own
    value. The lane also declares OPENAI_API_KEY, a lane secret of its own, and its
    MODEL_API_KEY, which the deployment maps to that Secret's OPENAI_API_KEY key: a Job on a
    resolved credential gets none of the lane's model credentials, of whatever kind or name."""
    from sortyard.secrets.slots import keys_of
    from tests.fake_jobs import add_credential_secrets
    from tests.runtime_harness import LANE
    from tests.test_credential_precedence import _people, _personal, _shared

    add_credential_secrets(w.cluster)
    (w.root / "lanes" / "walwarden.toml").write_text(
        LANE
        + '\n[[secrets]]\nname = "OPENAI_API_KEY"\n'
        + "".join(f'\n[[secrets]]\nname = "{n}"\n' for n in [*alias[0].split(), *KEPT])
    )
    for secret, data in {**PLANTED, **UNPLANTED}.items():
        w.cluster.add_secret(secret, data)
    _worker_config(tmp_path, w.cluster.url, {**KEPT, **alias[1]}, alias[2], alias[3], alias[4])
    w.env["SORTYARD_CREDENTIAL_WORKSPACE"] = WS
    folk.update(_people(w, ("olivia", "owner"), ("alice", "member")))
    owner, (alice, alice_t) = folk["olivia"][1], folk["alice"]
    config = {"provider": "codex", "model": "gpt-5", "effort": None}
    got = _as_world(w, owner, "PUT", "/provider-config/review", config)
    assert got.status == 200, got.body
    _shared(w, owner, "codex", "key", "team")
    if claude:  # without: no Claude credential at all, shared or personal
        _shared(w, owner, "claude", "key", "team")
        mine = _personal(w, alice, alice_t, "claude", "key")
        values[mine] = "sk-alice-personal-anthropic"
        folk["mine"] = mine
    jobs_store = KubernetesCredentialStore(client(w.cluster))
    for slot, value in values.items():
        (key,) = keys_of(slot.rpartition("/")[0])
        jobs_store.put(slot, {key: value.encode()})


def _stopped_by_pin(w: Any, token: str, item: str) -> None:
    """The item pinned to a credential that does not exist: its run says why, and the item
    reports that reason (its stay's record), never a capacity wait."""
    from tests.test_credential_precedence import _first

    pinned = _first(w, token, item)
    assert (pinned["credential_id"], pinned["credential_reason"]) == (None, "pin_missing")
    got = _as_world(w, token, "GET", f"/items/{item}/runs")
    assert got.status == 200, got.body
    # Each time the build stay is answered (a decision may send it back), the same reason.
    stops = [r for r in got.body["items"] if r["from_state"] == "building"]
    assert stops, got.body["items"]
    for stopped in stops:
        assert stopped["detail"]["unresolved"] == {
            "stage": "build",
            "step": "item_pin",
            "why": "pin_missing",
        }, stopped


def _left_building(w: Any, item: str) -> bool:
    """The item entered its build stay and has left it, read from one look at its timeline (a
    look at its state before its timeline could see it still queued, then building)."""
    path = w.path(item)
    return "building" in path and path[-1] != "building"


@requires_postgres
def test_case_4_each_job_runs_on_its_runs_resolved_credential_and_none_launches_nothing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Alice (role=member) holds a personal Claude key; the workspace a shared Claude key and a
    shared OpenAI key; review runs on Codex; the lane declares an OPENAI_API_KEY of its own.
    Alice's item builds on her personal key and is reviewed on the shared OpenAI key; Olivia's
    builds on the shared Claude key; an item pinned to a credential that does not exist makes
    no Job, and says why. The fake cluster's pod hands each Job what its manifest references,
    and the fake worker asserts it got exactly one model credential, the resolved one."""
    import asyncio

    from tests.runtime_harness import Service, drive, world
    from tests.test_credential_precedence import _admit, _first, _resolved, _setting

    received: dict[Any, Any] = {}
    cluster_box: list[Any] = []
    values = {
        "byok/anthropic/team": "sk-shared-anthropic",
        "byok/openai/team": "sk-shared-openai",
    }
    _strict_pods(monkeypatch, cluster_box, received, values)
    folk: dict[str, Any] = {}

    async def run() -> None:
        async with world(tmp_path, adopted=None) as w:
            cluster_box.append(w.cluster)
            _c4_world(w, tmp_path, folk, values)
            owner, alice_t = folk["olivia"][1], folk["alice"][1]
            items = [
                _admit(w, alice_t, "C4-PERSONAL"),
                _admit(w, owner, "C4-SHARED"),
                _admit(w, alice_t, "C4-PINNED"),
            ]
            _setting(w, alice_t, "/items/C4-PINNED/credential-settings", "byok/anthropic/gone")

            def done() -> bool:
                return (
                    all("reviewing" in w.path(i) for i in items[:2])
                    and all((i, "review") in received for i in items[:2])
                    and ("C4-PERSONAL", "fix") in received
                    and _left_building(w, "C4-PINNED")
                )

            service = Service(w)
            try:
                await drive(w, service, done, "two items reviewed and fixed, the pinned stopped")
            finally:
                await service.kill()
            folk["runs"] = {
                (i, s): _first(w, alice_t if i != "C4-SHARED" else owner, i, s)
                for i in items[:2]
                for s in ("building", "reviewing")
            }
            folk["fix"] = _first(w, alice_t, "C4-PERSONAL", "fixing")
            folk["jobs"] = _jobs_of(received, "C4-PINNED")
            _stopped_by_pin(w, alice_t, "C4-PINNED")

    asyncio.run(run())
    mine = folk["mine"]
    assert received[("C4-PERSONAL", "build")] == {"ANTHROPIC_API_KEY": values[mine]}
    assert received[("C4-PERSONAL", "review")] == {"OPENAI_API_KEY": values["byok/openai/team"]}
    assert received[("C4-SHARED", "build")] == {"ANTHROPIC_API_KEY": values["byok/anthropic/team"]}
    assert received[("C4-SHARED", "review")] == {"OPENAI_API_KEY": values["byok/openai/team"]}
    # What the runs recorded is what the Jobs got.
    assert _resolved(folk["runs"][("C4-PERSONAL", "building")])[:2] == (mine, "personal")
    assert _resolved(folk["runs"][("C4-SHARED", "building")])[:2] == (
        "byok/anthropic/team",
        "workspace",
    )
    # The fix Job runs on what the fix stage's run resolved to (Alice's personal key), and the
    # agent process held that one model credential alone.
    fix = _resolved(folk["fix"])
    assert fix[:2] == (mine, "personal")
    assert received[("C4-PERSONAL", "fix")] == {"ANTHROPIC_API_KEY": values[mine]}
    for item, stage in [("C4-PERSONAL", s) for s in ("build", "fix", "review")] + [
        ("C4-SHARED", "build")
    ]:
        assert received[("process", item, stage)] == received[(item, stage)], (
            item,
            stage,
            sorted(received[("held", item, stage)]),
        )
    # The pinned item's stage launched no Job: the cluster was never asked for one.
    assert folk["jobs"] == []
    assert not [k for k in received if "C4-PINNED" in k]


def _jobs_of(received: dict[Any, Any], item: str) -> list[str]:
    """Every Job the fake cluster was asked to make for `item` (its label), kept or not."""
    from sortyard.lane.worker import item_label

    label = item_label(WS, item)
    return [name for name in received.get("created", []) if label in name]


@requires_postgres
def test_case_4_a_stage_resolved_to_none_launches_no_job_and_says_why(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The workspace holds no Claude credential (only its shared OpenAI key), and nobody has a
    personal one: Olivia's item's build resolves to none. No Job is made for it, and the item
    reports the reason its run recorded; the lane's model secrets are never fallen back on."""
    import asyncio

    from tests.runtime_harness import Service, drive, world
    from tests.test_credential_precedence import _admit, _first

    received: dict[Any, Any] = {}
    cluster_box: list[Any] = []
    values = {"byok/openai/team": "sk-shared-openai"}
    _strict_pods(monkeypatch, cluster_box, received, values)
    folk: dict[str, Any] = {}

    async def run() -> None:
        async with world(tmp_path, adopted=None) as w:
            cluster_box.append(w.cluster)
            _c4_world(w, tmp_path, folk, values, claude=False)
            owner = folk["olivia"][1]
            item = _admit(w, owner, "C4-NONE")
            service = Service(w)
            try:
                await drive(w, service, lambda: _left_building(w, item), "the build stopped")
            finally:
                await service.kill()
            run = _first(w, owner, item)
            assert (run["credential_id"], run["credential_reason"]) == (None, "no_credential")
            got = _as_world(w, owner, "GET", f"/items/{item}/runs")
            assert got.status == 200, got.body
            stops = [r for r in got.body["items"] if r["from_state"] == "building"]
            assert stops, got.body["items"]
            for stopped in stops:
                assert stopped["detail"]["unresolved"]["stage"] == "build", stopped
                assert stopped["detail"]["unresolved"]["why"] == "no_credential", stopped
            folk["jobs"] = _jobs_of(received, item)

    asyncio.run(run())
    assert folk["jobs"] == []
    assert not [k for k in received if "C4-NONE" in k]


#: (lane variables, worker secret mapping, Claude template variables): each gives the agent a
#: model credential under a name no model variable has, or by the chart's default reference
#: (None: unmapped). Every case also declares two lane variables that read no model credential
#: (CASE 4d): they reach the Job unchanged.
KEPT = {
    "DEPLOY_TOKEN": ("deploy-token", "token"),
    "TRACE_LEVEL": ("model-trace-settings", "level"),
}
ALIASES: dict[str, Alias] = {
    # CASE 4a: the chart's default, MODEL_API_KEY unmapped: model-api-key/MODEL_API_KEY.
    "default-model-api-key": ("", {"MODEL_API_KEY": None}, (), (), ()),
    # The documented mapping (charts/sortyard/values.yaml): MODEL_API_KEY -> models/api-key.
    "documented-model-api-key": ("", {"MODEL_API_KEY": ("models", "api-key")}, (), (), ()),
    # CASE 4b: a lane variable of another name reading an OpenAI key under a Secret and key
    # whose names say nothing of a model or a provider.
    "lane-alias-deployment-shared": (
        "LLM_KEY",
        {"LLM_KEY": ("deployment-shared", "api-key")},
        (),
        (),
        (),
    ),
    # CASE 4b: ... and under a Secret named for its provider.
    "lane-alias-openai-key": ("LLM_KEY", {"LLM_KEY": ("openai", "api-key")}, (), (), ()),
    # CASE 4b: a lane variable that reads the workspace's named OpenAI credential from its
    # kind's Secret in the credential store.
    "lane-alias-named-openai": (
        "TEAM_OPENAI",
        {"TEAM_OPENAI": ("sortyard-credential-byok-openai", "team.OPENAI_API_KEY")},
        (),
        (),
        (),
    ),
    # CASE 4c: variables the Claude template itself declares (one read from the models Secret,
    # one the deployment-shared key, and MODEL_API_KEY by the default reference), and Secrets
    # it imports whole: two holding model credentials, and one declared to hold none.
    "template-alias": (
        "",
        {
            "MODEL_API_KEY": None,
            "CLAUDE_FALLBACK": ("models", "claude"),
            "LLM_KEY": ("deployment-shared", "api-key"),
        },
        ("CLAUDE_FALLBACK", "LLM_KEY", "MODEL_API_KEY"),
        ("deployment-shared", "models", "trace-bundle"),
        (),
    ),
    # CASE 4b/4c: the deployment declares a whole Secret to hold no model credential, yet a
    # lane alias reads an OpenAI key from it (deployment-shared/OPENAI_API_KEY): the Claude
    # template's import of that Secret is no less a model credential than the alias, and so is
    # another key of it a lane variable reads; only the declared import that holds none passes.
    "plain-declared-secret-holding-a-model-key": (
        "LLM_KEY SHARED_KEY",
        {
            "LLM_KEY": ("deployment-shared", "OPENAI_API_KEY"),
            "SHARED_KEY": ("deployment-shared", "api-key"),
        },
        (),
        ("deployment-shared", "trace-bundle"),
        ("deployment-shared",),
    ),
    # CASE 4c: the deployment declares a whole Secret to hold no model credential and nothing
    # maps a variable to it, yet it holds an OpenAI key (deployment-shared/OPENAI_API_KEY) that
    # the Claude template's import of it would expose; a key of it declared one by one under a
    # model credential's name is no less one. Only the declared keys that hold none pass.
    "plain-declared-import-exposing-an-unmapped-model-key": (
        "",
        {},
        (),
        ("deployment-shared", "trace-bundle"),
        ("deployment-shared", "deployment-shared/OPENAI_API_KEY"),
    ),
}


@requires_postgres
@pytest.mark.parametrize("alias", sorted(ALIASES))
def test_case_4_a_resolved_job_gets_only_its_credential_whatever_alias_reads_the_store(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, alias: str
) -> None:
    """Olivia's item builds on the workspace's shared Claude key, which its run resolved to.
    The deployment, the lane or the Claude template also gives the agent a model credential by
    another reference (the chart's default MODEL_API_KEY -> model-api-key, the documented
    MODEL_API_KEY -> models/api-key, a lane alias of an OpenAI key or of the named OpenAI
    credential, the template's own variables): the Job's agent carries exactly one model
    credential reference, the resolved one, and the worker gets it alone; the lane's variables
    that read no model credential are kept as they are."""
    import asyncio

    from tests.runtime_harness import Service, drive, world
    from tests.test_credential_precedence import _admit, _first, _resolved

    received: dict[Any, Any] = {}
    cluster_box: list[Any] = []
    values = {
        "byok/anthropic/team": "sk-shared-anthropic",
        "byok/openai/team": "sk-shared-openai",
    }
    _strict_pods(monkeypatch, cluster_box, received, values)
    folk: dict[str, Any] = {}

    async def run() -> None:
        async with world(tmp_path, adopted=None) as w:
            cluster_box.append(w.cluster)
            _c4_world(w, tmp_path, folk, values, ALIASES[alias])
            owner = folk["olivia"][1]
            item = _admit(w, owner, "C4-ALIAS")

            def done() -> bool:
                return (item, "build") in received or _left_building(w, item)

            service = Service(w)
            try:
                await drive(w, service, done, "the item's build Job ran")
            finally:
                await service.kill()
            folk["run"] = _first(w, owner, item)

    asyncio.run(run())
    assert _resolved(folk["run"])[:2] == ("byok/anthropic/team", "workspace")
    assert received[("C4-ALIAS", "build")] == {"ANTHROPIC_API_KEY": values["byok/anthropic/team"]}
    # CASE 4d: the lane variables that read no model credential reach the agent unchanged, and
    # so does its limit.
    env = received[("env", "C4-ALIAS", "build")]
    for name, (secret, key) in KEPT.items():
        assert env[name] == {"name": secret, "key": key}, env
    assert int(env["SORTYARD_LIMIT_SECONDS"]) > 0, env
    # What the agent process held: the resolved credential, its one model credential, and the
    # declared non-credentials (CASE 4d), imports included (CASE 4c).
    assert received[("process", "C4-ALIAS", "build")] == {
        "ANTHROPIC_API_KEY": values["byok/anthropic/team"]
    }
    held = received[("held", "C4-ALIAS", "build")]
    assert (held["DEPLOY_TOKEN"], held["TRACE_LEVEL"]) == ("not-a-model-credential", "debug")
    if ALIASES[alias][3]:
        # An import passes no Secret whole: its key declared to hold none, as a variable.
        assert received[("envFrom", "C4-ALIAS", "build")] == []
        assert env["TRACE_SAMPLE"] == {"name": "trace-bundle", "key": "TRACE_SAMPLE"}, env
        assert held["TRACE_SAMPLE"] == "0.25"


@requires_postgres
def test_case_4_an_exhausted_shared_credential_neither_holds_a_resolved_run_nor_hides_a_pin(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The workspace's shared Claude key is out of capacity for the next hour. Alice's item,
    whose build resolved to her personal key, builds on it now (no capacity wait for a
    credential it does not run on); her item pinned to a credential that does not exist stops
    with the reason its run recorded, not a capacity wait."""
    import asyncio
    import datetime as dt

    from sortyard.secrets.capacity import EXHAUST, marker_of
    from tests.runtime_harness import Service, drive, world
    from tests.test_credential_precedence import _admit, _first, _resolved, _setting

    received: dict[Any, Any] = {}
    cluster_box: list[Any] = []
    values = {
        "byok/anthropic/team": "sk-shared-anthropic",
        "byok/openai/team": "sk-shared-openai",
    }
    _strict_pods(monkeypatch, cluster_box, received, values)
    folk: dict[str, Any] = {}

    async def run() -> None:
        async with world(tmp_path, adopted=None) as w:
            cluster_box.append(w.cluster)
            _c4_world(w, tmp_path, folk, values)
            alice_t = folk["alice"][1]
            team = KubernetesCredentialStore(client(w.cluster)).describe("byok/anthropic/team")
            until = dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)
            with psycopg.connect(w.api.conninfo, autocommit=True) as conn:
                conn.execute(EXHAUST, ["byok/anthropic/team", marker_of(team), until])
            items = [_admit(w, alice_t, "C4X-PERSONAL"), _admit(w, alice_t, "C4X-PINNED")]
            _setting(w, alice_t, "/items/C4X-PINNED/credential-settings", "byok/anthropic/gone")

            def done() -> bool:
                return ("C4X-PERSONAL", "build") in received and _left_building(w, "C4X-PINNED")

            service = Service(w)
            try:
                await drive(w, service, done, "the personal build ran, the pinned one stopped")
            finally:
                await service.kill()
            assert _resolved(_first(w, alice_t, items[0]))[:2] == (folk["mine"], "personal")
            _stopped_by_pin(w, alice_t, "C4X-PINNED")

    asyncio.run(run())
    assert received[("C4X-PERSONAL", "build")] == {"ANTHROPIC_API_KEY": values[folk["mine"]]}
    assert not [k for k in received if k[0] == "C4X-PINNED"]


def _as_world(w: Any, token: str, method: str, rest: str, body: Any = None) -> Any:
    return w.api.call(method, f"/v1/workspaces/{WS}{rest}", body=body, token=token)


@pytest.fixture
def conn() -> Iterator[psycopg.Connection[Any]]:
    from tests.test_credential_precedence import conn as made

    yield from made.__wrapped__()  # type: ignore[attr-defined]


@requires_postgres
def test_case_4_a_slot_reassigned_since_its_run_resolved_is_not_offered_to_the_job(
    conn: psycopg.Connection[Any],
) -> None:
    """The credential a run resolved to is offered to its Job only while the registry still
    holds its slot as what the run resolved to: the workspace's shared credential, or the
    run's principal's personal one. Removed and registered again as another workspace's
    (a reused backing store) between resolution and launch, it is offered to no Job."""
    import contextlib

    from sortyard.services.credential_pool import StoreCredentialPool
    from tests.test_credential_precedence import _Listing, join, put

    owner, alice = join(conn, "owen", "owner"), join(conn, "alice", "member")
    join(conn, "olga", "owner", OTHER_WS)
    ours, _ = put(conn, owner, scope="workspace", provider="claude", kind="key", name="team")
    mine, _ = put(conn, alice, scope="personal", provider="claude", kind="key", name="mine")

    @contextlib.contextmanager
    def connect() -> Iterator[psycopg.Connection[Any]]:
        yield conn

    pool = StoreCredentialPool(
        _Listing(["team", mine.id.rpartition("/")[2]]),  # type: ignore[arg-type]
        connect,  # type: ignore[arg-type]
        workspace=WS,
    )
    shared = {"credential_scope": "workspace", "principal_id": alice.principal_id}
    personal = {"credential_scope": "personal", "principal_id": alice.principal_id}
    assert pool.credential(ours.id, WS, shared)[0]["slot"] == ours.id  # type: ignore[index]
    assert pool.credential(mine.id, WS, personal)[0]["slot"] == mine.id  # type: ignore[index]
    # Another principal's run never gets Alice's personal credential.
    other = {"credential_scope": "personal", "principal_id": owner.principal_id}
    assert pool.credential(mine.id, WS, other) == (None, None)
    # The shared slot, removed and registered again as another workspace's.
    conn.execute("DELETE FROM sortyard.model_credential WHERE id = %s", [ours.id])
    conn.execute(
        "INSERT INTO sortyard.model_credential (id, workspace_id, scope, owner_id, provider,"
        " kind, name, slot) VALUES (%s, %s, 'workspace', NULL, 'claude', 'key', 'team', %s)",
        [ours.id, OTHER_WS, ours.id],
    )
    assert pool.credential(ours.id, WS, shared) == (None, None)


@requires_postgres
def test_case_4_where_jobs_cannot_read_the_store_a_resolved_run_launches_nothing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deployment whose kernel credential store is not one Jobs read (no credential pool):
    the build run resolves to the workspace's shared Claude key, which its Job cannot be
    given, so no Job is made (none on the lane's secrets instead), and the item says why."""
    import asyncio

    from tests.runtime_harness import Service, drive, world
    from tests.test_credential_precedence import _admit, _first, _people, _resolved, _shared

    received: dict[Any, Any] = {}
    cluster_box: list[Any] = []
    _strict_pods(monkeypatch, cluster_box, received)

    async def run() -> None:
        async with world(tmp_path, adopted=None) as w:
            cluster_box.append(w.cluster)
            w.env["SORTYARD_CREDENTIAL_STORE"] = "registry"
            folk = _people(w, ("olivia", "owner"))
            owner = folk["olivia"][1]
            _shared(w, owner, "claude", "key", "team")
            item = _admit(w, owner, "C4-NOPOOL")

            def done() -> bool:
                return "building" in w.path(item) and w.states().get(item) != "building"

            service = Service(w)
            try:
                await drive(w, service, done, "the build stay answered")
            finally:
                await service.kill()
            assert _resolved(_first(w, owner, item))[:2] == ("byok/anthropic/team", "workspace")
            got = _as_world(w, owner, "GET", f"/items/{item}/runs")
            stops = [r for r in got.body["items"] if r["from_state"] == "building"]
            assert stops, got.body["items"]
            # Answered at once, as a stay that cannot run (its finding is the kernel's, which
            # an item's read withholds), never as a Job's result.
            for stopped in stops:
                assert stopped["state"] == "decision" and "finding" in stopped["detail"], stopped
            assert not [j for j in w.cluster.objects if j[0] == "job"], "a Job was made"

    asyncio.run(run())
    assert received == {"created": []}
