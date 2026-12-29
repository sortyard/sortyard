"""Acceptance (sy-api-codex-signin): Codex (ChatGPT) sign-in by device code, from the API.

- start returns a user code, poll stays pending then completes and writes auth.json to the
  credential store, and no answer carries a token;
- device-code login off, an expired flow and a cancelled flow each answer with their reason.

Also: one pending flow per credential name (409), a provider that does not answer keeps the
flow pending, only a workspace-wide admin or operator signs in (SY-DEC-033), the sign-in is
audited without a value, and listSubscriptions shows the signed-in credential's state (never a
token, never a user code to anyone but an admin or operator). The API runs against the strict
Kubernetes fake (the credential store's Secrets) and the strict fake of the Codex issuer's three
endpoints, both over real HTTP.
"""

from __future__ import annotations

import base64
import json
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import Any

import pytest

from sortyard.api import auth
from sortyard.lane.jobs import KubeJobs
from sortyard.secrets import revision
from sortyard.secrets.kubernetes import KubernetesCredentialStore
from tests.api_harness import OTHER_WS, WS, Api, role_binding, running_api
from tests.fake_codex import ACCOUNT, EMAIL, FakeCodex
from tests.fake_jobs import FakeCluster
from tests.pg import requires_postgres
from tests.test_api_credentials import removal

pytestmark = requires_postgres

START = "/credentials/byos/codex/sign-in"


def stored(api: Api, cluster: FakeCluster, name: str) -> str | None:
    """The auth.json the Codex credential ``name`` holds now (R3): the value object its slot
    points at in the database, read from the credentials namespace; None when it holds none."""
    with api.db() as conn:
        row = conn.execute(
            "SELECT pointer FROM sortyard.credential_slot WHERE slot = %s",
            [f"byos/codex/{name}"],
        ).fetchone()
    if row is None or row[0] is None:
        return None
    value = cluster.credential_values[("secret", row[0])]
    assert value["immutable"] is True
    return base64.b64decode(value["data"]["auth.json"]).decode()


def writer_of(api: Api, name: str) -> str | None:
    """The writer that named itself on the slot's last write (a sign-in's flow id)."""
    with api.db() as conn:
        row = conn.execute(
            "SELECT writer FROM sortyard.credential_slot WHERE slot = %s", [f"byos/codex/{name}"]
        ).fetchone()
    return None if row is None else row[0]


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    for handle in running_api():
        handle.insert(
            "operator",
            {
                "id": "op-cs-admin",
                "workspace_id": WS,
                "subject": "oidc|cs-admin",
                "display_name": "cs-admin",
                "state": "active",
            },
        )
        rb = role_binding("rb-cs-admin", "operator", "op-cs-admin", "admin")
        rb["scope"] = {"kind": "project", "ref": "proj-a"}
        handle.insert("role_binding", rb)
        # An admin of the other workspace, which the installation's credentials are not.
        handle.insert(
            "operator",
            {
                "id": "op-cs-b",
                "workspace_id": OTHER_WS,
                "subject": "oidc|cs-b",
                "display_name": "cs-b",
                "state": "active",
            },
        )
        other = {
            **role_binding("rb-cs-b", "operator", "op-cs-b", "admin"),
            "workspace_id": OTHER_WS,
        }
        handle.insert("role_binding", other)
        confined = role_binding("rb-cs-operator", "operator", "op-cs-admin", "operator")
        confined["scope"] = {"kind": "project", "ref": "proj-a"}
        handle.insert("role_binding", confined)
        with handle.db() as conn:
            handle.tokens["project-admin"] = auth.issue_operator_token(
                conn, rb["id"], on_behalf_of="test-operator"
            ).token
            handle.tokens["project-operator"] = auth.issue_operator_token(
                conn, confined["id"], on_behalf_of="test-operator"
            ).token
            handle.tokens["other-admin"] = auth.issue_operator_token(
                conn, other["id"], on_behalf_of="test-operator"
            ).token
        yield handle


