"""Acceptance (sy-credential-precedence-followup-3; runner doctrine R1, R3): one revision per
credential slot, kept in the database, every write a compare-and-set on it; the sign-in codes
only to the shared-write right; one model credential per Job.

One test (or more) per CASE of the item, and one per finding its last review left open:

- CASE 1: every slot has one monotonic revision in the database; storing, rotating and removing
  a credential each move it up, as a compare-and-set in the transaction that writes; a writer
  holding an earlier revision (a sign-in started before a rotation) is refused.
- CASE 2: a removal bumps the revision and leaves a tombstone: a sign-in Job's store that lands
  after it, however late, and any retry of it, is refused and the slot stays removed; a new
  sign-in after the removal gets a new revision and stores.
- CASE 3: a sign-in Job is given its revision once, at launch: a launch retry after a lost
  answer, a flow whose channel was reset, a flow a listing expired, or a launcher pass that read
  the request late never re-reads, restores or reuses one.
- CASE 4: another workspace's sign-in cannot write a workspace's slot: refused at write time by
  revision and owner, whatever its flow's row says.
- CASE 5: a pending sign-in's device code is shown only to the shared-write right.
- CASE 6: a resolved Job's agent carries exactly one model credential reference, the resolved
  one, whatever alias, mapping or template import reads another; lane entries that read none
  pass as the lane configures them.
- Finding slot-value-and-revision-commit-separately: a value and its revision take effect in one
  transaction: a sign-in's store whose value write fails moves neither.
- Finding missing-fenced-refresh: two writes holding one revision cannot both land, and a write
  that gives no revision never re-creates a removed credential.
- Finding model-alias-passes-filter: R1 knows a credential Secret by its label, never by
  sampling its value: an alias reading one is dropped whatever its value looks like at launch.

Through the product's entry points: the API over HTTP (bearer tokens and browser sessions), the
kernel service (its sign-in launcher, its lane runtime and worker launcher) and the sign-in
Job's code, on the strict Kubernetes, GitHub and Codex fakes.
"""

from __future__ import annotations

import base64
import json
import pathlib
import sys
import threading
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from sortyard import principals as p
from sortyard.lane.jobs import JobsError, KubeJobs
from sortyard.secrets.kubernetes import STAGING, KubernetesCredentialStore
from sortyard.services.claude_signin import CHANNEL, Channel, notes_of, swap
from sortyard.services.sign_in_launcher import job_name
from tests.api_harness import OTHER_WS, WS, Api, running_api
from tests.pg import requires_postgres
from tests.test_api_credentials import removal
from tests.test_claude_signin import (
    KEY,
    START,
    client,
    cluster_of,
    given_revision,
    launcher,
    poll,
    run_job,
    until,
)

SYSTEM = {"kind": "system", "id": "test"}
CODEX = "/credentials/byos/codex/sign-in"


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    yield from running_api()


def _value(cluster: Any, conninfo: str, slot: str) -> bytes | None:
    """The value ``slot`` holds now (R3): the one file of the value object its pointer in the
    database names, read from the credentials namespace; None when it holds none."""
    with psycopg.connect(conninfo) as conn:
        row = conn.execute(
            "SELECT pointer FROM sortyard.credential_slot WHERE slot = %s", [slot]
        ).fetchone()
    if row is None or row[0] is None:
        return None
    made = cluster.credential_values[("secret", row[0])]
    assert made["immutable"] is True
    ((_, data),) = made["data"].items()
    return base64.b64decode(data)


def _stored(api: Api, name: str) -> bytes | None:
    return _value(cluster_of(api), api.conninfo, f"byos/claude/{name}")


def _staged(api: Api, name: str) -> bool:
    """Whether a token for ``name`` is staged in the staging Secret."""
    staging = cluster_of(api).get("secret", STAGING).get("data") or {}
    return any(
        json.loads(base64.b64decode(raw))["slot"] == f"byos/claude/{name}"
        for raw in staging.values()
        if raw
    )


def _slot(api: Api, slot: str) -> tuple[int, str | None, bool] | None:
    """The slot's row: its revision, the workspace holding it, whether it is a tombstone."""
    with api.db() as conn:
        row = conn.execute(
            "SELECT revision, workspace_id, deleted FROM sortyard.credential_slot WHERE slot = %s",
            [slot],
        ).fetchone()
    return (int(row[0]), row[1], bool(row[2])) if row else None


def _listed(api: Api, slot: str) -> int | None:
    """The revision listCredentials gives with the value at ``slot`` (what a rotation or a
    keeper's refresh gives back, R3); None when the slot is not listed."""
    kind, _, name = slot.rpartition("/")
    got = api.ws("GET", "/credentials", "admin")
    assert got.status == 200, got.body
    for entry in got.body["kinds"]:
        for credential in entry["credentials"]:
            if entry["kind"] == kind and credential["name"] == name:
                return credential["revision"]  # type: ignore[no-any-return]
    return None


