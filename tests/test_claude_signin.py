"""Acceptance (sy-claude-signin): Claude Code sign-in from the API, by authorize URL and code.

- start reports the authorize URL from a fake CLI, submit completes and the token lands in the
  store and in no API answer;
- a wrong code fails with a fixed reason (never the CLI's text, which quotes the code), a second
  start while one runs is 409, and cancel deletes the Job;
- a cancelled flow's Job writes nothing more, and a new start waits until it is stopped;
- the URL and the token are read whole when the terminal delivers them in pieces;
- a token stored in time completes the flow even when polled after its deadline;
- a workspace-wide operator signs in, cancels and removes the credential as an admin does, and
  a viewer does none of it (SY-DEC-033).

Every part is the real one: the API (over Postgres), the kernel service's launcher, and the
sign-in Job's code (`sortyard-worker sign-in claude`, run here in a thread with
`tests/fake_claude_cli.py` as `claude setup-token` under a real pseudo-terminal), all talking to
the strict Kubernetes fake: the channel Secret, the credential Secret and the Job. The API holds
no Job rights and never reads a Secret's data; the token goes from the Job to the store.
"""

from __future__ import annotations

import base64
import functools
import json
import pathlib
import sys
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest

from sortyard.lane.jobs import KubeJobs
from sortyard.secrets.kubernetes import STAGING, KubernetesCredentialStore
from sortyard.services import claude_signin
from sortyard.services.claude_signin import (
    CHANNEL,
    CODE_KEY,
    PREFIX,
    ApiChannel,
    Channel,
    notes_of,
    swap,
)
from sortyard.services.sign_in_launcher import SignInLauncher, job_name
from tests import fake_claude_cli
from tests.api_harness import Api, running_api
from tests.fake_jobs import FakeCluster, add_credential_secrets
from tests.pg import requires_postgres
from tests.test_api_credentials import removal

START = "/credentials/byos/claude/sign-in"
KEY = "CLAUDE_CODE_OAUTH_TOKEN"
IMAGE = "registry.test/worker@sha256:" + "c" * 64


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    yield from running_api()


#: Whose Claude account the person says it is.
ACCOUNT = "team@claude.example"


def cluster_of(api: Api) -> FakeCluster:
    assert api.cluster is not None
    CONNINFO[id(api.cluster)] = api.conninfo
    return api.cluster


def client(cluster: FakeCluster) -> KubeJobs:
    return KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)


def launcher(cluster: FakeCluster) -> SignInLauncher:
    """The kernel service's launcher, on the database of the API that made ``cluster``."""
    conninfo = CONNINFO[id(cluster)]
    return SignInLauncher(
        client(cluster), IMAGE, "sy-sortyard-sign-in", functools.partial(psycopg.connect, conninfo)
    )


#: The database of each API's cluster (`cluster_of`): the kernel service's launcher keeps the
#: slots' revisions there (R3).
CONNINFO: dict[int, str] = {}


def given_revision(cluster: FakeCluster, flow: str) -> int:
    """The revision the kernel service gave the flow's Job, from the Job it created (its
    SORTYARD_SIGN_IN_REVISION, as the pod's environment has it); 0 with no Job."""
    if job_name(flow) not in cluster.names("job"):
        return 0
    (container,) = cluster.get("job", job_name(flow))["spec"]["template"]["spec"]["containers"]
    env = {e["name"]: e["value"] for e in container["env"]}
    return int(env["SORTYARD_SIGN_IN_REVISION"])


def job_over(cluster: FakeCluster, flow: str, exit_code: int = 1) -> None:
    """The sign-in Job's pod of `flow` ends with `exit_code`, and the kernel service sees it."""
    cluster.finish(job_name(flow), "", exit_code, container="sign-in")
    launcher(cluster).pass_once()