def fakes(api: Api) -> tuple[FakeCluster, FakeCodex]:
    assert api.cluster is not None and api.codex is not None
    return api.cluster, api.codex


def tokens_in(api: Api) -> list[str]:
    """Every token value the fake issuer handed out so far."""
    _, codex = fakes(api)
    return [value for issued in codex.issued for value in issued.values()]


def carries_no_token(api: Api, *answers: Any) -> None:
    text = json.dumps(answers)
    for value in tokens_in(api):
        assert value not in text


def start(api: Api, name: str, role: str = "admin") -> Any:
    return api.ws("POST", START, role, {"name": name})


def poll(api: Api, flow: str, role: str = "admin") -> Any:
    return api.ws("GET", f"{START}/{flow}", role)


def polled(api: Api, flow: str) -> Any:
    answer = poll(api, flow)
    assert answer.status == 200, answer.body
    return answer.body


def test_a_sign_in_completes_on_poll_and_writes_auth_json_without_answering_a_token(
    api: Api,
) -> None:
    cluster, codex = fakes(api)
    started = start(api, "default")
    assert started.status == 201, started.body
    flow = started.body
    assert flow["state"] == "pending" and flow["name"] == "default"
    assert flow["verification_url"] == codex.url + "/codex/device"
    assert flow["user_code"] and flow["interval_seconds"] == 5
    # Not approved yet: pending, and nothing is written.
    pending = poll(api, flow["flow_id"])
    assert pending.status == 200 and pending.body["state"] == "pending", pending.body
    assert pending.body["user_code"] == flow["user_code"]
    assert stored(api, cluster, "default") is None
    # The person approves the code; the next poll exchanges the grant and writes auth.json.
    codex.approve(flow["user_code"])
    done = poll(api, flow["flow_id"])
    assert done.status == 200, done.body
    assert done.body["state"] == "complete" and done.body["reason"] == f"signed in as {EMAIL}"
    assert "user_code" not in done.body and "verification_url" not in done.body
    written = json.loads(stored(api, cluster, "default") or "")
    (issued,) = codex.issued
    assert written["auth_mode"] == "chatgpt" and written["OPENAI_API_KEY"] is None
    assert written["tokens"] == {
        "id_token": issued["id_token"],
        "access_token": issued["access_token"],
        "refresh_token": issued["refresh_token"],
        "account_id": ACCOUNT,
    }
    # A later poll answers the same, without asking the issuer again.
    calls = len(codex.calls)
    assert poll(api, flow["flow_id"]).body == done.body
    assert len(codex.calls) == calls
    # The API never read a Secret's data, and no answer carried a token.
    assert cluster.secret_data_reads == 0 and cluster.secret_data_answers == 0
    listed = api.ws("GET", "/subscriptions", "viewer")
    assert listed.status == 200, listed.body
    carries_no_token(api, started.body, pending.body, done.body, listed.body)
    (codex_item,) = [i for i in listed.body["items"] if i["provider"] == "codex"]
    (credential,) = codex_item["credentials"]
    assert credential["name"] == "default" and credential["state"] == "valid"
    assert credential["signed_in_as"] == EMAIL and credential["access_expires_at"]
    assert "pending_sign_ins" not in listed.body  # a viewer never sees a user code
    # The sign-in is audited: slot, keys and actor, never a value.
    with api.db() as conn:
        (audit,) = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE doc->'object'->>'kind' = 'credential'"
            " AND doc->'object'->>'id' = 'byos/codex/default'"
        ).fetchall()
    assert audit[0]["after"]["keys"] == ["auth.json"]
    carries_no_token(api, audit[0])
    assert not codex.violations