def _rotation(api: Api, slot: str, files: dict[str, str]) -> dict[str, Any]:
    """A rotation's body: the files and the revision listed with the value it replaces."""
    return {"files": files, "revision": _listed(api, slot)}


def _flow_revision(api: Api, flow: str) -> int | None:
    with api.db() as conn:
        row = conn.execute(
            "SELECT revision FROM sortyard.sign_in_flow WHERE flow_id = %s", [flow]
        ).fetchone()
    return None if row is None or row[0] is None else int(row[0])


def _started(api: Api, name: str) -> str:
    """A Claude sign-in of ``name`` started from the API and launched by the kernel service."""
    started = api.ws("POST", START, "admin", {"name": name})
    assert started.status == 201, started.body
    flow = str(started.body["flow_id"])
    launcher(cluster_of(api)).pass_once()
    return flow


def _signed_in(api: Api, name: str) -> str:
    """A completed Claude sign-in of ``name``: the slot holds the workspace's token."""
    flow = _started(api, name)
    thread, ended = run_job(cluster_of(api), flow, name)
    until(lambda: poll(api, flow).get("authorize_url"))
    assert api.ws("POST", f"{START}/{flow}", "admin", {"code": "good-code"}).status == 200
    thread.join(timeout=30)
    assert ended == [0]
    assert poll(api, flow)["state"] == "complete"
    launcher(cluster_of(api)).pass_once()
    return flow


def _end_flow(api: Api, flow: str) -> None:
    """End ``flow`` (its row and the channel), so the next sign-in may start."""
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.sign_in_flow SET state = 'failed', reason = 'ended by the test',"
            " ended_at = now() WHERE flow_id = %s AND state = 'pending'",
            [flow],
        )
    swap(client(cluster_of(api)), lambda n: True, {"flow": flow, "state": "stopped"})


def _late_store(api: Api, flow: str, name: str, held: int, token: bytes) -> None:
    """What a sign-in Job of ``flow`` holding revision ``held`` sends, late: its staged token
    (the Job's own store call, `KubernetesCredentialStore.stage`, on the Job's account), then
    the kernel service's next pass."""
    jobs = client(cluster_of(api))
    KubernetesCredentialStore(jobs).stage(f"byos/claude/{name}", {KEY: token}, flow, held)
    launcher(cluster_of(api)).pass_once()


class _HeldWrite:
    """A sign-in Job's client whose PATCH of the staging Secret (its staged token) is
    held in flight: the request (as sent) is kept, the Job waits until `go`, then its client
    times out. The cluster gets the request only when `land` sends it, late, as it was sent."""

    def __init__(self, cluster: Any) -> None:
        self.cluster = cluster
        self.arrived, self.go = threading.Event(), threading.Event()
        self.sent: list[tuple[str, Any, dict[str, Any]]] = []

    def client(self) -> Any:
        held = self

        class Held(KubeJobs):
            def _call(self, method: str, path: str, body: Any = None, **kw: Any) -> Any:
                if method == "PATCH" and path.endswith(f"/secrets/{STAGING}"):
                    held.sent.append((path, body, kw))
                    held.arrived.set()
                    held.go.wait(30)
                    raise JobsError(f"{method} {path} failed: TimeoutError")
                return super()._call(method, path, body, **kw)

        cluster = self.cluster
        return Held(cluster.url, cluster.namespace, token=lambda: cluster.token)

    def land(self) -> Any:
        (path, body, kw) = self.sent[-1]
        return client(self.cluster)._call("PATCH", path, body, **kw)


def _run_held_job(api: Api, held: _HeldWrite, flow: str, name: str) -> Any:
    """The sign-in Job (claude_signin.run) against the fake CLI, on `held`'s client, holding
    the revision the kernel service gave it (its Job's environment)."""
    return _run_job_on(api, held.client(), flow, name)


