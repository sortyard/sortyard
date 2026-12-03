"""Acceptance: the workspace's model credentials through the API, write-only (I96, I98, I106).

- An admin adds, rotates and removes named credentials; the list shows set, keys and
  updated_at, and no response, audit row, event, database row or captured log holds a value.
- An operator or viewer write is 403; an unknown kind, a malformed name or wrong keys are 422;
  a body over 64 KiB is 413; a project-confined admin is 403.
"""

from __future__ import annotations

import http.client
import json
import logging
import urllib.parse
from collections.abc import Iterator
from typing import Any

import pytest

from sortyard.api import auth
from sortyard.secrets.slots import data_key
from tests.api_harness import WS, Api, role_binding, running_api
from tests.pg import requires_postgres

SECRET = "sk-ant-live-VALUE-never-shown-0123456789"
ROTATED = "sk-ant-live-ROTATED-never-shown-9876543210"
LOGIN = '{"claudeAiOauth": {"accessToken": "LOGIN-VALUE-never-shown"}}'
VALUES = (SECRET, ROTATED, "LOGIN-VALUE-never-shown")


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    for handle in running_api():
        handle.insert(
            "operator",
            {
                "id": "op-cred-admin",
                "workspace_id": WS,
                "subject": "oidc|cred-admin",
                "display_name": "cred-admin",
                "state": "active",
            },
        )
        rb = role_binding("rb-cred-admin", "operator", "op-cred-admin", "admin")
        rb["scope"] = {"kind": "project", "ref": "proj-a"}
        handle.insert("role_binding", rb)
        with handle.db() as conn:
            handle.tokens["project-admin"] = auth.issue_operator_token(conn, rb["id"]).token
        yield handle


def listed(api: Api, role: str = "viewer") -> dict[str, dict[str, Any]]:
    r = api.ws("GET", "/credentials", role)
    assert r.status == 200, r.body
    return {k["kind"]: k for k in r.body["kinds"]}


def names(api: Api, kind: str) -> dict[str, dict[str, Any]]:
    return {c["name"]: c for c in listed(api)[kind]["credentials"]}


def everything_stored(api: Api) -> str:
    """Every row of every table of the API's database, as text."""
    with api.db() as conn:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT table_name FROM information_schema.tables"
                " WHERE table_schema = 'sortyard' AND table_type = 'BASE TABLE'"
            )
        ]
        return "\n".join(
            str(conn.execute(f"SELECT t::text FROM sortyard.{table} t").fetchall())
            for table in tables
        )