def test_one_pending_sign_in_per_name_and_a_cancel_ends_it_with_its_reason(api: Api) -> None:
    first = start(api, "spare")
    assert first.status == 201, first.body
    again = start(api, "spare")
    assert again.status == 409 and again.body["reason_code"] == "sign_in_pending", again.body
    assert first.body["flow_id"] in again.body["detail"]
    # An admin or operator sees the pending sign-in, to resume it; a viewer does not.
    for role in ("admin", "operator"):
        listed = api.ws("GET", "/subscriptions", role).body
        assert [f["flow_id"] for f in listed["pending_sign_ins"]] == [first.body["flow_id"]]
        assert listed["pending_sign_ins"][0]["started_by"]["id"]  # whom to ask about it
    assert "pending_sign_ins" not in api.ws("GET", "/subscriptions", "viewer").body
    cancelled = api.ws("DELETE", f"{START}/{first.body['flow_id']}", "admin")
    assert cancelled.status == 200, cancelled.body
    assert cancelled.body["state"] == "failed"
    assert cancelled.body["reason"].startswith("cancelled by ")
    assert poll(api, first.body["flow_id"]).body == cancelled.body
    # Cancelled, the name is free again; approving the cancelled code changes nothing.
    _, codex = fakes(api)
    codex.approve(first.body["user_code"])
    assert poll(api, first.body["flow_id"]).body["state"] == "failed"
    fresh = start(api, "spare")
    assert fresh.status == 201, fresh.body
    api.ws("DELETE", f"{START}/{fresh.body['flow_id']}", "admin")


def test_an_expired_flow_answers_expired(api: Api) -> None:
    started = start(api, "late")
    assert started.status == 201, started.body
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.sign_in_flow SET expires_at = now() - interval '1 second'"
            " WHERE flow_id = %s",
            [started.body["flow_id"]],
        )
    _, codex = fakes(api)
    codex.approve(started.body["user_code"])  # too late: the window has passed
    expired = poll(api, started.body["flow_id"])
    assert expired.body["state"] == "expired", expired.body
    assert "15-minute approval window" in expired.body["reason"]
    with api.db() as conn:
        (row,) = conn.execute(
            "SELECT device_auth_id, user_code FROM sortyard.sign_in_flow WHERE flow_id = %s",
            [started.body["flow_id"]],
        ).fetchall()
    assert row == (None, None)


def test_device_code_login_off_is_answered_with_that_reason(api: Api) -> None:
    _, codex = fakes(api)
    codex.device_code_off = True
    try:
        refused = start(api, "off")
    finally:
        codex.device_code_off = False
    assert refused.status == 422, refused.body
    assert refused.body["reason_code"] == "device_code_off"
    assert "Allow device code login" in refused.body["detail"]


def test_a_provider_that_does_not_answer_keeps_the_flow_pending(api: Api) -> None:
    _, codex = fakes(api)
    started = start(api, "flaky")
    assert started.status == 201, started.body
    codex.outage = True
    try:
        waiting = poll(api, started.body["flow_id"])
        refused = start(api, "other")
    finally:
        codex.outage = False
    assert waiting.body["state"] == "pending", waiting.body
    assert "HTTP 503" in waiting.body["reason"] and "still waiting" in waiting.body["reason"]
    assert refused.status == 503 and refused.body["reason_code"] == "provider"
    api.ws("DELETE", f"{START}/{started.body['flow_id']}", "admin")


def test_only_a_workspace_wide_admin_or_operator_signs_in(api: Api) -> None:
    assert start(api, "x", "viewer").status == 403
    for token in ("project-admin", "project-operator"):
        confined = start(api, "x", token)
        assert confined.status == 403 and confined.body["reason_code"] == "project_scope"
    with api.db() as conn:
        assert not conn.execute("SELECT 1 FROM sortyard.sign_in_flow WHERE name = 'x'").fetchall()
    started = api.ws("POST", START, "admin", {"name": "Not_Valid"})
    assert started.status == 201 and started.body["name"] == "not-valid", started.body
    api.ws("DELETE", f"{START}/{started.body['flow_id']}", "admin")
    assert api.ws("POST", START, "admin", {"name": "!!!"}).status == 422
    assert api.ws("POST", START, "admin", {"name": "x", "extra": 1}).status == 422
    assert api.ws("GET", f"{START}/no-such-flow", "admin").status == 404


