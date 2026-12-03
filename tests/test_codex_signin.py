"""Acceptance (sy-api-codex-signin): Codex (ChatGPT) sign-in by device code, from the API.

- start returns a user code, poll stays pending then completes and writes auth.json to the
  credential store, and no answer carries a token;
- device-code login off, an expired flow and a cancelled flow each answer with their reason.

Also: one pending flow per credential name (409), a provider that does not answer keeps the
flow pending, only a workspace-wide admin signs in, the sign-in is audited without a value, and
listSubscriptions shows the signed-in credential's state (never a token, never a user code to
anyone but an admin). The API runs against the strict Kubernetes fake (the credential store's
Secrets) and the strict fake of the Codex issuer's three endpoints, both over real HTTP.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from typing import Any

import pytest

from sortyard.api import auth
from tests.api_harness import WS, Api, role_binding, running_api
from tests.fake_codex import ACCOUNT, EMAIL, FakeCodex
from tests.fake_jobs import FakeCluster
from tests.pg import requires_postgres

pytestmark = requires_postgres

START = "/credentials/byos/codex/sign-in"
CODEX_SECRET = "sortyard-credential-byos-codex"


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
        with handle.db() as conn:
            handle.tokens["project-admin"] = auth.issue_operator_token(conn, rb["id"]).token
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


def poll(api: Api, flow: str) -> Any:
    return api.ws("GET", f"{START}/{flow}", "admin")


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
    assert "default.auth.json" not in cluster.get("secret", CODEX_SECRET).get("data", {})
    # The person approves the code; the next poll exchanges the grant and writes auth.json.
    codex.approve(flow["user_code"])
    done = poll(api, flow["flow_id"])
    assert done.status == 200, done.body
    assert done.body["state"] == "complete" and done.body["reason"] == f"signed in as {EMAIL}"
    assert "user_code" not in done.body and "verification_url" not in done.body
    written = json.loads(cluster.secret_value(CODEX_SECRET, "default.auth.json"))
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
    # An admin sees the pending sign-in, to resume it; an operator does not.
    listed = api.ws("GET", "/subscriptions", "admin").body
    assert [f["flow_id"] for f in listed["pending_sign_ins"]] == [first.body["flow_id"]]
    assert "pending_sign_ins" not in api.ws("GET", "/subscriptions", "operator").body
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


def test_only_a_workspace_wide_admin_signs_in(api: Api) -> None:
    for role in ("operator", "viewer"):
        assert start(api, "x", role).status == 403
    confined = start(api, "x", "project-admin")
    assert confined.status == 403 and confined.body["reason_code"] == "project_scope"
    assert api.ws("POST", START, "admin", {"name": "Not_Valid"}).status == 422
    assert api.ws("POST", START, "admin", {"name": "x", "extra": 1}).status == 422
    assert api.ws("GET", f"{START}/no-such-flow", "admin").status == 404


def test_a_credential_set_another_way_is_unknown_and_a_newer_write_retires_the_sign_in_status(
    api: Api,
) -> None:
    cluster, codex = fakes(api)
    # A credential the store holds that no sign-in here wrote: nothing is known of it.
    assert api.cluster is not None
    started = start(api, "rotated")
    codex.approve(started.body["user_code"])
    assert poll(api, started.body["flow_id"]).body["state"] == "complete"
    # Rotated some other way later (a direct write with a newer stamp).
    secret = cluster.objects[("secret", CODEX_SECRET)]
    secret["metadata"]["labels"]["updated-at.sortyard.io/rotated"] = "4102444800"  # 2100
    secret.setdefault("data", {})["rotated.auth.json"] = base64.b64encode(b"{}").decode()
    listed = api.ws("GET", "/subscriptions", "viewer").body
    (codex_item,) = [i for i in listed["items"] if i["provider"] == "codex"]
    (rotated,) = [c for c in codex_item["credentials"] if c["name"] == "rotated"]
    assert rotated["state"] == "unknown" and rotated["signed_in_as"] is None


def test_without_a_credential_store_the_operations_answer_503() -> None:
    for handle in running_api(credentials=False):
        r = handle.ws("POST", START, "admin", {"name": "default"})
        assert r.status == 503 and r.body["reason_code"] == "credential_store", r.body
        assert handle.ws("GET", "/subscriptions", "viewer").status == 503