def run_job(
    cluster: FakeCluster, flow: str, name: str, **env: str
) -> tuple[threading.Thread, list[Any]]:
    """What the sign-in Job runs (claude_signin.run), against the fake CLI: in a thread, as the
    pod would. `ended` gets its exit code."""
    ended: list[Any] = []
    jobs = client(cluster)
    held = given_revision(cluster, flow)

    def job() -> None:
        ended.append(
            claude_signin.run(
                Channel(jobs, flow, held),
                KubernetesCredentialStore(jobs),
                name,
                [sys.executable, fake_claude_cli.__file__, "setup-token"],
                claude_signin.cli_env(
                    {"PATH": "/usr/bin:/bin", "CLAUDE_CODE_OAUTH_TOKEN": "x", **env}, "/tmp"
                ),
                poll_seconds=0.1,
            )
        )
        # The kernel service's next pass stores what the Job staged (or refuses it).
        if ended == [0] and id(cluster) in CONNINFO:
            launcher(cluster).pass_once()

    thread = threading.Thread(target=job, daemon=True)
    thread.start()
    return thread, ended


def until(check: Callable[[], Any], seconds: float = 30) -> Any:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        found = check()
        if found:
            return found
        time.sleep(0.1)
    raise AssertionError("timed out")


def _registered(api: Api, slot: str) -> list[tuple[Any, ...]]:
    """The credential registry's scope and pending flag of `slot` (credential_precedence)."""
    with api.db() as conn:
        rows = conn.execute(
            "SELECT scope, pending FROM sortyard.model_credential WHERE id = %s", [slot]
        ).fetchall()
    return [tuple(r) for r in rows]


def stored(api: Api, cluster: FakeCluster, name: str) -> str | None:
    """The token the Claude credential ``name`` holds now (R3): the value object its slot
    points at in the database, read from the credentials namespace; None when it holds none."""
    with psycopg.connect(api.conninfo) as conn:
        row = conn.execute(
            "SELECT pointer FROM sortyard.credential_slot WHERE slot = %s",
            [f"byos/claude/{name}"],
        ).fetchone()
    if row is None or row[0] is None:
        return None
    value = cluster.credential_values[("secret", row[0])]
    assert value["immutable"] is True
    return base64.b64decode(value["data"][KEY]).decode()


def poll(api: Api, flow: str, role: str = "admin") -> Any:
    r = api.ws("GET", f"{START}/{flow}", role)
    assert r.status == 200, r.body
    return r.body


