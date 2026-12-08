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
import os
import pathlib
import sys
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from sortyard import principals as p
from sortyard.api.store import audit
from sortyard.secrets.kubernetes import KubernetesCredentialStore
from sortyard.services.claude_signin import CHANNEL, Channel, SignInError, notes_of, swap
from tests.api_harness import OTHER_WS, WS, Api, running_api
from tests.pg import requires_postgres
from tests.test_claude_signin import (
    CLAUDE_SECRET,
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


@requires_postgres
def test_case_1_removal_is_refused_while_a_signin_job_can_write_and_a_late_write_lands_nowhere(
    api: Api,
) -> None:
    cluster = cluster_of(api)
    jobs = client(cluster)
    name, path = "rotating", "/credentials/byos/claude/rotating"
    slot = f"byos/claude/{name}"
    _signed_in(api, name)
    assert _registered(api, slot) == [("workspace", False)]

    # A second sign-in of the same name (a rotation). Its Job claims `storing`: from there it
    # writes the store, and no cancel stops it.
    started = api.ws("POST", START, "admin", {"name": name})
    assert started.status == 201, started.body
    flow = started.body["flow_id"]
    launcher(cluster).pass_once()
    assert swap(jobs, lambda n: n.get("flow") == flow, {"state": "storing"})[0]
    # Pending: refused.
    refused = api.ws("DELETE", path, "admin")
    assert refused.status == 409 and refused.body["reason_code"] == "sign_in_pending", refused.body
    # Its window passes and a listing marks the flow expired, while the Job is still storing:
    # still refused, and the slot stays the workspace's.
    _expire_by_listing(api, flow)
    refused = api.ws("DELETE", path, "admin")
    assert refused.status == 409 and refused.body["reason_code"] == "sign_in_pending", refused.body
    assert _registered(api, slot) == [("workspace", False)]
    # The Job's write lands, and it reports the end: it can no longer write, and the removal
    # goes through, taking the value with it.
    store = KubernetesCredentialStore(jobs)
    store.put(slot, {KEY: b"sk-ant-oat01-rotated"}, revision=flow)
    assert swap(jobs, lambda n: n.get("flow") == flow, {"state": "complete"})[0]
    launcher(cluster).pass_once()
    assert api.ws("DELETE", path, "admin").status == 204
    assert _stored(api, name) is None and _registered(api, slot) == []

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

DISPATCH = r"""
import os, sys
python, agent, seen, stage = sys.argv[1:5]
actions = {"build": "commit:feature.txt", "fix": "commit:fix.txt", "review": "review"}
os.execv(python, [python, agent, seen + "-" + stage, actions[stage]])
"""


def _worker_config(root: pathlib.Path, cluster_url: str) -> None:
    """Each stage's provider runs the scripted agent through a template that runs on stored
    API keys: Claude on byok/anthropic, Codex on byok/openai (SY-DEC-031)."""
    from tests.worker_harness import agent_command

    agent = agent_command(root, "review")  # writes the scripted agent
    (root / "dispatch.py").write_text(DISPATCH)
    argv = [sys.executable, str(root / "dispatch.py"), sys.executable, agent[1], agent[2]]
    templates = "".join(
        f"[providers.{provider}]\nargv = {json.dumps([*argv, '{stage}'])}\n"
        f'credentials = ["{kind}"]\n'
        for provider, kind in (("claude", "byok/anthropic"), ("codex", "byok/openai"))
    )
    (root / "worker.toml").write_text(
        f'git-url = "{root.as_uri()}/{{repository}}.git"\n'
        f'[services]\ncluster-api = "{cluster_url}/healthz"\n[agents]\n' + templates
    )


@requires_postgres
def test_case_4_each_job_runs_on_its_runs_resolved_credential_and_none_launches_nothing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Alice (role=member) holds a personal Claude key; the workspace a shared Claude key and a
    shared OpenAI key; review runs on Codex. Alice's item builds on her personal key and is
    reviewed on the shared OpenAI key; Olivia's builds on the shared Claude key; an item pinned
    to a credential that does not exist makes no Job, and says why. The fake cluster's pod
    hands each Job what its manifest references, and the fake worker asserts it got exactly
    one model credential, the resolved one."""
    import asyncio

    from sortyard.lane import worker as lane_worker
    from sortyard.secrets.slots import keys_of
    from tests import runtime_harness, worker_harness
    from tests.fake_jobs import add_credential_secrets
    from tests.runtime_harness import Service, drive, world
    from tests.test_credential_precedence import (
        _admit,
        _first,
        _people,
        _personal,
        _resolved,
        _setting,
        _shared,
    )

    received: dict[tuple[str, str], dict[str, str]] = {}
    every = lane_worker.model_variables(["byok/anthropic", "byok/openai", "byos/claude"])
    every |= lane_worker.model_variables(["byos/codex"])
    real_run_worker = worker_harness.run_worker
    cluster_box: list[Any] = []

    def strict_worker(root: pathlib.Path, brief: dict[str, Any], *a: Any, **kw: Any) -> Any:
        """The pod: its agent container's environment as its manifest says (each Secret
        reference read from the cluster), then the real worker; the agent's model credential
        is asserted here, as the agent would find it."""
        cluster = cluster_box[0]
        pod = cluster.get("job", root.name)["spec"]["template"]["spec"]
        (agent,) = [c for c in pod["containers"] if c["name"] == "agent"]
        got: dict[str, str] = {}
        for env in agent.get("env", []):
            if env["name"] not in every:
                continue
            ref = (env.get("valueFrom") or {}).get("secretKeyRef") or {}
            # A model credential reaches the agent only from the credential store's Secrets.
            assert str(ref.get("name", "")).startswith("sortyard-credential-"), env
            got[env["name"]] = cluster.secret_value(ref["name"], ref["key"])
        assert len(got) == 1, (brief["item"], brief["mode"], sorted(got))
        received[(brief["item"], brief["mode"])] = got
        saved = {k: os.environ.get(k) for k in got}
        os.environ.update(got)
        try:
            return real_run_worker(root, brief, *a, **kw)
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    monkeypatch.setattr(runtime_harness, "run_worker", strict_worker)
    values = {
        "byok/anthropic/team": "sk-shared-anthropic",
        "byok/openai/team": "sk-shared-openai",
    }
    folk: dict[str, Any] = {}

    async def run() -> None:
        async with world(tmp_path, adopted=None) as w:
            cluster_box.append(w.cluster)
            add_credential_secrets(w.cluster)
            _worker_config(tmp_path, w.cluster.url)
            w.env["SORTYARD_CREDENTIAL_WORKSPACE"] = WS
            folk.update(_people(w, ("olivia", "owner"), ("alice", "member")))
            owner, (alice, alice_t) = folk["olivia"][1], folk["alice"]
            config = {"provider": "codex", "model": "gpt-5", "effort": None}
            got = _as_world(w, owner, "PUT", "/provider-config/review", config)
            assert got.status == 200, got.body
            _shared(w, owner, "claude", "key", "team")
            _shared(w, owner, "codex", "key", "team")
            mine = _personal(w, alice, alice_t, "claude", "key")
            values[mine] = "sk-alice-personal-anthropic"
            folk["mine"] = mine
            # The store the Jobs read (the worker namespace's Secrets) holds the same
            # credentials, each its own value.
            jobs_store = KubernetesCredentialStore(client(w.cluster))
            for slot, value in values.items():
                (key,) = keys_of(slot.rpartition("/")[0])
                jobs_store.put(slot, {key: value.encode()})
            items = [
                _admit(w, alice_t, "C4-PERSONAL"),
                _admit(w, owner, "C4-SHARED"),
                _admit(w, alice_t, "C4-PINNED"),
            ]
            _setting(w, alice_t, "/items/C4-PINNED/credential-settings", "byok/anthropic/gone")

            def done() -> bool:
                states = w.states()
                return (
                    all("reviewing" in w.path(i) for i in items[:2])
                    and all((i, "review") in received for i in items[:2])
                    and states.get("C4-PINNED") not in (None, "admitted", "queued", "building")
                )

            service = Service(w)
            try:
                await drive(w, service, done, "two items reviewed, the pinned one stopped")
            finally:
                await service.kill()
            got = _as_world(w, alice_t, "GET", "/items/C4-PINNED/runs")
            assert got.status == 200, got.body
            folk["read"] = got.body
            folk["runs"] = {
                (i, s): _first(w, alice_t if i != "C4-SHARED" else owner, i, s)
                for i in items[:2]
                for s in ("building", "reviewing")
            }
            folk["pinned"] = _first(w, alice_t, "C4-PINNED")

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
    # The pinned item: its run says why, no Job of it ran, and the item reports that reason.
    pinned = folk["pinned"]
    assert (pinned["credential_id"], pinned["credential_reason"]) == (None, "pin_missing")
    assert not [k for k in received if k[0] == "C4-PINNED"]
    (stopped,) = [r for r in folk["read"]["items"] if r["from_state"] == "building"]
    assert stopped["detail"]["unresolved"] == {
        "stage": "build",
        "step": "item_pin",
        "why": "pin_missing",
    }, stopped


def _as_world(w: Any, token: str, method: str, rest: str, body: Any = None) -> Any:
    return w.api.call(method, f"/v1/workspaces/{WS}{rest}", body=body, token=token)