def test_an_operator_signs_codex_in_and_removes_it(api: Api) -> None:
    cluster, codex = fakes(api)
    started = start(api, "op-codex", "operator")
    assert started.status == 201, started.body
    flow = started.body["flow_id"]
    # A viewer neither polls nor cancels it, nor sees it pending.
    assert poll(api, flow, "viewer").status == 403
    assert api.ws("DELETE", f"{START}/{flow}", "viewer").status == 403
    assert "pending_sign_ins" not in api.ws("GET", "/subscriptions", "viewer").body
    pending = poll(api, flow, "operator")
    assert pending.status == 200 and pending.body["state"] == "pending", pending.body
    codex.approve(started.body["user_code"])
    done = poll(api, flow, "operator")
    assert done.status == 200 and done.body["state"] == "complete", done.body
    assert stored(api, cluster, "op-codex") is not None
    carries_no_token(api, started.body, pending.body, done.body)
    # The operator removes the subscription it signed in.
    removed = api.ws("DELETE", removal(api, "/credentials/byos/codex/op-codex"), "operator")
    assert removed.status == 204, removed.body
    assert stored(api, cluster, "op-codex") is None
    # And cancels a sign-in of its own.
    again = start(api, "op-codex", "operator")
    assert again.status == 201, again.body
    cancelled = api.ws("DELETE", f"{START}/{again.body['flow_id']}", "operator")
    assert cancelled.status == 200 and cancelled.body["state"] == "failed", cancelled.body
    assert cancelled.body["reason"].startswith("cancelled by ")


def test_a_credential_set_another_way_is_unknown_and_a_newer_write_retires_the_sign_in_status(
    api: Api,
) -> None:
    _, codex = fakes(api)
    # A credential the store holds that no sign-in here wrote: nothing is known of it.
    assert api.cluster is not None
    started = start(api, "rotated")
    codex.approve(started.body["user_code"])
    assert poll(api, started.body["flow_id"]).body["state"] == "complete"
    # Rotated some other way later: a write of the credential through the API, with the
    # revision listed (R3), by no sign-in.
    (kind,) = [
        k for k in api.ws("GET", "/credentials", "admin").body["kinds"] if k["kind"] == "byos/codex"
    ]
    (listed,) = [c for c in kind["credentials"] if c["name"] == "rotated"]
    body = {"files": {"auth.json": "{}"}, "revision": listed["revision"]}
    assert api.ws("PUT", "/credentials/byos/codex/rotated", "admin", body).status == 200
    assert writer_of(api, "rotated") is None
    listed = api.ws("GET", "/subscriptions", "viewer").body
    (codex_item,) = [i for i in listed["items"] if i["provider"] == "codex"]
    (rotated,) = [c for c in codex_item["credentials"] if c["name"] == "rotated"]
    assert rotated["state"] == "unknown" and rotated["signed_in_as"] is None


def test_another_workspace_neither_sees_nor_writes_the_installations_credentials(
    api: Api,
) -> None:
    other = f"/v1/workspaces/{OTHER_WS}"
    token = api.tokens["other-admin"]
    listed = api.call("GET", f"{other}/subscriptions", token=token)
    assert listed.status == 404, listed.body
    started = api.call("POST", f"{other}{START}", body={"name": "default"}, token=token)
    assert started.status == 404, started.body
    polled = api.call("GET", f"{other}{START}/codex-anything", token=token)
    assert polled.status == 404, polled.body