@requires_postgres
def test_an_admin_adds_rotates_and_removes_and_no_value_is_ever_answered_stored_or_logged(
    api: Api, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    answers: list[Any] = []

    def call(method: str, rest: str, body: Any = None, role: str = "admin") -> Any:
        r = api.ws(method, rest, role, body)
        answers.append(r.body)
        return r

    kinds = listed(api)
    assert list(kinds) == ["byos/claude", "byos/codex", "byok/anthropic", "byok/openai"]
    assert kinds["byok/anthropic"]["keys"] == ["ANTHROPIC_API_KEY"]
    assert kinds["byos/claude"]["keys"] == [".credentials.json"]

    added = call(
        "PUT", "/credentials/byok/anthropic/team", {"files": {"ANTHROPIC_API_KEY": SECRET}}
    )
    assert added.status == 201, added.body
    assert added.body["set"] is True and added.body["keys"] == ["ANTHROPIC_API_KEY"]
    assert added.body["kind"] == "byok/anthropic" and added.body["name"] == "team"
    assert added.body["updated_by"]["id"] and added.body["status"] is None
    spare = call("PUT", "/credentials/byok/anthropic/spare", {"files": {"ANTHROPIC_API_KEY": "x"}})
    assert spare.status == 201
    login = call("PUT", "/credentials/byos/claude/default", {"files": {".credentials.json": LOGIN}})
    assert login.status == 201, login.body
    got = names(api, "byok/anthropic")
    assert sorted(got) == ["spare", "team"]
    assert got["team"]["set"] and got["team"]["updated_at"]
    assert got["team"]["updated_by"] == added.body["updated_by"]

    rotated = call(
        "PUT", "/credentials/byok/anthropic/team", {"files": {"ANTHROPIC_API_KEY": ROTATED}}
    )
    assert rotated.status == 200, rotated.body
    # The store holds the new value under the team's key; the spare is untouched.
    assert api.cluster is not None
    secret = "sortyard-credential-byok-anthropic"
    assert api.cluster.secret_value(secret, data_key("team", "ANTHROPIC_API_KEY")) == ROTATED
    assert api.cluster.secret_value(secret, data_key("spare", "ANTHROPIC_API_KEY")) == "x"

    assert call("DELETE", "/credentials/byok/anthropic/spare").status == 204
    assert sorted(names(api, "byok/anthropic")) == ["team"]
    assert call("DELETE", "/credentials/byok/anthropic/spare").status == 404

    # The API never read a value back from the cluster, nor received one in an answer.
    assert api.cluster.secret_data_reads == 0 and api.cluster.secret_data_answers == 0
    # Audited by slot, keys and actor: add, rotate, remove.
    with api.db() as conn:
        audits = [
            row[0]
            for row in conn.execute(
                "SELECT doc FROM sortyard.audit_log WHERE doc -> 'object' ->> 'kind' = 'credential'"
                " ORDER BY recorded_at, doc ->> 'ts'"
            )
        ]
    actions = [(a["object"]["id"], a["action"]) for a in audits]
    assert actions[:2] == [("byok/anthropic/team", "create"), ("byok/anthropic/spare", "create")]
    assert ("byok/anthropic/team", "update") in actions
    assert ("byok/anthropic/spare", "delete") in actions
    assert audits[0]["after"] == {"keys": ["ANTHROPIC_API_KEY"]}
    # No value anywhere: answers, database rows (audit, events and all) or the service's logs.
    text = json.dumps(answers) + everything_stored(api) + caplog.text
    for value in VALUES:
        assert value not in text


@requires_postgres
def test_only_an_admin_writes_and_unknown_slots_or_keys_are_422(api: Api) -> None:
    body = {"files": {"OPENAI_API_KEY": SECRET}}
    for role in ("operator", "viewer", "conductor", "grooming-agent"):
        assert api.ws("PUT", "/credentials/byok/openai/default", role, body).status == 403
        assert api.ws("DELETE", "/credentials/byok/openai/default", role).status == 403
    for role in ("admin", "operator", "viewer"):
        assert api.ws("GET", "/credentials", role).status == 200
    r = api.call(
        "PUT",
        f"/v1/workspaces/{WS}/credentials/byok/openai/default",
        token=api.tokens["project-admin"],
        body=body,
    )
    assert r.status == 403, r.body
    for rest, bad in (
        ("/credentials/byok/gemini/default", body),
        ("/credentials/byos/anthropic/default", body),
        ("/credentials/byok/openai/Upper", body),
        ("/credentials/byok/openai/-dash", body),
        ("/credentials/byok/openai/default", {"files": {"WRONG_KEY": SECRET}}),
        ("/credentials/byok/openai/default", {"files": {"OPENAI_API_KEY": SECRET, "X": "y"}}),
        ("/credentials/byok/openai/default", {"files": {"OPENAI_API_KEY": ""}}),
        ("/credentials/byok/openai/default", {"files": {"OPENAI_API_KEY": 7}}),
        ("/credentials/byok/openai/default", {"files": "flat"}),
        ("/credentials/byok/openai/default", {"files": {"OPENAI_API_KEY": SECRET}, "more": 1}),
    ):
        r = api.ws("PUT", rest, "admin", bad)
        assert r.status == 422, (rest, bad, r.body)
        assert SECRET not in json.dumps(r.body)
    assert api.ws("DELETE", "/credentials/byok/gemini/default", "admin").status == 422
    assert "default" not in names(api, "byok/openai")


@requires_postgres
def test_a_body_over_64_kib_is_refused_unread(api: Api) -> None:
    url = urllib.parse.urlsplit(api.base)
    conn = http.client.HTTPConnection(url.hostname or "", url.port)
    try:
        # The headers alone announce it: the service answers without waiting for the body.
        conn.putrequest("PUT", f"/v1/workspaces/{WS}/credentials/byos/codex/big")
        conn.putheader("Authorization", f"Bearer {api.tokens['admin']}")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(64 * 1024 + 1))
        conn.endheaders()
        response = conn.getresponse()
        assert response.status == 413
        assert json.loads(response.read())["status"] == 413
    finally:
        conn.close()
    fits = {"files": {"auth.json": "x" * (60 * 1024)}}
    assert api.ws("PUT", "/credentials/byos/codex/big", "admin", fits).status == 201
    assert api.ws("DELETE", "/credentials/byos/codex/big", "admin").status == 204