@requires_postgres
def test_start_shows_the_authorize_url_and_submit_stores_the_token_in_no_api_answer(
    api: Api,
) -> None:
    cluster = cluster_of(api)
    started = api.ws("POST", START, "admin", {"name": "team"})
    assert started.status == 201, started.body
    flow = started.body["flow_id"]
    assert started.body["state"] == "pending" and started.body["provider"] == "claude"
    # Each step is said in words of its own, by the start, a poll and the listing alike.
    said = [started.body["reason"]]
    for state in ("admitting", "starting"):
        swap(client(cluster), lambda n: True, {"state": state})
        said.append(poll(api, flow)["reason"])
        (listed_flow,) = api.ws("GET", "/subscriptions", "admin").body["pending_sign_ins"]
        assert listed_flow["reason"] == said[-1]
    assert said == ["the sign-in is requested", "preparing the sign-in", "starting the sign-in"]
    # The store fails before the code is handed over: nothing was changed. It fails as the code
    # is handed over: not known. (No Job runs yet to meet the same failures.)
    # A code or a token in the wrong field is no e-mail address: refused, unquoted.
    pasted = api.ws("POST", f"{START}/{flow}", "admin", {"code": "good-code", "account": "a#code"})
    assert pasted.status == 422 and "a#code" not in json.dumps(pasted.body), pasted.body
    code = {"code": "good-code", "account": ACCOUNT}
    submit = functools.partial(api.ws, "POST", f"{START}/{flow}", "admin", code)
    swap(client(cluster), lambda n: True, {"state": "awaiting_code"})
    for method, reason_code in (("GET", "credential_store"), ("PATCH", "outcome_unknown")):
        cluster.refuse_named[(method, "secret", CHANNEL)] = 503
        failed = submit()
        cluster.refuse_named.clear()
        assert failed.status == 503 and failed.body["reason_code"] == reason_code, failed.body
    # Once the code is handed over, a channel that no longer answers reads takes nothing back:
    # the cluster refuses every read of it from the write on.
    cluster.before[("PATCH", f"/secrets/{CHANNEL}")] = lambda: cluster.refuse_named.update(
        {("GET", "secret", CHANNEL): 503}
    )
    handed = submit()
    assert cluster.refuse_named.pop(("GET", "secret", CHANNEL)) == 503
    assert handed.status == 200, handed.body
    assert handed.body["reason"] == "verifying the code with Claude"
    swap(client(cluster), lambda n: True, {"state": "requested"}, {CODE_KEY: None})
    # The kernel service starts the Job, from the configured image under its own account.
    launcher(cluster).pass_once()
    job = cluster.get("job", job_name(flow))
    pod = job["spec"]["template"]["spec"]
    assert pod["serviceAccountName"] == "sy-sortyard-sign-in"
    (container,) = pod["containers"]
    assert container["image"] == IMAGE
    assert container["command"] == ["sortyard-worker", "sign-in", "claude"]
    env = {e["name"]: e["value"] for e in container["env"]}
    assert env["SORTYARD_SIGN_IN_FLOW"] == flow and env["SORTYARD_SIGN_IN_NAME"] == "team"
    thread, ended = run_job(cluster, flow, "team")
    shown = until(lambda: (b := poll(api, flow)).get("authorize_url") and b)
    assert shown["authorize_url"] == fake_claude_cli.URL
    submitted = submit()
    assert submitted.status == 200, submitted.body
    assert submitted.body["reason"] == "verifying the code with Claude"
    thread.join(timeout=30)
    assert ended == [0]
    done = poll(api, flow)
    assert done["state"] == "complete", done
    assert stored(api, cluster, "team") == fake_claude_cli.TOKEN
    # The code was taken and cleared; neither the code nor the token is in the channel, any
    # API answer or the listing.
    channel = cluster.get("secret", CHANNEL)
    assert "code" not in (channel.get("data") or {})
    listed = api.ws("GET", "/subscriptions", "admin").body
    for text in (json.dumps(channel), json.dumps([started.body, shown, submitted.body, done])):
        assert fake_claude_cli.TOKEN not in text
    assert fake_claude_cli.TOKEN not in json.dumps(listed)
    (claude,) = [i for i in listed["items"] if i["provider"] == "claude"]
    (credential,) = claude["credentials"]
    assert credential["name"] == "team" and credential["state"] == "valid"
    assert credential["access_expires_at"]
    # Claude does not say whose account it is: it is the one given with the code.
    assert credential["signed_in_as"] == ACCOUNT
    assert not cluster.violations


@requires_postgres
def test_a_typed_name_is_stored_under_its_slug(api: Api) -> None:
    cluster = cluster_of(api)
    started = api.ws("POST", START, "admin", {"name": "Hessian"})
    assert started.status == 201 and started.body["name"] == "hessian", started.body
    assert api.ws("DELETE", f"{START}/{started.body['flow_id']}", "admin").status == 200
    launcher(cluster).pass_once()  # the kernel service stops the cancelled flow's Job
    assert api.ws("POST", START, "admin", {"name": "!!!"}).status == 422