def test_a_poll_that_wrote_the_credential_and_failed_is_finished_by_the_next_without_the_issuer(
    api: Api,
) -> None:
    """The status write fails once (a trigger), after the store holds the flow's credential:
    the poll answers 500 and its records roll back; the next poll finds the store holding that
    flow's write and finishes the records without exchanging the single-use code again."""
    cluster, codex = fakes(api)
    started = start(api, "retry")
    codex.approve(started.body["user_code"])
    with api.db() as conn:
        conn.execute("CREATE SEQUENCE sortyard.fail_once")
        conn.execute(
            "CREATE FUNCTION sortyard.fail_once() RETURNS trigger LANGUAGE plpgsql AS $$"
            " BEGIN IF nextval('sortyard.fail_once') = 1 THEN"
            " RAISE EXCEPTION 'forced status-write failure'; END IF; RETURN NEW; END $$"
        )
        conn.execute(
            "CREATE TRIGGER fail_once BEFORE INSERT OR UPDATE ON sortyard.credential_status"
            " FOR EACH ROW EXECUTE FUNCTION sortyard.fail_once()"
        )
    try:
        exchanges = len(codex.issued)
        failed = api.ws("GET", f"{START}/{started.body['flow_id']}", "admin")
        assert failed.status == 500, failed.body
        assert len(codex.issued) == exchanges + 1
        assert stored(api, cluster, "retry")
        assert writer_of(api, "retry") == started.body["flow_id"]
        # The slot's owner committed with the flow, before the write: the rollback of the poll
        # that wrote it leaves the value the workspace's, for no other workspace to take.
        with api.db() as conn:
            owner = conn.execute(
                "SELECT workspace_id, scope FROM sortyard.model_credential WHERE id = %s",
                ["byos/codex/retry"],
            ).fetchall()
        assert [tuple(r) for r in owner] == [(WS, "workspace")]
        done = polled(api, started.body["flow_id"])
        assert done["state"] == "complete", done
        assert len(codex.issued) == exchanges + 1  # the code was not exchanged again
    finally:
        with api.db() as conn:
            conn.execute("DROP TRIGGER fail_once ON sortyard.credential_status")
            conn.execute("DROP FUNCTION sortyard.fail_once()")
            conn.execute("DROP SEQUENCE sortyard.fail_once")
    (credential,) = [c for c in codex_credentials(api) if c["name"] == "retry"]
    # Who signed in and the expiry were known only to the poll that failed: said, not guessed.
    assert credential["state"] == "unknown" and "expiry was not recorded" in credential["reason"]


def codex_credentials(api: Api) -> list[dict[str, Any]]:
    listed = api.ws("GET", "/subscriptions", "viewer").body
    (codex_item,) = [i for i in listed["items"] if i["provider"] == "codex"]
    credentials: list[dict[str, Any]] = codex_item["credentials"]
    return credentials


def test_an_expired_access_token_is_reported_expired(api: Api) -> None:
    _, codex = fakes(api)
    started = start(api, "old")
    codex.approve(started.body["user_code"])
    assert polled(api, started.body["flow_id"])["state"] == "complete"
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.credential_status SET access_expires_at = now() - interval '1 hour'"
            " WHERE slot = 'byos/codex/old'"
        )
    (credential,) = [c for c in codex_credentials(api) if c["name"] == "old"]
    assert credential["state"] == "expired", credential


def test_a_rotation_within_the_second_retires_the_sign_in_status(api: Api) -> None:
    """Another write right after the sign-in (setCredential, here the store itself): the status
    described the signed-in credential, not this one."""
    cluster, codex = fakes(api)
    started = start(api, "quick")
    codex.approve(started.body["user_code"])
    assert polled(api, started.body["flow_id"])["state"] == "complete"
    (before,) = [c for c in codex_credentials(api) if c["name"] == "quick"]
    assert before["state"] == "valid" and before["signed_in_as"] == EMAIL
    client = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
    # A write of the store's own, the compare-and-set on the slot's revision (R3), at once.
    with api.db() as conn:
        held = revision.current(conn, "byos/codex/quick")
        assert held is not None
        revision.write(
            conn,
            KubernetesCredentialStore(client),
            "byos/codex/quick",
            WS,
            held.revision,
            {"auth.json": b"{}"},
        )
    (after,) = [c for c in codex_credentials(api) if c["name"] == "quick"]
    assert after["state"] == "unknown" and after["signed_in_as"] is None, after


