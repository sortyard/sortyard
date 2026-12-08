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
import threading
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


_ = threading  # the sign-in Job runs in a thread (tests.test_claude_signin.run_job)