@requires_postgres
def test_a_wrong_code_fails_with_a_fixed_reason_one_runs_at_a_time_and_cancel_stops_the_job(
    api: Api,
) -> None:
    cluster = cluster_of(api)
    started = api.ws("POST", START, "admin", {})
    assert started.status == 201, started.body
    flow = started.body["flow_id"]
    again = api.ws("POST", START, "admin", {"name": "other"})
    assert again.status == 409 and again.body["reason_code"] == "sign_in_pending", again.body
    # Not waiting for a code yet: a submit is refused.
    early = api.ws("POST", f"{START}/{flow}", "admin", {"code": "good-code"})
    assert early.status == 409 and early.body["reason_code"] == "not_awaiting_code"
    launcher(cluster).pass_once()
    thread, _ = run_job(cluster, flow, "default")
    until(lambda: poll(api, flow).get("authorize_url"))
    assert api.ws("POST", f"{START}/{flow}", "admin", {"code": "wrong-code"}).status == 200
    thread.join(timeout=30)
    failed = poll(api, flow)
    assert failed["state"] == "failed", failed
    assert failed["reason"].startswith("Claude refused the code"), failed
    # The CLI quoted the code back; neither the reason nor the channel passes it on.
    assert "wrong-code" not in json.dumps([failed, cluster.get("secret", CHANNEL)["metadata"]])
    assert stored(api, cluster, "default") is None
    # The failed one's Job never claimed the write (the code was refused), and its write is
    # fenced anyway: a new one can start; cancelled, the kernel service deletes its Job.
    job_over(cluster, flow)
    fresh = api.ws("POST", START, "admin", {"name": "spare"})
    assert fresh.status == 201, fresh.body
    launcher(cluster).pass_once()
    assert job_name(fresh.body["flow_id"]) in cluster.names("job")
    cancelled = api.ws("DELETE", f"{START}/{fresh.body['flow_id']}", "admin")
    assert cancelled.status == 200 and cancelled.body["state"] == "failed", cancelled.body
    assert cancelled.body["reason"].startswith("cancelled by ")
    # Until the kernel service has stopped that Job, no new sign-in takes the channel.
    held = api.ws("POST", START, "admin", {})
    assert held.status == 409 and held.body["reason_code"] == "sign_in_pending", held.body
    launcher(cluster).pass_once()
    assert job_name(fresh.body["flow_id"]) not in cluster.names("job")
    after = api.ws("POST", START, "admin", {})
    assert after.status == 201, after.body
    assert api.ws("DELETE", f"{START}/{after.body['flow_id']}", "admin").status == 200
    launcher(cluster).pass_once()


@requires_postgres
def test_an_operator_signs_claude_in_cancels_and_removes_it_and_a_viewer_cannot(
    api: Api,
) -> None:
    cluster = cluster_of(api)
    assert api.ws("POST", START, "viewer", {"name": "op-claude"}).status == 403
    started = api.ws("POST", START, "operator", {"name": "op-claude"})
    assert started.status == 201, started.body
    flow = started.body["flow_id"]
    # The slot is the workspace's from the start (the Job writes the store, later): reserved,
    # not usable, until the sign-in completes.
    assert _registered(api, "byos/claude/op-claude") == [("workspace", True)]
    for method, body in (("GET", None), ("POST", {"code": "good-code"}), ("DELETE", None)):
        assert api.ws(method, f"{START}/{flow}", "viewer", body).status == 403
    listed = api.ws("GET", "/subscriptions", "operator").body
    assert [f["flow_id"] for f in listed["pending_sign_ins"]] == [flow]
    assert "pending_sign_ins" not in api.ws("GET", "/subscriptions", "viewer").body
    launcher(cluster).pass_once()
    thread, ended = run_job(cluster, flow, "op-claude")
    shown = until(lambda: (b := poll(api, flow, "operator")).get("authorize_url") and b)
    assert shown["authorize_url"] == fake_claude_cli.URL
    submitted = api.ws("POST", f"{START}/{flow}", "operator", {"code": "good-code"})
    assert submitted.status == 200, submitted.body
    thread.join(timeout=30)
    assert ended == [0]
    assert poll(api, flow, "operator")["state"] == "complete"
    assert stored(api, cluster, "op-claude") == fake_claude_cli.TOKEN
    assert _registered(api, "byos/claude/op-claude") == [("workspace", False)]
    launcher(cluster).pass_once()
    # A viewer cannot remove it; the operator can.
    path = "/credentials/byos/claude/op-claude"
    assert api.ws("DELETE", path, "viewer").status == 403
    assert api.ws("DELETE", removal(api, path), "operator").status == 204
    assert stored(api, cluster, "op-claude") is None
    # The operator cancels a sign-in it started.
    again = api.ws("POST", START, "operator", {})
    assert again.status == 201, again.body
    cancelled = api.ws("DELETE", f"{START}/{again.body['flow_id']}", "operator")
    assert cancelled.status == 200 and cancelled.body["state"] == "failed", cancelled.body
    launcher(cluster).pass_once()