def test_an_incomplete_token_answer_fails_without_touching_a_working_credential(
    api: Api,
) -> None:
    cluster, codex = fakes(api)
    started = start(api, "keep")
    codex.approve(started.body["user_code"])
    assert polled(api, started.body["flow_id"])["state"] == "complete"
    working = stored(api, cluster, "keep")
    again = start(api, "keep")
    codex.approve(again.body["user_code"])
    codex.partial = True
    try:
        failed = polled(api, again.body["flow_id"])
    finally:
        codex.partial = False
    assert failed["state"] == "failed" and "refresh token" in failed["reason"], failed
    assert stored(api, cluster, "keep") == working


def test_a_cut_short_answer_keeps_the_flow_pending_and_a_kept_grant_is_exchanged_later(
    api: Api,
) -> None:
    _, codex = fakes(api)
    started = start(api, "cut")
    flow = started.body["flow_id"]
    # Approved, and the answer carrying the grant is cut short: no answer, still pending.
    codex.approve(started.body["user_code"])
    codex.truncate = True
    try:
        waiting = polled(api, flow)
    finally:
        codex.truncate = False
    assert waiting["state"] == "pending" and "did not answer" in waiting["reason"], waiting
    # The grant arrives, but the exchange gets no answer: the grant (code and verifier) is
    # kept, and the next poll exchanges it without asking for the grant again.
    codex.exchange_outage = True
    try:
        assert polled(api, flow)["state"] == "pending"
    finally:
        codex.exchange_outage = False
    with api.db() as conn:
        (kept,) = conn.execute(
            "SELECT authorization_code IS NOT NULL, code_verifier IS NOT NULL"
            " FROM sortyard.sign_in_flow WHERE flow_id = %s",
            [flow],
        ).fetchall()
    assert kept == (True, True)
    calls = codex.calls.count("/api/accounts/deviceauth/token")
    assert polled(api, flow)["state"] == "complete"
    assert codex.calls.count("/api/accounts/deviceauth/token") == calls
    with api.db() as conn:
        (cleared,) = conn.execute(
            "SELECT device_auth_id, user_code, authorization_code, code_verifier"
            " FROM sortyard.sign_in_flow WHERE flow_id = %s",
            [flow],
        ).fetchall()
    assert cleared == (None, None, None, None)


def test_an_ended_flow_is_kept_an_hour_then_deleted(api: Api) -> None:
    started = start(api, "gone")
    flow = started.body["flow_id"]
    api.ws("DELETE", f"{START}/{flow}", "admin")
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.sign_in_flow SET ended_at = now() - interval '2 hours'"
            " WHERE flow_id = %s",
            [flow],
        )
    assert api.ws("GET", "/subscriptions", "admin").status == 200
    assert api.ws("GET", f"{START}/{flow}", "admin").status == 404


def test_the_issuer_client_names_itself_which_the_issuers_edge_requires() -> None:
    """The real issuer's edge answers urllib's default User-Agent with HTTP 530, so a sign-in
    could not start (2026-12-03, pegasus); the client sends `sortyard/<version>`."""
    from sortyard import __version__
    from sortyard.services.codex_auth import USER_AGENT, HttpCodexIssuer

    with FakeCodex() as codex:
        bare = urllib.request.Request(
            codex.url + "/api/accounts/deviceauth/usercode",
            data=json.dumps({"client_id": "x"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(bare, timeout=10)
        assert refused.value.code == 530
        codex.violations.clear()
        del codex.calls[:], codex.agents[:]
        # All three calls, as a sign-in makes them, name the client.
        issuer = HttpCodexIssuer(codex.url)
        started = issuer.user_code()
        assert issuer.poll(started.device_auth_id, started.user_code) is None  # not approved
        codex.approve(started.user_code)
        grant = issuer.poll(started.device_auth_id, started.user_code)
        assert grant is not None
        assert issuer.exchange(grant)["access_token"]
        assert codex.calls == [
            "/api/accounts/deviceauth/usercode",
            "/api/accounts/deviceauth/token",
            "/api/accounts/deviceauth/token",
            "/oauth/token",
        ]
        assert codex.agents == [f"sortyard/{__version__}"] * 4 == [USER_AGENT] * 4
        assert not codex.violations