def _run_job_on(api: Api, jobs: Any, flow: str, name: str) -> Any:
    """The sign-in Job (claude_signin.run) against the fake CLI, on the client ``jobs``, holding
    the revision the kernel service gave it (its Job's environment); no kernel pass after it."""
    from sortyard.services import claude_signin
    from tests import fake_claude_cli

    ended: list[Any] = []
    given = given_revision(cluster_of(api), flow)

    def job() -> None:
        ended.append(
            claude_signin.run(
                Channel(jobs, flow, given),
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


# --- CASE 1 -----------------------------------------------------------------------------------


@requires_postgres
def test_case_1_every_write_moves_the_slots_one_revision_and_a_stale_writer_is_refused(
    api: Api,
) -> None:
    """Storing, rotating and removing an API key each move the slot's revision strictly up;
    a Codex sign-in given the slot's revision at its start, whose store comes after a rotation
    of that slot, is refused: the rotation's value stays, and the flow says why. The database
    keeps the revision monotonic: it never goes down and the row is never deleted."""
    path = "/credentials/byok/anthropic/c1"
    seen: list[tuple[int, str | None, bool]] = []
    steps: tuple[tuple[str, dict[str, Any] | None], ...] = (
        ("PUT", {"files": {"ANTHROPIC_API_KEY": "sk-c1-first"}}),
        ("PUT", None),  # a rotation: with the revision listed with the value (`_rotation`)
        ("DELETE", None),
        ("PUT", {"files": {"ANTHROPIC_API_KEY": "sk-c1-again"}}),
    )
    for method, body in steps:
        if method == "PUT" and body is None:
            body = _rotation(api, "byok/anthropic/c1", {"ANTHROPIC_API_KEY": "sk-c1-rotated"})
        elif method == "PUT" and seen and seen[-1][2]:
            # Added again after the removal: with the removed name's revision (R3).
            body = {**(body or {}), "revision": seen[-1][0]}
        # A removal gives the revision it read too (`removal`).
        got = api.ws(method, removal(api, path) if method == "DELETE" else path, "admin", body)
        assert got.status in (200, 201, 204), got.body
        found = _slot(api, "byok/anthropic/c1")
        assert found is not None
        seen.append(found)
    revisions = [r for r, _, _ in seen]
    assert revisions == sorted(set(revisions)), revisions  # strictly greater each time
    assert [d for _, _, d in seen] == [False, False, True, False]
    assert seen[2][1] is None and seen[3][1] == WS

    # A Codex sign-in is given its revision as it starts; the slot is rotated before its store.
    codex = api.codex
    assert codex is not None
    started = api.ws("POST", CODEX, "admin", {"name": "c1"})
    assert started.status == 201, started.body
    flow = started.body["flow_id"]
    given = _flow_revision(api, flow)
    assert given == _slot(api, "byos/codex/c1")[0]  # type: ignore[index]
    rotated = api.ws(
        "PUT", "/credentials/byos/codex/c1", "admin", {"files": {"auth.json": '{"tokens":{}}'}}
    )
    assert rotated.status == 201, rotated.body
    assert _slot(api, "byos/codex/c1")[0] > given  # type: ignore[index,operator]
    codex.approve(started.body["user_code"])
    done = api.ws("GET", f"{CODEX}/{flow}", "admin")
    assert done.status == 200 and done.body["state"] == "failed", done.body
    assert "refused" in done.body["reason"], done.body
    assert _value(cluster_of(api), api.conninfo, "byos/codex/c1") == b'{"tokens":{}}'

    with api.db() as conn, pytest.raises(psycopg.errors.RaiseException):
        conn.execute(
            "UPDATE sortyard.credential_slot SET revision = revision - 1 WHERE slot = %s",
            ["byok/anthropic/c1"],
        )
    with api.db() as conn, pytest.raises(psycopg.errors.RaiseException):
        conn.execute("DELETE FROM sortyard.credential_slot WHERE slot = %s", ["byok/anthropic/c1"])


# --- CASE 2 -----------------------------------------------------------------------------------


@requires_postgres
def test_case_2_a_removal_leaves_a_tombstone_no_late_store_or_retry_writes_past(
    api: Api,
) -> None:
    """The workspace's Claude credential is being signed in again when it is removed. The
    removal goes through (no sign-in holds it) and bumps the slot's revision; the sign-in Job's
    store, held in flight and landing after the removal, is refused by the kernel service, and
    so is the same store sent again (a retry) and a refresh carrying any earlier revision: the
    slot stays removed. A new sign-in after the removal gets a new revision and stores."""
    name, path = "c2", "/credentials/byos/claude/c2"
    cluster = cluster_of(api)
    first = _signed_in(api, name)
    assert _stored(api, name) is not None
    before = _slot(api, f"byos/claude/{name}")
    assert before is not None and before[1:] == (WS, False)

    flow = _started(api, name)
    given = given_revision(cluster, flow)
    assert given == _flow_revision(api, flow) and given > before[0]
    held = _HeldWrite(cluster)
    thread, ended = _run_held_job(api, held, flow, name)
    until(lambda: poll(api, flow).get("authorize_url"))
    assert api.ws("POST", f"{START}/{flow}", "admin", {"code": "good-code"}).status == 200
    assert held.arrived.wait(30)  # the Job sent its store, and it is in flight

    removed = api.ws("DELETE", removal(api, path), "admin")
    assert removed.status == 204, removed.body
    tomb = _slot(api, f"byos/claude/{name}")
    assert tomb is not None and tomb[0] > given and tomb[1:] == (None, True)
    held.go.set()
    thread.join(timeout=30)
    assert ended == [1]

    held.land()  # the Job's store lands, late
    launcher(cluster).pass_once()
    assert _stored(api, name) is None and not _staged(api, name)
    held.land()  # ... and again (a retry of the same request)
    launcher(cluster).pass_once()
    assert _stored(api, name) is None and not _staged(api, name)
    for earlier in (before[0], given, tomb[0] - 1):  # a refresh or a store of any earlier one
        _late_store(api, flow, name, earlier, b"sk-ant-oat01-late")
        _late_store(api, first, name, earlier, b"sk-ant-oat01-late")
    assert _stored(api, name) is None and not _staged(api, name)
    assert _slot(api, f"byos/claude/{name}") == tomb  # refused writes move nothing
    assert api.ws("GET", "/credentials", "admin").status == 200
    poll(api, flow)

    # A new sign-in after the removal gets a new revision, and stores.
    again = _signed_in(api, name)
    assert (_flow_revision(api, again) or 0) > tomb[0]
    assert _stored(api, name) is not None
    assert _slot(api, f"byos/claude/{name}")[1:] == (WS, False)  # type: ignore[index]
    assert not cluster.violations


# --- CASE 3 -----------------------------------------------------------------------------------


@requires_postgres
def test_case_3_a_launch_retry_after_a_lost_answer_never_gets_a_revision_again(
    api: Api,
) -> None:
    """The kernel service's pass gives the flow its revision and asks for its Job, and the
    answer is lost. The credential is removed. The next pass finds the Job and lets it go on
    with the revision it was given (never a new one, never the slot's current one): the Job's
    store is refused and the slot stays removed."""
    name = "c3-retry"
    cluster = cluster_of(api)
    _signed_in(api, name)
    started = api.ws("POST", START, "admin", {"name": name})
    assert started.status == 201, started.body
    flow = started.body["flow_id"]

    class LostAnswer(KubeJobs):
        def _call(self, method: str, path: str, body: Any = None, **kw: Any) -> Any:
            answer = super()._call(method, path, body, **kw)
            if method == "POST" and path.endswith("/jobs"):
                raise JobsError(f"{method} {path} failed: TimeoutError")  # after it landed
            return answer

    jobs = LostAnswer(cluster.url, cluster.namespace, token=lambda: cluster.token)
    lost = launcher(cluster)
    lost._client = jobs
    with pytest.raises(JobsError):
        lost.pass_once()
    given = _flow_revision(api, flow)
    assert given is not None and given_revision(cluster, flow) == given
    assert api.ws("DELETE", removal(api, f"/credentials/byos/claude/{name}"), "admin").status == 204
    removed = _slot(api, f"byos/claude/{name}")
    launcher(cluster).pass_once()  # the retry: the Job is there, it goes on
    launcher(cluster).pass_once()
    assert notes_of(cluster.get("secret", CHANNEL))["state"] == "starting"
    assert _flow_revision(api, flow) == given == given_revision(cluster, flow)
    assert _slot(api, f"byos/claude/{name}") == removed  # no pass gave anything again
    thread, ended = run_job(cluster, flow, name)
    until(lambda: poll(api, flow).get("authorize_url"))
    assert api.ws("POST", f"{START}/{flow}", "admin", {"code": "good-code"}).status == 200
    thread.join(timeout=30)
    assert ended == [0]  # it staged its token, which the kernel service refused
    failed = poll(api, flow)
    assert failed["state"] == "failed" and "refused" in failed["reason"], failed
    assert _stored(api, name) is None and not _staged(api, name)


@requires_postgres
@pytest.mark.parametrize("race", ["channel-reset", "expired-by-listing", "admitted-late"])
def test_case_3_no_reviewed_race_restores_or_reuses_a_revision(api: Api, race: str) -> None:
    """The races the -2 rounds reviewed. A pending flow whose channel was reset (recreated
    without it), a flow a listing marked expired while its Job stores, and a launcher pass that
    read the request before another pass launched it: whatever the channel, the flow's row or
    the pass says, a store of the revision the Job was given, landing after a removal, is
    refused, and no pass gives the flow a revision again."""
    name = f"c3-{race}"
    cluster = cluster_of(api)
    _signed_in(api, name)
    started = api.ws("POST", START, "admin", {"name": name})
    assert started.status == 201, started.body
    flow = started.body["flow_id"]
    early = launcher(cluster)  # a pass that read `requested` before the one that launches
    found = cluster.get("secret", CHANNEL)
    launcher(cluster).pass_once()
    given = _flow_revision(api, flow)
    assert given is not None and given_revision(cluster, flow) == given
    if race == "channel-reset":
        swap(
            client(cluster),
            lambda n: True,
            {"flow": None, "state": None, "name": None, "authorize-url": None},
        )
    elif race == "expired-by-listing":
        with api.db() as conn:
            conn.execute(
                "UPDATE sortyard.sign_in_flow SET expires_at = now() - interval '1 minute'"
                " WHERE flow_id = %s",
                [flow],
            )
        assert api.ws("GET", "/subscriptions", "admin").status == 200
    else:
        # The early pass's request lands now: it claims nothing and gives nothing.
        swap(client(cluster), lambda n: True, {"state": notes_of(found).get("state")})
        early.pass_once()
    assert api.ws("DELETE", removal(api, f"/credentials/byos/claude/{name}"), "admin").status == 204
    removed = _slot(api, f"byos/claude/{name}")
    assert removed is not None and removed[0] > given
    for _ in range(2):
        launcher(cluster).pass_once()
    assert _flow_revision(api, flow) == given
    _late_store(api, flow, name, given, b"sk-ant-oat01-late")
    assert _stored(api, name) is None and not _staged(api, name)
    assert _slot(api, f"byos/claude/{name}") == removed
    _end_flow(api, flow)


@requires_postgres
def test_case_2_a_first_sign_in_removed_before_its_store_or_its_launch_writes_nothing(
    api: Api,
) -> None:
    """A credential never signed in before. Its first Codex sign-in is given the slot's
    revision as it starts; the credential is removed before the person approves: the removal
    leaves a tombstone, and the approved sign-in's store is refused. A first Claude sign-in is
    accepted, and the credential removed before the kernel service's pass launches it: the
    pass gives it no revision and launches no Job, and nothing is stored."""
    codex = api.codex
    assert codex is not None
    started = api.ws("POST", CODEX, "admin", {"name": "c2-first"})
    assert started.status == 201, started.body
    flow = started.body["flow_id"]
    given = _flow_revision(api, flow)
    assert given is not None
    removed = api.ws("DELETE", "/credentials/byos/codex/c2-first", "admin")
    assert removed.status == 204, removed.body
    tomb = _slot(api, "byos/codex/c2-first")
    assert tomb is not None and tomb[0] > given and tomb[2] is True
    codex.approve(started.body["user_code"])
    done = api.ws("GET", f"{CODEX}/{flow}", "admin")
    assert done.status == 200 and done.body["state"] == "failed", done.body
    assert _value(cluster_of(api), api.conninfo, "byos/codex/c2-first") is None
    assert _slot(api, "byos/codex/c2-first") == tomb

    name = "c2-first-launch"
    cluster = cluster_of(api)
    accepted = api.ws("POST", START, "admin", {"name": name})
    assert accepted.status == 201, accepted.body
    late = accepted.body["flow_id"]
    gone = api.ws("DELETE", f"/credentials/byos/claude/{name}", "admin")
    assert gone.status == 204, gone.body
    launcher(cluster).pass_once()  # the launch, after the removal
    assert job_name(late) not in cluster.names("job")
    assert _flow_revision(api, late) is None
    assert _stored(api, name) is None
    assert poll(api, late)["state"] == "failed"
    _end_flow(api, late)


# --- CASE 4 -----------------------------------------------------------------------------------


@requires_postgres
def test_case_4_another_workspaces_signin_cannot_write_the_slot_whatever_its_row_says(
    api: Api,
) -> None:
    """Workspace A holds its Claude credential. A sign-in of workspace B for the same slot
    (its flow row recorded as though B's start went through, with every record of time in its
    favour) is refused when the kernel service launches it; and a store of B's flow that
    carries the slot's current revision itself is refused at the write, by the slot's owner:
    A's value stays."""
    name = "c4"
    cluster = cluster_of(api)
    _signed_in(api, name)
    mine = _stored(api, name)
    slot = f"byos/claude/{name}"
    held = _slot(api, slot)
    assert held is not None and held[1] == WS
    flow = "claude-c4-other-workspace"
    with api.db() as conn:
        conn.execute(
            "INSERT INTO sortyard.sign_in_flow (workspace_id, flow_id, provider, name, state,"
            " expires_at, created_by, created_at, start_revision) VALUES (%s, %s, 'claude',"
            " %s, 'pending', now() + interval '15 minutes', %s, now() + interval '1 day', %s)",
            [OTHER_WS, flow, name, Jsonb(SYSTEM), held[0]],
        )
    swap(client(cluster), lambda n: True, {"flow": flow, "name": name, "state": "requested"})
    launcher(cluster).pass_once()
    notes = notes_of(cluster.get("secret", CHANNEL))
    assert notes["state"] == "failed" and "another workspace" in notes["reason"], notes
    assert job_name(flow) not in cluster.names("job")
    assert _flow_revision(api, flow) is None and _slot(api, slot) == held

    # B's flow holding the slot's current revision (however it came by it): refused by owner.
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.sign_in_flow SET revision = %s WHERE flow_id = %s", [held[0], flow]
        )
    _late_store(api, flow, name, held[0], b"sk-ant-oat01-workspace-b")
    assert _stored(api, name) == mine and not _staged(api, name)
    assert _slot(api, slot) == held
    _end_flow(api, flow)


# --- CASE 5 -----------------------------------------------------------------------------------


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
def test_case_5_a_pending_signins_code_is_shown_only_to_the_shared_write_right(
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


# --- CASE 6 -----------------------------------------------------------------------------------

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
#: (lane variables, worker secret mapping, Claude template variables, Claude template envFrom).
Alias = tuple[str, dict[str, tuple[str, str] | None], tuple[str, ...], tuple[str, ...]]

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
        # A model credential reaches the agent only from the Job's own copy of the value it
        # was chosen on (R3), and only the one resolved.
        own = f"{root.name}-credential"
        assert all(str(r.get("name", "")) == own for _, r in model_refs), model_refs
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
    alias: Alias = ("", {}, (), ()),
    claude: bool = True,
) -> None:
    """Olivia (owner) and Alice (role=member); review runs on Codex; the workspace's shared
    Claude and OpenAI keys and Alice's personal Claude key, through the API, and the store the
    Jobs read (the worker namespace's Secrets) holding the same credentials, each its own
    value. The lane also declares OPENAI_API_KEY, a lane secret of its own, and its
    MODEL_API_KEY, which the deployment maps to that Secret's OPENAI_API_KEY key: a Job on a
    resolved credential gets none of the lane's model credentials, of whatever kind or name."""
    import functools

    from sortyard.secrets.slots import keys_of
    from tests.fake_jobs import add_credential_secrets
    from tests.fences import Planted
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
    _worker_config(tmp_path, w.cluster.url, {**KEPT, **alias[1]}, alias[2], alias[3])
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
    # Each its own value, written as a new value object the slot's pointer moves to (R3).
    jobs_store = Planted(
        KubernetesCredentialStore(client(w.cluster)),
        functools.partial(psycopg.connect, w.api.conninfo),
    )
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
def test_case_6_each_job_runs_on_its_runs_resolved_credential_and_none_launches_nothing(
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


#: (lane variables, worker secret mapping, Claude template variables): each gives the agent a
#: model credential under a name no model variable has, or by the chart's default reference
#: (None: unmapped). Every case also declares two lane variables that read no model credential
#: (CASE 6d): they reach the Job unchanged.
KEPT = {
    "DEPLOY_TOKEN": ("deploy-token", "token"),
    "TRACE_LEVEL": ("model-trace-settings", "level"),
    # A setting under a variable named for a provider: R1 decides by what it reads, never by
    # the variable's name.
    "ANTHROPIC_TRACE_LEVEL": ("model-trace-settings", "level"),
}
ALIASES: dict[str, Alias] = {
    # The chart's default, MODEL_API_KEY unmapped: model-api-key/MODEL_API_KEY.
    "default-model-api-key": ("", {"MODEL_API_KEY": None}, (), ()),
    # The documented mapping (charts/sortyard/values.yaml): MODEL_API_KEY -> models/api-key.
    "documented-model-api-key": ("", {"MODEL_API_KEY": ("models", "api-key")}, (), ()),
    # A lane alias: a variable of another name reading the Secret and key the deployment reads
    # MODEL_API_KEY from, under names that say nothing of a model or a provider.
    "lane-alias-deployment-shared": (
        "LLM_KEY",
        {
            "MODEL_API_KEY": ("deployment-shared", "api-key"),
            "LLM_KEY": ("deployment-shared", "api-key"),
        },
        (),
        (),
    ),
    # ... and one reading a Secret named for its provider, another model variable's source.
    "lane-alias-openai-key": (
        "LLM_KEY",
        {"OPENAI_API_KEY": ("openai", "api-key"), "LLM_KEY": ("openai", "api-key")},
        (),
        (),
    ),
    # A lane alias of an OpenAI key in a Secret and key no other mapping reads (no canonical
    # OPENAI_API_KEY mapping to openai/api-key): nothing of the deployment's mappings says so.
    "lane-alias-unmapped-openai": ("LLM_KEY", {"LLM_KEY": ("openai", "api-key")}, (), ()),
    # A lane alias of an OpenAI key under an OpenAI key's own name in a Secret of any naming.
    "lane-alias-keyed-openai": (
        "LLM_KEY",
        {"LLM_KEY": ("deployment-shared", "OPENAI_API_KEY")},
        (),
        (),
    ),
    # A lane variable that reads the workspace's named OpenAI credential from its kind's
    # Secret in the credential store.
    "lane-alias-named-openai": (
        "TEAM_OPENAI",
        {"TEAM_OPENAI": ("sortyard-credential-byok-openai", "team.OPENAI_API_KEY")},
        (),
        (),
    ),
    # Variables the Claude template itself declares (one read from the models Secret, one an
    # alias of the lane's MODEL_API_KEY source, and MODEL_API_KEY by the default reference),
    # and Secrets it imports whole (envFrom): two holding model credentials, and one holding
    # none, whose keys the kernel cannot see: no import reaches a model-credential Job.
    "template-import": (
        "",
        {
            "MODEL_API_KEY": None,
            "CLAUDE_FALLBACK": ("models", "claude"),
            "LLM_KEY": ("model-api-key", "MODEL_API_KEY"),
        },
        ("CLAUDE_FALLBACK", "LLM_KEY", "MODEL_API_KEY"),
        ("deployment-shared", "models", "trace-bundle"),
    ),
}


@requires_postgres
@pytest.mark.parametrize("alias", sorted(ALIASES))
def test_case_6_a_resolved_job_gets_only_its_credential_whatever_alias_reads_the_store(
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
    # The kernel read the value of no lane Secret to decide (R1 decides by reference and by
    # a credential Secret's label, read as metadata): never sampled one.
    assert cluster_box[0].lane_secret_reads == []
    # CASE 6d: the lane variables that read no model credential reach the agent unchanged, and
    # so does its limit.
    env = received[("env", "C4-ALIAS", "build")]
    for name, (secret, key) in KEPT.items():
        assert env[name] == {"name": secret, "key": key}, env
    assert int(env["SORTYARD_LIMIT_SECONDS"]) > 0, env
    # What the agent process held: the resolved credential, its one model credential, and the
    # declared non-credentials (CASE 6d), imports included (CASE 6c).
    assert received[("process", "C4-ALIAS", "build")] == {
        "ANTHROPIC_API_KEY": values["byok/anthropic/team"]
    }
    held = received[("held", "C4-ALIAS", "build")]
    assert (held["DEPLOY_TOKEN"], held["TRACE_LEVEL"]) == ("not-a-model-credential", "debug")
    assert held["ANTHROPIC_TRACE_LEVEL"] == "debug"
    if ALIASES[alias][3]:
        # No import reaches it: what an imported Secret holds is not seen here.
        assert received[("envFrom", "C4-ALIAS", "build")] == []
        assert "TRACE_SAMPLE" not in held


def _as_world(w: Any, token: str, method: str, rest: str, body: Any = None) -> Any:
    return w.api.call(method, f"/v1/workspaces/{WS}{rest}", body=body, token=token)


# --- Finding slot-value-and-revision-commit-separately ------------------------------------------


class _ValueWriteFails(KubeJobs):
    """The kernel service's client whose creates of a value object in the credentials namespace
    fail (503) while ``failures`` lasts: a store write that fails after the token was staged."""

    failures: int = 0

    def in_namespace(self, namespace: str) -> KubeJobs:
        made = _ValueWriteFails(self.base_url, namespace, token=self.token)
        made.owner = self  # type: ignore[attr-defined]
        return made

    def _call(self, method: str, path: str, body: Any = None, **kw: Any) -> Any:
        owner = getattr(self, "owner", self)
        credentials = "/namespaces/sortyard-credentials/secrets" in path
        if method == "POST" and credentials and owner.failures:
            owner.failures -= 1
            raise JobsError(f"{method} {path} failed: 503 Service Unavailable")
        return super()._call(method, path, body, **kw)


@requires_postgres
def test_finding_slot_value_and_revision_commit_separately_a_failed_store_moves_nothing(
    api: Api,
) -> None:
    """The workspace's Claude credential is signed in again; the new sign-in's Job stages its
    token, and the kernel service's write of it fails (the store answers 503). Neither the
    value nor the revision moved: the listing shows the old value at the revision it had, a
    rotation holding that revision would be the next write, and the token stays staged. The
    next pass writes the token and moves the revision once, in one transaction."""
    import functools

    from sortyard.services.sign_in_launcher import SignInLauncher
    from tests.test_claude_signin import CONNINFO, IMAGE

    name = "f-commit"
    slot = f"byos/claude/{name}"
    cluster = cluster_of(api)
    _signed_in(api, name)
    old_value = _stored(api, name)
    flow = _started(api, name)
    thread, ended = _run_job_on(api, client(cluster), flow, name)  # no kernel pass after it
    until(lambda: poll(api, flow).get("authorize_url"))
    assert api.ws("POST", f"{START}/{flow}", "admin", {"code": "good-code"}).status == 200
    thread.join(timeout=30)
    assert ended == [0] and _staged(api, name)
    before, listed = _slot(api, slot), _listed(api, slot)

    jobs = _ValueWriteFails(cluster.url, cluster.namespace, token=lambda: cluster.token)
    jobs.failures = 1
    connect = functools.partial(psycopg.connect, CONNINFO[id(cluster)])
    failing = SignInLauncher(jobs, IMAGE, "sy-sortyard-sign-in", connect)
    with pytest.raises(JobsError):
        failing.pass_once()
    # Nothing took effect: the same value, the same revision, listed as before.
    assert _stored(api, name) == old_value and _slot(api, slot) == before
    assert _listed(api, slot) == listed
    assert _staged(api, name)
    failing.pass_once()  # the store answers again
    assert _stored(api, name) is not None and not _staged(api, name)
    after = _slot(api, slot)
    assert after is not None and before is not None and after[0] == before[0] + 1
    with api.db() as conn:
        row = conn.execute(
            "SELECT writer FROM sortyard.credential_slot WHERE slot = %s", [slot]
        ).fetchone()
    assert row is not None
    (writer,) = row
    assert writer == flow  # the token's own write, one revision on
    assert poll(api, flow)["state"] == "complete"


# --- Finding missing-fenced-refresh -------------------------------------------------------------


@requires_postgres
def test_finding_missing_fenced_refresh_one_revision_takes_one_write_and_none_recreates(
    api: Api,
) -> None:
    """Two keepers refresh the workspace's API key, each holding the revision listed with it:
    the first lands, the second is refused (409 stale_revision), so one revision never takes
    two values. The key is removed; a write that gives no revision (a late keeper, a client
    that never read the listing) is refused (409 revision_required) and the slot stays
    removed; a write giving the removed name's listed revision adds it again."""
    slot, path = "byok/anthropic/f-refresh", "/credentials/byok/anthropic/f-refresh"
    assert api.ws("PUT", path, "admin", {"files": {"ANTHROPIC_API_KEY": "sk-0"}}).status == 201
    held = _listed(api, slot)
    assert isinstance(held, int)
    first = {"files": {"ANTHROPIC_API_KEY": "sk-first"}, "revision": held}
    second = {"files": {"ANTHROPIC_API_KEY": "sk-second"}, "revision": held}
    assert api.ws("PUT", path, "admin", first).status == 200
    late = api.ws("PUT", path, "admin", second)
    assert (late.status, late.body["reason_code"]) == (409, "stale_revision"), late.body
    cluster = cluster_of(api)
    assert _value(cluster, api.conninfo, slot) == b"sk-first"
    afresh = api.ws("PUT", path, "admin", {"files": {"ANTHROPIC_API_KEY": "sk-afresh"}})
    assert (afresh.status, afresh.body["reason_code"]) == (409, "revision_required"), afresh.body

    # A removal is fenced too: without the revision it read, or with an earlier one, it is
    # refused and the value written since stays.
    bare = api.ws("DELETE", path, "admin")
    assert (bare.status, bare.body["reason_code"]) == (409, "revision_required"), bare.body
    old = api.ws("DELETE", f"{path}?revision={held}", "admin")
    assert (old.status, old.body["reason_code"]) == (409, "stale_revision"), old.body
    assert _value(cluster, api.conninfo, slot) == b"sk-first"
    assert api.ws("DELETE", f"{path}?revision={_listed(api, slot)}", "admin").status == 204
    tomb = _slot(api, slot)
    assert tomb is not None and tomb[2] is True
    again = api.ws("PUT", path, "admin", {"files": {"ANTHROPIC_API_KEY": "sk-recreated"}})
    assert (again.status, again.body["reason_code"]) == (409, "revision_required"), again.body
    stale = api.ws("PUT", path, "admin", {**first, "revision": held + 1})
    assert (stale.status, stale.body["reason_code"]) == (409, "stale_revision"), stale.body
    assert _value(cluster, api.conninfo, slot) is None and _slot(api, slot) == tomb
    # The listing names the removed credential with the revision a new write of it gives.
    (kind,) = [
        k
        for k in api.ws("GET", "/credentials", "admin").body["kinds"]
        if k["kind"] == "byok/anthropic"
    ]
    (removed,) = [r for r in kind["removed"] if r["name"] == "f-refresh"]
    assert removed["revision"] == tomb[0]
    body = {"files": {"ANTHROPIC_API_KEY": "sk-new"}, "revision": removed["revision"]}
    assert api.ws("PUT", path, "admin", body).status == 201
    assert _value(cluster, api.conninfo, slot) == b"sk-new"


# --- Finding model-alias-passes-filter ----------------------------------------------------------


@requires_postgres
def test_finding_model_alias_passes_filter_a_labelled_secret_is_dropped_whatever_it_holds(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lane alias reads a credential Secret (it carries the credential label) under names
    that say nothing of a model, and at launch it holds a value that looks like no model key
    (a Bearer header, as a rotation in flight might leave it). R1 knows the Secret by its label,
    read as metadata: the alias is dropped, the Job's agent carries the resolved credential
    alone, and no lane Secret's value is read to decide."""
    import asyncio

    from sortyard.secrets.kubernetes import LABEL
    from tests.runtime_harness import Service, drive, world
    from tests.test_credential_precedence import _admit

    received: dict[Any, Any] = {}
    cluster_box: list[Any] = []
    values = {
        "byok/anthropic/team": "sk-shared-anthropic",
        "byok/openai/team": "sk-shared-openai",
    }
    _strict_pods(monkeypatch, cluster_box, received, values)
    folk: dict[str, Any] = {}
    alias: Alias = ("RELAY_TOKEN", {"RELAY_TOKEN": ("relay-bundle", "token")}, (), ())

    async def run() -> None:
        async with world(tmp_path, adopted=None) as w:
            cluster_box.append(w.cluster)
            _c4_world(w, tmp_path, folk, values, alias)
            w.cluster.add_secret("relay-bundle", {"token": "Bearer not-a-key-right-now"})
            w.cluster.objects[("secret", "relay-bundle")]["metadata"]["labels"] = {LABEL: "true"}
            item = _admit(w, folk["olivia"][1], "F-ALIAS")

            def done() -> bool:
                return (item, "build") in received or _left_building(w, item)

            service = Service(w)
            try:
                await drive(w, service, done, "the item's build Job ran")
            finally:
                await service.kill()

    asyncio.run(run())
    assert received[("F-ALIAS", "build")] == {"ANTHROPIC_API_KEY": values["byok/anthropic/team"]}
    env = received[("env", "F-ALIAS", "build")]
    assert "RELAY_TOKEN" not in env, env
    assert "RELAY_TOKEN" not in received[("held", "F-ALIAS", "build")]
    assert cluster_box[0].lane_secret_reads == []