@requires_postgres
def test_a_credential_removed_while_it_is_signed_in_again_stays_removed(api: Api) -> None:
    """A rotation by sign-in: removing the credential while its flow is pending goes through
    (it bumps the slot's revision and leaves a tombstone, R3), and the Job's store, which
    carries the revision it was given before the removal, is refused: the slot stays empty
    and the flow fails with the reason."""
    cluster = cluster_of(api)
    slot, path = "byos/claude/rotated", "/credentials/byos/claude/rotated"

    def awaiting_code() -> tuple[str, threading.Thread, list[Any]]:
        started = api.ws("POST", START, "admin", {"name": "rotated"})
        assert started.status == 201, started.body
        flow = started.body["flow_id"]
        launcher(cluster).pass_once()
        thread, ended = run_job(cluster, flow, "rotated")
        until(lambda: poll(api, flow).get("authorize_url"))
        return flow, thread, ended

    flow, thread, ended = awaiting_code()
    assert api.ws("POST", f"{START}/{flow}", "admin", {"code": "good-code"}).status == 200
    thread.join(timeout=30)
    assert ended == [0] and poll(api, flow)["state"] == "complete"
    assert _registered(api, slot) == [("workspace", False)]
    flow, thread, ended = awaiting_code()
    assert api.ws("DELETE", removal(api, path), "admin").status == 204
    assert stored(api, cluster, "rotated") is None
    assert api.ws("POST", f"{START}/{flow}", "admin", {"code": "good-code"}).status == 200
    thread.join(timeout=30)
    assert ended == [0]  # the Job staged its token; the kernel service refused it
    failed = poll(api, flow)
    assert failed["state"] == "failed" and "refused" in failed["reason"], failed
    assert stored(api, cluster, "rotated") is None
    # Nothing of the refused token is left staged (the staging Secret, `STAGING`).
    assert not (cluster.get("secret", STAGING).get("data") or {})


@requires_postgres
def test_a_cancelled_flows_job_writes_nothing_more(api: Api) -> None:
    cluster = cluster_of(api)
    started = api.ws("POST", START, "admin", {"name": "late"})
    assert started.status == 201, started.body
    flow = started.body["flow_id"]
    launcher(cluster).pass_once()
    thread, ended = run_job(cluster, flow, "late")
    until(lambda: poll(api, flow).get("authorize_url"))
    assert api.ws("DELETE", f"{START}/{flow}", "admin").status == 200
    # The Job, still waiting for a code, finds its flow cancelled and stops, writing nothing:
    # no credential, and the channel still says cancelled for the kernel service.
    thread.join(timeout=30)
    assert ended == [1]
    assert stored(api, cluster, "late") is None
    assert notes_of(cluster.get("secret", CHANNEL))["state"] == "cancelled"
    # A submit for it is refused, and its body is never quoted back.
    wrong = api.ws("POST", f"{START}/{flow}", "admin", {"good-code": "x"})
    assert wrong.status == 422 and "good-code" not in json.dumps(wrong.body), wrong.body
    launcher(cluster).pass_once()
    assert notes_of(cluster.get("secret", CHANNEL))["state"] == "stopped"


@requires_postgres
def test_a_token_stored_in_time_completes_the_flow_after_its_deadline(api: Api) -> None:
    cluster = cluster_of(api)
    started = api.ws("POST", START, "admin", {"name": "slow"})
    flow = started.body["flow_id"]
    launcher(cluster).pass_once()
    thread, ended = run_job(cluster, flow, "slow")
    until(lambda: poll(api, flow).get("authorize_url"))

    def taken_unanswered() -> None:
        channel = cluster.objects[("secret", CHANNEL)]
        channel["metadata"]["annotations"][PREFIX + "state"] = "verifying"
        channel["data"] = {CODE_KEY: base64.b64encode(b"good-code").decode()}
        cluster.refuse_once[("PATCH", "secret", CHANNEL)] = 503

    # The code is taken, but the answer that says so is lost.
    cluster.before[("PATCH", f"/secrets/{CHANNEL}")] = taken_unanswered
    code = {"code": "good-code", "account": ACCOUNT}
    submitted = api.ws("POST", f"{START}/{flow}", "admin", code)
    assert submitted.status == 503, submitted.body
    assert submitted.body["reason_code"] == "outcome_unknown", submitted.body
    thread.join(timeout=30)
    assert ended == [0]
    # Whose account it is, is listed although nobody polled the sign-in to its end.
    unpolled = api.ws("GET", "/subscriptions", "viewer").body
    (claude,) = [i for i in unpolled["items"] if i["provider"] == "claude"]
    assert [c["signed_in_as"] for c in claude["credentials"] if c["name"] == "slow"] == [ACCOUNT]
    # The Job's own report is lost, and the next poll comes after the flow's deadline.
    swap(client(cluster), lambda n: True, {"state": "storing"})
    with psycopg.connect(api.conninfo, autocommit=True) as conn:
        conn.execute(
            "UPDATE sortyard.sign_in_flow SET expires_at = now() - interval '1 minute'"
            " WHERE flow_id = %s",
            (flow,),
        )
    done = poll(api, flow)
    assert done["state"] == "complete", done
    assert stored(api, cluster, "slow") == fake_claude_cli.TOKEN
    with psycopg.connect(api.conninfo) as conn:
        row = conn.execute(
            "SELECT updated_at FROM sortyard.credential_slot WHERE slot = 'byos/claude/slow'"
        ).fetchone()
    assert row is not None
    stamp = int(row[0].timestamp())
    listed = api.ws("GET", "/subscriptions", "admin").body
    (claude,) = [i for i in listed["items"] if i["provider"] == "claude"]
    (slow,) = [c for c in claude["credentials"] if c["name"] == "slow"]
    assert slow["signed_in_as"] == ACCOUNT
    expires = datetime.fromisoformat(slow["access_expires_at"].replace("Z", "+00:00"))
    assert expires == datetime.fromtimestamp(int(stamp), UTC) + timedelta(days=365)
    assert slow["state"] == "valid"


def test_the_url_and_the_token_are_read_whole_when_they_arrive_in_pieces() -> None:
    with FakeCluster() as cluster:
        add_credential_secrets(cluster)
        cluster.add_secret(CHANNEL, {})
        api_side = ApiChannel(client(cluster))
        assert api_side.request("claude-split", "default")
        thread, ended = run_job(cluster, "claude-split", "default", FAKE_CLAUDE_SPLIT="1")
        notes = until(
            lambda: (n := api_side.notes()).get("state") == "awaiting_code" and n, seconds=30
        )
        assert notes["authorize-url"] == fake_claude_cli.URL
        assert api_side.send_code("claude-split", "good-code")
        thread.join(timeout=30)
        assert ended == [0]
        # Staged whole, for the kernel service to store (with no revision given: refused).
        (staged,) = KubernetesCredentialStore(client(cluster)).staged("byos/claude")
        assert staged.files == {KEY: fake_claude_cli.TOKEN.encode()}
        assert (staged.flow, staged.revision) == ("claude-split", 0)
        assert api_side.notes()["state"] == "complete"
        assert not cluster.violations


def test_the_api_side_of_the_channel_never_reads_its_data() -> None:
    with FakeCluster() as cluster:
        cluster.add_secret(CHANNEL, {})
        channel = ApiChannel(client(cluster))
        assert channel.request("claude-1", "default")
        assert channel.notes()["state"] == "requested"
        # Not waiting for a code: refused; nor does a second flow take the channel.
        assert not channel.send_code("claude-1", "a-code")
        assert not channel.request("claude-2", "default")
        swap(client(cluster), lambda n: True, {"state": "awaiting_code"})
        assert channel.send_code("claude-1", "a-code")
        assert channel.cancel("claude-1")
        assert channel.notes() == {"flow": "claude-1", "name": "default", "state": "cancelled"}
        # Once the Job is storing the credential, it is too late to cancel.
        swap(client(cluster), lambda n: True, {"state": "storing"})
        assert not channel.cancel("claude-1")
        assert cluster.secret_data_reads == 0 and cluster.secret_data_answers == 0
        assert PREFIX + "state" in cluster.get("secret", CHANNEL)["metadata"]["annotations"]


def test_the_kernel_service_runs_the_launcher_only_when_the_chart_configures_it() -> None:
    with FakeCluster() as cluster:
        jobs = client(cluster)

        def nowhere() -> Any:
            raise AssertionError("no database is reached")

        assert SignInLauncher.from_env(jobs, {}, nowhere) is None
        assert SignInLauncher.from_env(jobs, {"SORTYARD_SIGN_IN_IMAGE": IMAGE}, nowhere) is None
        both = {"SORTYARD_SIGN_IN_IMAGE": IMAGE, "SORTYARD_SIGN_IN_SERVICE_ACCOUNT": "sa"}
        assert SignInLauncher.from_env(jobs, both, nowhere) is not None
        # No channel (a chart without sign-in): a pass does nothing.
        SignInLauncher(jobs, IMAGE, "sa", nowhere).pass_once()
        assert cluster.names("job") == []


# --- The authorize URL's shape, read from the terminal (no API, no Postgres) ---

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "claude-setup-token-2.1.331.raw"
OPAQUE_URL = "https://claude.ai/oauth/authorize?TestToken0123456789TestToken0123456789TestTo"


def test_authorize_url_reads_what_the_current_cli_prints() -> None:
    """Captured from `claude setup-token` (Claude Code 2.1.331) under a pseudo-terminal
    in the worker image, the authorize token swapped for a dummy of the same shape:
    the whole first frame, escape sequences and all."""
    text = claude_signin.clean(FIXTURE.read_bytes())
    assert claude_signin.authorize_url(text) == OPAQUE_URL


def test_authorize_url_waits_until_the_opaque_url_is_whole() -> None:
    text = claude_signin.clean(FIXTURE.read_bytes())
    whole = text.index(OPAQUE_URL) + len(OPAQUE_URL)
    assert claude_signin.authorize_url(text[: whole - 10]) is None
    # The URL whole but nothing after it yet: the rest may still be on its way.
    assert claude_signin.authorize_url(text[:whole]) is None


def test_authorize_url_rejoins_a_wrapped_opaque_url() -> None:
    wrapped = OPAQUE_URL[:40] + "\n" + OPAQUE_URL[40:] + "\n\n"
    assert claude_signin.authorize_url(wrapped) == OPAQUE_URL


def test_authorize_url_keeps_the_legacy_shape_and_refuses_its_prefix() -> None:
    assert claude_signin.authorize_url(fake_claude_cli.URL + "\n\n") == fake_claude_cli.URL
    prefix = "https://claude.ai/oauth/authorize?code=true&client_id=9d1c250a\n\n"
    assert claude_signin.authorize_url(prefix) is None


def test_authorize_url_survives_the_frames_own_line_endings() -> None:
    """The CLI ends its frame's lines \r\r\n (the captured frame's only line
    ending): one break inside the URL is a wrap to rejoin, not a blank line
    that would leave the parser holding the first fragment."""
    raw = b"https://claude.ai/oauth/authorize?Abc\r\r\nDef\r\r\n\r\r\n"
    text = claude_signin.clean(raw)
    assert claude_signin.authorize_url(text) == "https://claude.ai/oauth/authorize?AbcDef"


def test_authorize_url_wrapped_url_ending_at_a_quote() -> None:
    wrapped = 'https://claude.ai/oauth/authorize?Abc\nDef"'
    assert claude_signin.authorize_url(wrapped) == "https://claude.ai/oauth/authorize?AbcDef"


def test_authorize_url_refuses_a_legacy_url_with_an_empty_or_renamed_parameter() -> None:
    empty = fake_claude_cli.URL.split("state=")[0] + "state=\n\n"
    assert claude_signin.authorize_url(empty) is None
    renamed = fake_claude_cli.URL.replace("&state=", "&not_state=") + "\n\n"
    assert claude_signin.authorize_url(renamed) is None
